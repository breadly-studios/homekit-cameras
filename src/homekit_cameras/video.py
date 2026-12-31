"""Ties a camera's state to its streams, snapshots and recording buffer."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Callable, Mapping
from dataclasses import replace
from datetime import datetime
from functools import partial
from typing import Any

from . import ffmpeg
from .config import Config
from .ffmpeg import FfmpegError, LiveRequest, Process, RecordingRequest
from .hub import CameraState, Hub
from .live import LiveView, Wish
from .pacer import Feed
from .protect import ProtectError
from .recorder import Fragment, Prebuffer, Source, record
from .relay import RtspRelay
from .snapshots import FAILED, FRESH, REUSED, SLOW, SnapshotNote
from .streams import Choice, StreamInfo, choose
from .warm import WarmStream

log = logging.getLogger(__name__)

SNAPSHOT_AGE = 5.0
# A phone waits about 10 s for a picture, and its other requests wait behind it.
# If the console is slower or fails, an older picture is better than none.
SNAPSHOT_TIMEOUT = 5.0
OLD_SNAPSHOT_AGE = 90.0
# The codec can change in Protect while the URL stays, so look again.
STREAM_AGE = 3600.0
PREBUFFER_SECONDS = 4.0
# So many pictures at once keep four cameras quick without filling a small server.
MAX_SCALING = 4
# Larger pictures than this are worth asking for the full resolution.
SMALL_SNAPSHOT_WIDTH = 640
# What phones usually ask for in a live view.
VIEW_SIZE = (1920, 1080)
# Falling behind by more seconds than this is worth a notice.
MAX_LAG = 2.0


class CameraVideo:
    """The video side of one camera."""

    def __init__(
        self,
        camera_id: str,
        name: str,
        hub: Hub,
        relay: RtspRelay,
        config: Config,
        scaling: asyncio.Semaphore | None = None,
    ) -> None:
        """``scaling`` is shared by all cameras."""
        self.camera_id = camera_id
        self._last_name = name
        self._hub = hub
        self._relay = relay
        self._config = config
        # Streams whose last look failed.
        self._failed: set[str] = set()
        # The latest conversion of each kind, to see whether it kept up.
        self._conversions: dict[str, Process] = {}
        self.last_view: str | None = None
        self._known: dict[str, tuple[str, StreamInfo]] = {}
        # When a stream was looked at; without an entry it needs a new look.
        self._looked: dict[str, float] = {}
        # What the console said about a stream when it was looked at.
        self._described: dict[str, str | None] = {}
        # The streams whose keyframes were measured since the last look.
        self._measured: set[str] = set()
        self._probe_lock = asyncio.Lock()
        # The streams of the camera at the last call of ``follow``, while it is there.
        self._offered: dict[str, str] | None = None
        self._followed = False
        # The pictures that are on their way, with the time of asking.
        self._fetches: dict[bool, asyncio.Task[tuple[float, bytes]]] = {}
        self._snapshots: dict[bool, tuple[float, bytes]] = {}
        # The pictures that are being scaled, by the time of asking and the size.
        self._scaled: dict[tuple[float, bool, int, int], asyncio.Task[bytes]] = {}
        self._scaling = scaling or asyncio.Semaphore(MAX_SCALING)
        self._event_at = float("-inf")
        self._no_picture: tuple[str, bool] | None = None
        self.last_snapshot: SnapshotNote | None = None
        # The first one after a live view, and how long after it that was.
        self.snapshot_after_view: tuple[float, SnapshotNote] | None = None
        self._view_ended_at: float | None = None
        self._recording_size = (1920, 1080)
        # The quality that the recording buffer reads.
        self._buffered: tuple[str, StreamInfo] | None = None
        self._check: asyncio.Task[None] | None = None
        self.buffer = Prebuffer(name, self._buffer_source, PREBUFFER_SECONDS)
        self._warm: WarmStream | None = None
        if config.instant_start:
            self._warm = WarmStream(lambda: self.name, self._warm_source)
            self._warm.start(relay)
        self.live_views = 0
        self.last_error: str | None = None

    @property
    def _state(self) -> CameraState | None:
        return self._hub.states.get(self.camera_id)

    @property
    def name(self) -> str:
        state = self._state
        if state is not None:
            self._last_name = state.camera.name
        return self._last_name

    @property
    def streams(self) -> dict[str, StreamInfo]:
        """The streams that were looked at and still have the same URL."""
        state = self._state
        urls = state.streams if state else {}
        return {q: info for q, (url, info) in self._known.items() if urls.get(q) == url}

    @property
    def usable(self) -> dict[str, StreamInfo]:
        """The streams that worked at the last look, or all if none did."""
        streams = self.streams
        return {q: i for q, i in streams.items() if q not in self._failed} or streams

    @property
    def probed(self) -> bool:
        """Whether every stream is known; nothing can be read while offline."""
        state = self._state
        if state is None or not self._hub.connected or not state.camera.connected:
            return True
        return not self._unsure(state)

    def follow(self) -> bool:
        """Take note of what the hub knows. Return whether the streams are worth a look."""
        state = self._state
        there = state is not None and self._hub.connected and state.camera.connected
        offered = dict(state.streams) if state is not None and there else None
        news = offered != self._offered or not self._followed
        self._offered, self._followed = offered, True
        if news and offered:
            # The pauses between two tries have grown while it was away.
            self.buffer.wake()
            if self._warm is not None:
                self._warm.wake()
        return news

    def _unsure(self, state: CameraState) -> dict[str, str]:
        """Return the streams that are new, changed, suspicious or long unseen.

        Without recording nothing reads the camera while nobody is watching, so
        ``live`` checks for new settings instead.
        """
        age = STREAM_AGE if self._config.recording else float("inf")
        oldest = asyncio.get_running_loop().time() - age
        known = self.streams
        return {
            q: url
            for q, url in state.streams.items()
            if q not in known or q not in self._looked or self._looked[q] <= oldest
        }

    async def probe(self) -> None:
        """Look at the streams that are not known for sure."""
        async with self._probe_lock:
            state = self._state
            if state is None:
                return
            if not state.camera.connected:
                if self._config.recording:
                    # It may come back with other settings.
                    self._looked.clear()
                return
            await asyncio.gather(*(self._probe_one(q, u) for q, u in self._unsure(state).items()))
        self._check_buffer_soon()

    def _check_buffer_soon(self) -> None:
        if self._keeps_buffer() is not None and (self._check is None or self._check.done()):
            self._check = asyncio.create_task(self._check_buffer())

    def _keeps_buffer(self) -> tuple[str, StreamInfo] | None:
        """Return what the buffer reads, if that may be compared with other streams.

        One that still runs is kept, even if the last look at it failed.
        """
        if self._buffered is None or not self.buffer.running or self._buffered[0] in self._failed:
            return None
        return self._buffered

    async def _check_buffer(self) -> None:
        """Measure the keyframes and find a better stream while the buffer keeps running."""
        try:
            quality, info = await self._find_source(again=True)
        except (FfmpegError, ValueError) as err:
            log.warning("%s: cannot check the recording stream: %s", self.name, err)
            self._looked.clear()
            return
        if (now := self._keeps_buffer()) is None:
            return
        if quality != now[0]:
            if quality in self._failed:
                return  # it broke off while it was measured; the next look decides
            self.buffer.renew(partial(self._read_from, quality, info))
            return
        self.buffer.stay()
        interval = info.keyframe_interval
        measured = replace(now[1], keyframe_interval=interval)
        if interval is not None or info == measured:
            # Decides whether the next recording is a copy. The rest stays as it
            # was when the buffer began to read, even if ffprobe now differs.
            self._buffered = now[0], measured

    def _read_from(self, quality: str, info: StreamInfo) -> Source:
        self._buffered = (quality, info)
        return self._url(quality), info

    async def _probe_one(self, quality: str, url: str) -> None:
        try:
            info, described = await asyncio.gather(
                ffmpeg.probe(self._relay.local_url(url)), self._relay.describe(url)
            )
        except (FfmpegError, ValueError) as err:
            self._failed.add(quality)
            # It may be where the buffer was about to move; the next check knows.
            self.buffer.stay()
            # Look again soon.
            self._looked.pop(quality, None)
            self.last_error = f"Stream {quality}: {self._relay.last_error or err}"
            log.warning("%s: %s", self.name, self.last_error)
            return
        self._failed.discard(quality)
        # The keyframes can change too, but ffprobe does not tell.
        self._measured.discard(quality)
        # ffprobe just read it, so a refusal says nothing about the stream.
        self._described[quality] = described or None
        self._looked[quality] = asyncio.get_running_loop().time()
        self.last_error = None
        if (old := self.streams.get(quality)) is not None and info == replace(
            old, keyframe_interval=None
        ):
            return
        self._known[quality] = (url, info)
        log.info(
            "%s: %s is %s %dx%d at %.0f fps",
            *(self.name, quality, info.codec, info.width, info.height, info.fps),
        )

    def _url(self, quality: str) -> str:
        return self._relay.local_url(self._known[quality][0])

    async def snapshot(self, width: int, height: int) -> bytes:
        """Return a JPEG of at most this size.

        It is a few seconds old at most, unless the console does not deliver.
        """
        state = self._state
        high = width > SMALL_SNAPSHOT_WIDTH and bool(state and state.camera.full_hd_snapshot)
        loop = asyncio.get_running_loop()
        asked, at = loop.time(), datetime.now().astimezone()
        result, age = FAILED, None
        try:
            try:
                async with asyncio.timeout(SNAPSHOT_TIMEOUT):
                    taken, image, fetched = await self._new_snapshot(high)
                self._no_picture = None
            except (ProtectError, TimeoutError) as err:
                taken, image = self._old_snapshot(high, str(err) or "The console is slow", err)
                age = loop.time() - taken
            else:
                result, age = (FRESH, None) if fetched else (REUSED, asked - taken)
            try:
                return await self._scale((taken, high, width, height), image)
            except ffmpeg.FfmpegSlow as err:
                # A picture that is too large is better than none.
                log.warning("%s: the server is too busy to scale a picture: %s", self.name, err)
                return image
            except FfmpegError as err:
                result, age = FAILED, None
                log.warning("%s: cannot scale a picture: %s", self.name, err)
                raise
        except asyncio.CancelledError:
            log.warning("%s: Apple Home did not wait for a picture", self.name)
            raise
        finally:
            self._note_snapshot(asked, SnapshotNote(at, loop.time() - asked, result, age))

    async def _scale(self, what: tuple[float, bool, int, int], image: bytes) -> bytes:
        """Scale a picture. Phones that ask for the same share the result."""
        if (task := self._scaled.get(what)) is None:
            task = asyncio.create_task(self._scale_one(image, *what[2:]))
            self._scaled[what] = task
            task.add_done_callback(lambda _: self._scaled.pop(what, None))
        return await asyncio.shield(task)

    async def _scale_one(self, image: bytes, width: int, height: int) -> bytes:
        try:
            async with asyncio.timeout(ffmpeg.RESIZE_TIMEOUT), self._scaling:
                return await ffmpeg.resize_jpeg(image, width, height)
        except TimeoutError as err:
            raise ffmpeg.FfmpegSlow("too many pictures at once") from err

    def _note_snapshot(self, asked: float, note: SnapshotNote) -> None:
        self.last_snapshot = note
        if self._view_ended_at is not None:
            self.snapshot_after_view = asked - self._view_ended_at, note
            self._view_ended_at = None
        # A failure is in the log already, with its reason.
        if note.result != FAILED and note.seconds >= SLOW:
            log.warning("%s: slow snapshot, %s", self.name, note)

    def view_ended(self) -> None:
        """Watch for the next snapshot: Home shows it where the live view was."""
        self._view_ended_at = asyncio.get_running_loop().time()

    async def _new_snapshot(self, high: bool) -> tuple[float, bytes, bool]:
        """Return when a picture was taken, the picture, and whether it had to be fetched."""
        fetched = False
        now = asyncio.get_running_loop().time()
        taken, image = self._snapshots.get(high, (0.0, b""))
        while not image or now - taken > SNAPSHOT_AGE or taken <= self._event_at:
            fetch = self._fetches.get(high)
            if fetch is None or fetch.done():
                fetch = asyncio.create_task(self._fetch_snapshot(high))
                self._fetches[high] = fetch
            # Phones share it. When one gives up it goes on, so that a slow
            # console still delivers a picture for the next time.
            now, image = await asyncio.shield(fetch)
            taken, fetched = now, True
        return taken, image, fetched

    async def _fetch_snapshot(self, high: bool) -> tuple[float, bytes]:
        now = asyncio.get_running_loop().time()
        image = await self._hub.snapshot(self.camera_id, high_quality=high)
        if not image:
            raise ProtectError("The console sent an empty picture")
        self._snapshots[high] = (now, image)
        return now, image

    def _old_snapshot(self, high: bool, reason: str, cause: Exception) -> tuple[float, bytes]:
        taken, image = self._snapshots.get(high, (0.0, b""))
        age = asyncio.get_running_loop().time() - taken
        usable = bool(image) and age <= OLD_SNAPSHOT_AGE
        # Phones ask every few seconds, so say it once.
        if self._no_picture != (reason, usable):
            self._no_picture = (reason, usable)
            shown = f"showing one from {age:.0f} s ago" if usable else "showing none"
            log.warning("%s: no new picture, %s: %s", self.name, shown, reason)
        if not usable:
            raise ProtectError(reason) from cause
        return taken, image

    def forget_snapshots(self) -> None:
        """Make the next snapshot a new one, because something happened."""
        self._event_at = asyncio.get_running_loop().time()

    async def live(self, wish: Wish, on_end: Callable[[str], None]) -> LiveView:
        """Start sending the camera to a phone."""
        state = self._state
        waiting = state.streams.keys() - self.streams.keys() - self._failed if state else ()
        if not self.streams or self._config.qualities[0] in waiting:
            await self.probe()

        def ended(reason: str) -> None:
            self._looked.clear()
            on_end(reason)

        view = LiveView(self.name, wish, self._start_live, ended)
        await view.open()
        return view

    async def _start_live(self, wish: Wish, feed: Feed) -> tuple[Process, bool]:
        request = wish.request
        asked = request.max_kbps
        # Apple Home asks for far less than a local network can carry.
        best = not self._config.low_cpu and not wish.careful
        if wish.careful and not wish.struggling:
            request = replace(request, max_kbps=max(asked, self._config.remote_kbps))
        request = replace(request, best=best, max_kbps=self._limit(request.max_kbps, best))
        may_copy = best or (self._config.low_cpu and not wish.struggling)
        choice = await self._live_choice(request, may_copy=may_copy)
        self.last_view = (
            f"{request.width}x{request.height} at {request.fps} fps and {asked} kbit/s asked"
            f"{f' (away: {wish.careful})' if wish.careful else ''}, {choice.quality} "
            f"{'copied' if choice.copy else f'converted with up to {request.max_kbps} kbit/s'}"
        )
        log.info("%s: live view: %s", self.name, self.last_view)
        url = self._url(choice.quality)
        # A phone may not like many pictures at once, so a copy starts as usual.
        warm = not choice.copy and self._is_warm(choice.quality)
        if warm and self._warm is not None:
            url = self._warm.local_url()
        command = ffmpeg.live_command(
            url, choice, request, feed.video_url, feed.audio_url, warm=warm
        )
        process = await Process.start(command, f"{self.name} live")
        self._conversions["live view"] = process
        return process, choice.copy or request.max_kbps > asked

    def _warm_source(self) -> str | None:
        """Return the stream that a view would convert, while the camera is there.

        The console may lose its API for a while and still send video. With
        ``low_cpu`` a view gets a copy where it can, which never starts from here.
        """
        state = self._state
        if state is None or not state.camera.connected:
            return None
        low_cpu = self._config.low_cpu
        choice = choose(self.usable, *VIEW_SIZE, low_cpu=low_cpu, may_copy=low_cpu)
        if choice is None or choice.copy:
            return None
        return self._known[choice.quality][0]

    def _is_warm(self, quality: str) -> bool:
        return self._warm is not None and self._warm.has(self._known[quality][0])

    async def _live_choice(self, request: LiveRequest, *, may_copy: bool) -> Choice:
        """Choose a stream whose settings are still the known ones.

        The bit rate of a copy is unknown, so a weak connection gets none.
        """
        for last_try in (False, True):
            choice = choose(
                self.usable,
                request.width,
                request.height,
                low_cpu=self._config.low_cpu,
                may_copy=may_copy,
            )
            if choice is None:
                break
            if last_try or not await self._may_have_changed(choice.quality):
                return choice
            log.info("%s: %s may have changed", self.name, choice.quality)
            self._looked.clear()
            await self.probe()
            if self.streams.get(choice.quality) == choice.info:
                # Its description is different each time, so it tells nothing.
                self._described[choice.quality] = None
        raise FfmpegError(self.last_error or "The camera has no stream")

    async def _may_have_changed(self, quality: str) -> bool:
        known = self._described.get(quality)
        if known is None:
            # Nothing to compare, so go by the age.
            looked = self._looked.get(quality, 0.0)
            return asyncio.get_running_loop().time() - looked > STREAM_AGE
        if self._warm is not None and self._is_warm(quality):
            now = self._warm.facts
        else:
            now = await self._relay.describe(self._known[quality][0])
        # Without an answer ffmpeg will find out what is wrong.
        return now is not None and now != known

    def _limit(self, asked: int, best: bool) -> int:
        return self._config.max_kbps if best else min(asked, self._config.max_kbps)

    @property
    def notice(self) -> str | None:
        """What keeps the picture from being as good as it could be."""
        notes = []
        state, top = self._state, self._config.qualities[0]
        if state is not None and state.camera.connected:
            sharpest = choose(self.usable, 1, 1)
            if sharpest is not None and top not in self.usable:
                notes.append(f"The {top} stream is not available, using {sharpest.quality}")
            if self._warm is not None and self._warm.last_error is not None:
                notes.append(f"Views do not start at once: {self._warm.last_error}")
        # A recording gets its video in whole fragments, so it always waits for one.
        allowed = {"recording": MAX_LAG + self.buffer.longest_gap}
        notes += [
            f"The last {kind} fell {process.worst_lag:.0f} s behind: the server or the "
            "connection to the camera is too slow"
            for kind, process in self._conversions.items()
            if process.worst_lag > allowed.get(kind, MAX_LAG)
        ]
        return ". ".join(notes) or None

    def set_recording_size(self, width: int, height: int) -> None:
        self._recording_size = (width, height)

    async def _buffer_source(self) -> Source:
        if self._buffered is not None:
            # The stream broke off, perhaps because its settings changed.
            self._buffered = None
            self._looked.clear()
        await self.probe()
        source = self._read_from(*await self._find_source())
        # Video comes first; whether the keyframes are as before can wait.
        self._check_buffer_soon()
        return source

    async def _find_source(self, *, again: bool = False) -> tuple[str, StreamInfo]:
        """Return the quality to record from, after a look at its keyframes.

        With ``again`` an earlier measurement only counts if the stream was not
        looked at since, or if it cannot be measured now.
        """
        while True:
            streams = self.usable
            if again:
                streams = {
                    q: i if q in self._measured else replace(i, keyframe_interval=None)
                    for q, i in streams.items()
                }
            choice = self._recording_choice(streams, *self._recording_size)
            if choice is None:
                raise FfmpegError(self.last_error or "The camera has no stream")
            quality = choice.quality
            url, info = self._known[quality]
            if not choice.copy or choice.info.keyframe_interval is not None:
                return quality, info
            if again and quality in self._measured:
                # There was too little to measure, so it is converted.
                return quality, replace(info, keyframe_interval=float("inf"))
            # Copying needs a keyframe in every fragment, so measure.
            try:
                interval = await ffmpeg.keyframe_interval(self._url(quality))
            except FfmpegError:
                if info.keyframe_interval is None:
                    raise
                interval = None
            if interval is None:
                if info.keyframe_interval is None:
                    # Converting always works; measure again after the next look.
                    if again:
                        self._measured.add(quality)
                    return quality, replace(info, keyframe_interval=float("inf"))
                # The earlier value counts until the next look.
                self._measured.add(quality)
                continue
            log.info("%s: %s has a keyframe every %.1f s", self.name, quality, interval)
            if self._known[quality] == (url, info):
                self._known[quality] = url, replace(info, keyframe_interval=interval)
                self._measured.add(quality)

    def _recording_choice(
        self, streams: Mapping[str, StreamInfo], width: int, height: int
    ) -> Choice | None:
        return choose(
            streams,
            width,
            height,
            keyframe_limit=PREBUFFER_SECONDS,
            low_cpu=self._config.low_cpu,
        )

    async def record(self, request: RecordingRequest) -> AsyncGenerator[Fragment]:
        """Yield a recording, starting with the buffered seconds."""
        if self._buffered is None or not self.buffer.running:
            raise FfmpegError("The recording buffer is not running")
        quality, info = self._buffered
        choice = self._recording_choice({quality: info}, request.width, request.height)
        assert choice is not None  # noqa: S101 - there is one stream to choose from
        log.info(
            "%s: recording from %s, %s",
            *(self.name, quality, "copied" if choice.copy else "converted"),
        )
        best = not self._config.low_cpu
        request = replace(request, best=best, max_kbps=self._limit(request.max_kbps, best))

        def started(process: Process) -> None:
            self._conversions["recording"] = process

        fragments = record(self.buffer, choice, request, started)
        try:
            async for fragment in fragments:
                yield fragment
        finally:
            await fragments.aclose()

    async def close(self) -> None:
        await self.buffer.stop()
        tasks: list[asyncio.Task[Any]] = [*self._fetches.values(), *self._scaled.values()]
        if self._check is not None:
            tasks.append(self._check)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._warm is not None:
            await self._warm.close()
