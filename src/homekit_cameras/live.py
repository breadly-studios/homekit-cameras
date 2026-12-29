"""One live view, which can change its quality while it runs."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace

from .ffmpeg import FfmpegError, LiveRequest, Process
from .pacer import Feed, Pacer

log = logging.getLogger(__name__)

# How long a new ffmpeg may take until its first picture. The old one goes on
# meanwhile, so this only has to be longer than the time between keyframes.
SWITCH_TIMEOUT = 20.0
# Lost packets: this share, in this many reports in a row, is too much.
MAX_LOSS = 0.05
BAD_REPORTS = 2
# No picture for this long is a break. Give up when it does not come back.
STALL = 4.0
GIVE_UP = 30.0
RETRY = 1.0
WATCH_EVERY = 0.5
# A new ffmpeg that shows a picture for less than this has not helped. Wait
# longer after each of them, and give up after some in a row.
STEADY = 10.0
MAX_BRIEF = 5
MAX_WAIT = 8.0


@dataclass(frozen=True)
class Wish:
    """What the phone asked for, and why to be careful with its bit rate."""

    request: LiveRequest
    # Empty for a view at home.
    careful: str = ""
    # The phone showed that it cannot take more than it asked for.
    struggling: bool = False


# Starts an ffmpeg for a wish and tells whether it sends more than was asked for.
Convert = Callable[[Wish, Feed], Awaitable[tuple[Process, bool]]]


class LiveView:
    """Runs the ffmpeg of a live view and replaces it when the wish changes."""

    def __init__(
        self, label: str, wish: Wish, convert: Convert, on_end: Callable[[str], None]
    ) -> None:
        self._label = label
        self._wish = self._running = wish
        self._convert = convert
        self._on_end = on_end
        self._pacer = Pacer(wish.request.video, wish.request.audio)
        self._feed: Feed
        # The one that the phone gets, and during a change also the next one.
        self._processes: list[Process] = []
        self._watch: asyncio.Task[None] | None = None
        self._change: asyncio.Task[None] | None = None
        self._bad_reports = 0
        self._generous = False
        # New ones since the picture was last steady, and when the last came.
        self._brief = 0
        self._renewed_at = 0.0

    @property
    def request(self) -> LiveRequest:
        """What the phone asked for last."""
        return self._wish.request

    async def open(self) -> None:
        self._feed = self._pacer.feed()
        try:
            process, self._generous = await self._convert(self._wish, self._feed)
        except BaseException:
            await self._pacer.close()
            raise
        self._processes.append(process)
        self._watch = asyncio.create_task(self._watch_over())

    async def _watch_over(self) -> None:
        """Start a new ffmpeg when the picture stops, as cameras on Wi-Fi do.

        The phone sees a frozen picture and then a new one in the same view.
        """
        while True:
            process, still = self._processes[0], self._pacer.still_for
            if process.ended and still is None:
                # It never showed anything, so another try would not either.
                self._on_end(f"ffmpeg ended: {process.last_words}")
                return
            if still is not None and still > GIVE_UP:
                self._on_end(f"no picture for {GIVE_UP:.0f} s: {process.last_words}")
                return
            stopped = process.ended or (still is not None and still > STALL)
            now = asyncio.get_running_loop().time()
            if not stopped and now - self._renewed_at >= STEADY:
                self._brief = 0
            if stopped and (self._change is None or self._change.done()):
                if self._brief >= MAX_BRIEF:
                    self._on_end(f"the picture keeps stopping: {process.last_words}")
                    return
                log.warning("%s: the picture stopped, starting it again", self._label)
                self._change = asyncio.create_task(self._renew())
            await asyncio.sleep(WATCH_EVERY)

    async def _renew(self) -> None:
        """Replace an ffmpeg that shows nothing any more."""
        if self._brief:
            await asyncio.sleep(min(RETRY * 2 ** (self._brief - 1), MAX_WAIT))
        wish = self._wish
        try:
            await self._switch(wish)
            self._running = wish
            self._brief += 1
            self._renewed_at = asyncio.get_running_loop().time()
        except FfmpegError as err:
            log.warning("%s: the picture does not come back yet: %s", self._label, err)
            await asyncio.sleep(RETRY)
        await self._follow()

    def ask(self, width: int, height: int, fps: int, max_kbps: int) -> None:
        """Take a new wish of the phone. A lower bit rate means that it struggles."""
        old = self._wish
        request = replace(old.request, width=width, height=height, fps=fps, max_kbps=max_kbps)
        if max_kbps < old.request.max_kbps:
            self._set(Wish(request, "it asked for less", struggling=True))
        else:
            self._set(replace(old, request=request))

    def report(self, loss: float) -> None:
        """Take a phone's report about the share of packets that got lost.

        Below the bit rate that the phone asked for, less would not help.
        """
        self._bad_reports = self._bad_reports + 1 if loss > MAX_LOSS else 0
        if self._bad_reports >= BAD_REPORTS and self._generous and not self._wish.struggling:
            log.info("%s: %.0f %% of the packets are lost", self._label, loss * 100)
            self._set(replace(self._wish, careful="packets were lost", struggling=True))

    def _set(self, wish: Wish) -> None:
        self._wish = wish
        if wish != self._running and (self._change is None or self._change.done()):
            self._change = asyncio.create_task(self._follow())

    async def _follow(self) -> None:
        while (wish := self._wish) != self._running:
            try:
                await self._switch(wish)
                self._running = wish
            except FfmpegError as err:
                # The old picture is better than none. A new sign may try again.
                log.warning("%s: the live view stays as it is: %s", self._label, err)
                if self._wish == wish:
                    self._wish = self._running

    async def _switch(self, wish: Wish) -> None:
        feed = self._pacer.feed()
        try:
            process, generous = await self._convert(wish, feed)
        except BaseException:
            self._pacer.retire(feed)
            raise
        # From here on ``stop`` ends it too, whatever interrupts this.
        self._processes.append(process)
        taken = asyncio.create_task(feed.live.wait())
        ended = asyncio.create_task(process.wait())
        try:
            await asyncio.wait(
                {taken, ended}, timeout=SWITCH_TIMEOUT, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            taken.cancel()
            ended.cancel()
        if not feed.live.is_set() or ended.done():
            if feed.live.is_set():
                # It showed something and broke off. The phone cannot go back to
                # the old one, so the watch starts another.
                self._processes.remove(process)
                self._processes.insert(0, process)
                await self._retire_others(feed)
                return
            self._pacer.retire(feed)
            await self._end(process)
            raise FfmpegError(process.last_words or "The new picture did not come")
        self._generous = generous
        self._processes.remove(process)
        self._processes.insert(0, process)
        await self._retire_others(feed)

    async def _retire_others(self, feed: Feed) -> None:
        """Leave only the first process, which delivers to ``feed``."""
        old, self._feed = self._feed, feed
        self._pacer.retire(old)
        for process in self._processes[1:]:
            await self._end(process)

    async def _end(self, process: Process) -> None:
        await process.stop()
        self._processes.remove(process)

    async def stop(self) -> None:
        tasks = [task for task in (self._watch, self._change) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await asyncio.gather(*(process.stop() for process in self._processes))
        finally:
            await self._pacer.close()
