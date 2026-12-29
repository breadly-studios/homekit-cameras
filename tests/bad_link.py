"""A phone behind a bad connection, without needing rights over the network.

It gets the packets of a live view, loses, delays and limits them, and judges
the picture that is left. Like a phone it reports its losses (RTCP).
"""

from __future__ import annotations

import asyncio
import base64
import os
import random
import struct
from dataclasses import dataclass, field

import pylibsrtp

PHONE = "127.0.0.2"
APP = "127.0.0.1"
IDR = 5
# How much a full link holds back before it drops packets.
QUEUE_SECONDS = 0.3


@dataclass
class Link:
    loss: float = 0.0
    jitter: float = 0.0
    kbps: float = float("inf")


@dataclass
class Picture:
    """One frame as it arrived."""

    when: float
    time: int
    key: bool = False
    packets: int = 0
    complete: bool = False


@dataclass
class BadLink(asyncio.DatagramProtocol):
    link: Link
    key: bytes = field(default_factory=lambda: os.urandom(30))
    port: int = 0

    async def open(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._random = random.Random(1)
        self._srtp = pylibsrtp.Session(self._policy(pylibsrtp.Policy.SSRC_ANY_INBOUND))
        self._reports = pylibsrtp.Session(self._policy(pylibsrtp.Policy.SSRC_ANY_OUTBOUND))
        self._transport, _ = await self._loop.create_datagram_endpoint(
            lambda: self, local_addr=(PHONE, self.port)
        )
        self.port = self._transport.get_extra_info("sockname")[1]
        # Arrived packets: number, frame time, whether last or key, size, when.
        self.packets: list[tuple[int, int, bool, bool, int, float]] = []
        self._free_at = 0.0
        self._highest = self._ssrc = 0
        self._reporter = asyncio.create_task(self._report())

    def _policy(self, direction: int) -> pylibsrtp.Policy:
        return pylibsrtp.Policy(
            key=self.key,
            ssrc_type=direction,
            srtp_profile=pylibsrtp.Policy.SRTP_PROFILE_AES128_CM_SHA1_80,
        )

    def datagram_received(self, data: bytes, addr: object) -> None:
        now = self._loop.time()
        if self._random.random() < self.link.loss:
            return
        start = max(now, self._free_at)
        if start - now > QUEUE_SECONDS:
            return
        self._free_at = start + len(data) * 8 / 1000 / self.link.kbps
        delay = self._free_at - now + self._random.random() * self.link.jitter
        self._loop.call_later(delay, self._arrived, data)

    def _arrived(self, data: bytes) -> None:
        if 200 <= data[1] < 212:
            return
        packet = self._srtp.unprotect(data)
        number, time, self._ssrc = struct.unpack_from("!HII", packet, 2)
        number = self._highest + (number - self._highest + 0x8000) % 0x10000 - 0x8000
        self._highest = max(self._highest, number)
        kind = packet[12] & 0x1F
        if kind == 28:
            kind = packet[13] & 0x1F
        self.packets.append(
            (number, time, bool(packet[1] & 0x80), kind == IDR, len(data), self._loop.time())
        )

    async def _report(self) -> None:
        reported = 0
        while True:
            await asyncio.sleep(0.5)
            if not self.packets:
                continue
            reported = reported or self.packets[0][0] - 1
            expected = self._highest - reported
            got = sum(1 for p in self.packets if p[0] > reported)
            reported = self._highest
            lost = max(0, round(256 * (1 - got / expected))) if expected else 0
            block = struct.pack("!IB19x", self._ssrc, min(lost, 255))
            report = struct.pack("!BBHI", 0x81, 201, 7, 1) + block
            self._transport.sendto(self._reports.protect_rtcp(report), (APP, self.port))

    def pictures(self) -> list[Picture]:
        """Return the frames; each is good if it and all since a keyframe arrived."""
        frames: list[Picture] = []
        intact, last = False, None
        for number, time, end, key, _, when in sorted(self.packets):
            if last is not None and number != last + 1:
                intact = False
            last = number
            if not frames or frames[-1].time != time:
                frames.append(Picture(when, time))
            frame = frames[-1]
            if key and not frame.key:
                frame.key = intact = True
            frame.packets += 1
            frame.when = max(frame.when, when)
            frame.complete = intact and end
        return frames

    def good_share(self, start: float, end: float) -> float:
        """Return the share of this time in which the phone had good pictures."""
        times = [f.when for f in self.pictures() if f.complete and start <= f.when <= end]
        # A picture counts for as long as it takes to notice a break.
        return min(1.0, sum(min(b - a, 0.1) for a, b in _pairs(times, end)) / (end - start))

    def kbps(self, start: float, end: float) -> float:
        return sum(p[4] for p in self.packets if start <= p[5] < end) * 8 / 1000 / (end - start)

    def close(self) -> None:
        self._reporter.cancel()
        self._transport.close()

    @property
    def base64_key(self) -> str:
        return base64.b64encode(self.key).decode()


def _pairs(times: list[float], end: float) -> list[tuple[float, float]]:
    return list(zip(times, [*times[1:], end], strict=True))
