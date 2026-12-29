"""Sends a live view evenly, and without a break when its quality changes.

ffmpeg sends all packets of a picture at once. A sharp keyframe has more than
a hundred, and receivers lose the ones that do not fit in their buffer. So
ffmpeg hands its packets over through a local socket, where it waits when it
is too fast. They are encrypted here (SRTP) and sent with small gaps.

ffmpeg cannot change its bit rate while it runs. For another one a second
ffmpeg starts next to the first and takes over with its first picture. The
phone sees one stream, because its numbers and times go on here.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import socket
import struct
import tempfile
import time
from pathlib import Path

import pylibsrtp

from .ffmpeg import CLOCK_START, FfmpegError, SrtpTarget

log = logging.getLogger(__name__)

# 16 full packets every 5 ms are about 35 Mbit/s: far above any camera, and a
# large keyframe still takes only a few hundredths of a second.
BURST = 16
GAP = 0.005
MAX_PACKET = 65536
VIDEO_CLOCK = 90000
OPUS_CLOCK = 48000
CLOCKS = (VIDEO_CLOCK, OPUS_CLOCK)
_RTCP_TYPES = range(200, 212)
_SENDER_REPORT = 200
# From 1900, where the clock of the reports starts, to 1970.
NTP_EPOCH = 2208988800


class _Track:
    """The video or the sound of a view, on its way to the phone."""

    def __init__(
        self, target: SrtpTarget, clock: int, report_every: float, sock: socket.socket
    ) -> None:
        self._address = (target.address, target.port)
        self._ssrc = target.ssrc
        self._clock = clock
        self._report_every = report_every
        self._socket = sock
        self._srtp = pylibsrtp.Session(
            pylibsrtp.Policy(
                key=base64.b64decode(target.key),
                ssrc_type=pylibsrtp.Policy.SSRC_ANY_OUTBOUND,
                srtp_profile=pylibsrtp.Policy.SRTP_PROFILE_AES128_CM_SHA1_80,
            )
        )
        self._feed: Feed | None = None
        self._add_number = self._add_time = 0
        # The number and time of the last packet, and when it was sent.
        self._last: tuple[int, int, float] | None = None
        self._packets = self._octets = 0
        self._next_report = 0.0
        # The position on the clock of the feed, which RTP times cannot count.
        self._position = 0

    @property
    def last_sent(self) -> float | None:
        return None if self._last is None else self._last[2]

    def send(self, packet: bytes, feed: Feed, base: int) -> None:
        """Send a packet of a feed whose clock for this track started at ``base``."""
        if len(packet) < 12:
            return
        now = asyncio.get_running_loop().time()
        number, stamp = struct.unpack_from("!HI", packet, 2)
        if feed is not self._feed:
            self._feed = feed
            self._next_report = self._position = 0
            if self._last is not None:
                # Go on after the last packet of the old feed.
                last_number, last_time, when = self._last
                self._add_number = last_number + 1 - number
                self._add_time = last_time + max(round((now - when) * self._clock), 1) - stamp
        # RTP times start over after some hours, so count on from the last one.
        self._position += _signed(stamp - base - self._position)
        number = (number + self._add_number) & 0xFFFF
        stamp = (stamp + self._add_time) & 0xFFFFFFFF
        self._last = (number, stamp, now)
        self._packets += 1
        self._octets += len(packet) - 12
        try:
            self._send(
                self._srtp.protect(packet[:2] + struct.pack("!HI", number, stamp) + packet[8:])
            )
            if now >= self._next_report:
                self._next_report = now + self._report_every
                self._send(
                    self._srtp.protect_rtcp(
                        self._report(stamp, feed.wall(self._position / self._clock))
                    )
                )
        except (OSError, ValueError, pylibsrtp.Error) as err:
            # Like any lost packet; the viewer watch ends a dead view.
            log.debug("A packet was not sent: %s", err)

    def _send(self, data: bytes) -> None:
        self._socket.sendto(data, self._address)

    def _report(self, stamp: int, wall: float) -> bytes:
        """Return a sender report (RFC 3550): this RTP time is this clock time."""
        head = struct.pack("!BBHI", 0x80, _SENDER_REPORT, 6, self._ssrc)
        clock = round((wall + NTP_EPOCH) * (1 << 32))
        counts = self._packets & 0xFFFFFFFF, self._octets & 0xFFFFFFFF
        return head + struct.pack("!QIII", clock & (1 << 64) - 1, stamp, *counts)


def _signed(difference: int) -> int:
    """Return the difference of two RTP times, which overflow."""
    return (difference + (1 << 31)) % (1 << 32) - (1 << 31)


class Feed:
    """Where one ffmpeg delivers its video and sound."""

    def __init__(self, folder: Path, name: str, opened: contextlib.ExitStack) -> None:
        self.sockets = []
        self.urls = []
        for kind in ("video", "audio"):
            sock = opened.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
            sock.setblocking(False)
            path = folder / f"{name}-{kind}"
            sock.bind(str(path))
            self.sockets.append(sock)
            self.urls.append(f"unix:{path}")
        self.video_url, self.audio_url = self.urls
        self.retired = False
        # Set once this feed is the one that the phone gets.
        self.live = asyncio.Event()
        self.tasks: list[asyncio.Task[None]] = []
        # The RTP times at which ffmpeg's clock began, for video and sound.
        self.bases: list[int | None] = [None, None]
        # The time of day at the beginning of ffmpeg's clock.
        self._began: float | None = None

    def is_report(self, kind: int, packet: bytes) -> bool:
        """Take ffmpeg's own report, which comes before the first packet.

        It says which RTP time belongs to a time since ``CLOCK_START``, so it
        tells the RTP time at which ffmpeg's clock began.
        """
        if len(packet) < 2 or packet[1] not in _RTCP_TYPES:
            return False
        if self.bases[kind] is None and packet[1] == _SENDER_REPORT and len(packet) >= 20:
            stamp, rtp_time = struct.unpack_from("!QI", packet, 8)
            micros = (stamp * 10**6 >> 32) - NTP_EPOCH * 10**6 - CLOCK_START
            self.bases[kind] = (rtp_time - round(micros * CLOCKS[kind] / 10**6)) % (1 << 32)
        return True

    def wall(self, seconds: float) -> float:
        """Return the time of day for a position on ffmpeg's clock."""
        if self._began is None:
            self._began = time.time() - seconds
        return self._began + seconds


class Pacer:
    """Carries one live view from ffmpeg to the phone."""

    def __init__(self, video: SrtpTarget, audio: SrtpTarget | None = None) -> None:
        self._feeds: list[Feed] = []
        self._current: Feed | None = None
        try:
            with contextlib.ExitStack() as opened:
                folder = opened.enter_context(tempfile.TemporaryDirectory(prefix="live-"))
                self._folder = Path(folder)
                family = socket.AF_INET6 if ":" in video.address else socket.AF_INET
                sock = opened.enter_context(socket.socket(family, socket.SOCK_DGRAM))
                sock.setblocking(False)
                self._video = _Track(video, VIDEO_CLOCK, 0.5, sock)
                self._audio = _Track(audio, OPUS_CLOCK, 5.0, sock) if audio else None
                self._opened = opened.pop_all()
        except (OSError, ValueError, pylibsrtp.Error) as err:
            raise FfmpegError(f"Cannot prepare the video: {err}") from err

    @property
    def still_for(self) -> float | None:
        """Seconds since the last video packet, or ``None`` before the first."""
        when = self._video.last_sent
        return None if when is None else asyncio.get_running_loop().time() - when

    def feed(self) -> Feed:
        """Open the door for an ffmpeg. The first one is live at once.

        Any other takes over with its first video packet.
        """
        try:
            feed = Feed(self._folder, str(len(self._feeds)), self._opened)
        except OSError as err:
            raise FfmpegError(f"Cannot prepare the video: {err}") from err
        self._feeds.append(feed)
        if self._current is None:
            self._use(feed)
        feed.tasks = [
            asyncio.create_task(self._carry_video(feed)),
            asyncio.create_task(self._carry_audio(feed)),
        ]
        return feed

    @staticmethod
    def retire(feed: Feed) -> None:
        """Take nothing more from this feed; its ffmpeg must end now."""
        feed.retired = True
        for task in feed.tasks:
            task.cancel()
        for sock in feed.sockets:
            sock.close()

    def _use(self, feed: Feed) -> None:
        self._current = feed
        feed.live.set()

    async def _carry_video(self, feed: Feed) -> None:
        loop = asyncio.get_running_loop()
        sent, since = 0, loop.time()
        while True:
            packet = await loop.sock_recv(feed.sockets[0], MAX_PACKET)
            if feed.is_report(0, packet):
                continue
            if feed is not self._current:
                if feed.live.is_set() or feed.retired:
                    continue
                self._use(feed)
            self._video.send(packet, feed, feed.bases[0] or 0)
            sent += 1
            now = loop.time()
            if now - since >= GAP:
                sent, since = 0, now
                # On a busy server ffmpeg may always be ahead. Others need a turn too.
                await asyncio.sleep(0)
            elif sent >= BURST:
                await asyncio.sleep(since + GAP - now)
                sent, since = 0, loop.time()

    async def _carry_audio(self, feed: Feed) -> None:
        loop = asyncio.get_running_loop()
        while True:
            packet = await loop.sock_recv(feed.sockets[1], MAX_PACKET)
            if feed.is_report(1, packet):
                continue
            if feed is self._current and self._audio is not None:
                self._audio.send(packet, feed, feed.bases[1] or 0)

    async def close(self) -> None:
        tasks = [task for feed in self._feeds for task in feed.tasks]
        for task in tasks:
            task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._opened.close()
