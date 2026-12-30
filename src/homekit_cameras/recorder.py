"""Recordings that start before the motion did.

While recording is on, one ffmpeg copies the camera into short MP4 fragments
and the last seconds stay in memory. A recording runs those fragments, and
the ones that follow, through a second ffmpeg that produces what the hub
asked for. Video is therefore only converted while something is recorded.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass

from .ffmpeg import FfmpegError, Process, RecordingRequest, buffer_command, recording_command
from .streams import Choice, StreamInfo

log = logging.getLogger(__name__)

MAX_BOX = 64 * 1024 * 1024
FIRST_DATA_TIMEOUT = 15.0
STALL_TIMEOUT = 30.0
MAX_RESTART_DELAY = 60.0
# A recording that lags this many fragments behind has a stuck reader.
MAX_WAITING = 64
# A longer gap between two fragments is an interruption, not a rare keyframe.
MAX_FRAGMENT_GAP = 10.0

# The URL of a stream and what is in it.
Source = tuple[str, StreamInfo]


@dataclass(frozen=True)
class Fragment:
    """The start of an MP4 file (``init``), or one self-contained piece of it."""

    data: bytes
    init: bool = False


async def read_fragments(reader: asyncio.StreamReader) -> AsyncIterator[Fragment]:
    """Split fragmented MP4 into its init part and its fragments."""
    pending = b""
    while True:
        try:
            head = await reader.readexactly(8)
            size, kind = int.from_bytes(head[:4]), head[4:]
            if size == 1:
                head += await reader.readexactly(8)
                size = int.from_bytes(head[8:])
            if not len(head) <= size <= MAX_BOX:
                raise FfmpegError("ffmpeg wrote broken MP4 data")
            pending += head + await reader.readexactly(size - len(head))
        except asyncio.IncompleteReadError:
            return
        if kind == b"moov":
            yield Fragment(pending, init=True)
            pending = b""
        elif kind == b"mdat":
            yield Fragment(pending)
            pending = b""
        elif kind == b"mfra":
            pending = b""


class Tap:
    """A reader of the buffer: the init part, the last seconds, then live."""

    def __init__(self) -> None:
        self._queue: asyncio.Queue[Fragment | None] = asyncio.Queue()

    def put(self, fragment: Fragment | None) -> None:
        if self._queue.qsize() >= MAX_WAITING:
            fragment = None
        self._queue.put_nowait(fragment)

    async def fragments(self) -> AsyncIterator[Fragment]:
        """End when the camera connection ends, as the MP4 data ends with it."""
        while (fragment := await self._queue.get()) is not None:
            yield fragment


class Prebuffer:
    """Keeps the last ``seconds`` of a stream while it is running."""

    def __init__(
        self,
        label: str,
        source: Callable[[], Awaitable[Source]],
        seconds: float,
    ) -> None:
        """``source`` returns the current URL; it may change after an outage."""
        self._label = label
        self._source = source
        self._seconds = seconds
        self._init: Fragment | None = None
        self._kept: deque[tuple[float, Fragment]] = deque()
        self._taps: set[Tap] = set()
        self._task: asyncio.Task[None] | None = None
        self._switch: Callable[[], Source] | None = None
        # Cuts the pause before the next try short.
        self._wake = asyncio.Event()
        # The longest time from one fragment to the next.
        self.longest_gap = 0.0
        self.last_error: str | None = None

    @property
    def running(self) -> bool:
        return self._task is not None

    @property
    def filled(self) -> bool:
        """Whether a recording would start with buffered video."""
        return bool(self._kept)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    def wake(self) -> None:
        """Try again at once, because the camera is back."""
        self._wake.set()

    def renew(self, switch: Callable[[], Source]) -> None:
        """Move to another source as soon as nothing is being recorded.

        ``switch`` is called at that moment and returns the new source. From
        then on every recording gets the new stream.
        """
        self._switch = switch

    def stay(self) -> None:
        """Do not move to another source after all."""
        self._switch = None

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._forget()

    @contextlib.contextmanager
    def tap(self) -> Iterator[Tap]:
        """Read along, starting with what is in the buffer."""
        tap = Tap()
        if self._init is not None:
            tap.put(self._init)
            for _, fragment in self._kept:
                tap.put(fragment)
        self._taps.add(tap)
        try:
            yield tap
        finally:
            self._taps.discard(tap)

    async def _run(self) -> None:
        delay = 1.0
        loop = asyncio.get_running_loop()
        ready: Source | None = None
        while True:
            started = loop.time()
            source, ready = ready, None
            try:
                ready = await self._copy(source)
                if ready is not None:
                    continue
                self.last_error = "The camera stream ended"
            except (FfmpegError, OSError) as err:
                self.last_error = str(err)
            except Exception as err:
                # Without this the buffer would look alive but stay empty.
                self.last_error = f"Unexpected: {type(err).__name__}"
                log.exception("%s: the recording buffer failed", self._label)
            self._forget()
            log.warning("%s: recording buffer stopped: %s", self._label, self.last_error)
            delay = 1.0 if loop.time() - started > 60 else min(delay * 2, MAX_RESTART_DELAY)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(delay):
                    await self._wake.wait()
                delay = 1.0
            self._wake.clear()

    async def _copy(self, source: Source | None) -> Source | None:
        """Fill the buffer; return the new source if it ended for one."""
        self._switch = None
        url, info = source or await self._source()
        process = await Process.start(buffer_command(url, info), self._label, stdout=True)
        try:
            fragments = read_fragments(process.stdout)
            while True:
                try:
                    async with asyncio.timeout(STALL_TIMEOUT):
                        fragment = await anext(fragments, None)
                except TimeoutError as err:
                    raise FfmpegError("The camera sent no video") from err
                if fragment is None:
                    break
                self._add(fragment)
                self.last_error = None
                if self._switch is not None and not self._taps:
                    # Without a pause between these two, a recording that
                    # starts now waits for the new stream.
                    self._forget()
                    return self._switch()
            if process.last_words:
                raise FfmpegError(process.last_words)
            return None
        finally:
            await process.stop()

    def _add(self, fragment: Fragment) -> None:
        now = asyncio.get_running_loop().time()
        if fragment.init:
            self._init = fragment
        else:
            if self._kept:
                gap = min(now - self._kept[-1][0], MAX_FRAGMENT_GAP)
                self.longest_gap = max(self.longest_gap, gap)
            self._kept.append((now, fragment))
            # A fragment ends when it arrives, so the second one tells where
            # the first ends. Drop the first once the rest is long enough.
            while len(self._kept) > 1 and now - self._kept[0][0] >= self._seconds:
                self._kept.popleft()
        for tap in self._taps:
            tap.put(fragment)

    def _forget(self) -> None:
        self._init = None
        self._kept.clear()
        for tap in self._taps:
            tap.put(None)


async def record(
    buffer: Prebuffer,
    choice: Choice,
    request: RecordingRequest,
    on_start: Callable[[Process], None],
) -> AsyncGenerator[Fragment]:
    """Yield a recording until the caller closes it or the camera goes away."""
    with buffer.tap() as tap:
        process = await Process.start(
            recording_command(choice, request), "recording", stdin=True, stdout=True
        )
        on_start(process)
        feeder = asyncio.create_task(_feed(tap, process))
        try:
            fragments = read_fragments(process.stdout)
            first = True
            while True:
                try:
                    async with asyncio.timeout(FIRST_DATA_TIMEOUT if first else STALL_TIMEOUT):
                        fragment = await anext(fragments, None)
                except TimeoutError as err:
                    raise FfmpegError("No video to record arrived in time") from err
                if fragment is None:
                    break
                first = False
                yield fragment
            if (code := await process.wait()) != 0:
                raise FfmpegError(f"The recording failed ({code}): {process.last_words}")
        finally:
            feeder.cancel()
            await asyncio.gather(feeder, return_exceptions=True)
            await process.stop()


async def _feed(tap: Tap, process: Process) -> None:
    try:
        with contextlib.suppress(OSError):
            async for fragment in tap.fragments():
                process.stdin.write(fragment.data)
                await process.stdin.drain()
    finally:
        # ffmpeg finishes the file when its input ends.
        process.stdin.close()
