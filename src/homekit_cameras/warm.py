"""Keeps a camera's stream open, so that a live view starts at once.

A view can only start with a keyframe, and a camera sends one every few
seconds. This reads the stream all the time, without decoding it, and holds
what came since the last keyframe. A new ffmpeg gets that first and then goes
on with the live stream. To ffmpeg it is an ordinary RTSP camera on the
loopback interface.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import struct
from collections.abc import Callable
from dataclasses import dataclass, field

from .relay import Door, RtspRelay, facts
from .tls import CertificateError

log = logging.getLogger(__name__)

REQUEST_TIMEOUT = 10.0
# A camera that sends nothing for this long is gone.
SILENCE = 10.0
# Older than this, the last packet does not count as live any more.
FRESH = 2.0
KEEP_ALIVE = 15.0
# How often to look whether another stream is wanted.
CHECK = 2.0
# Wait this long for more packets, as handling each on its own takes more CPU. Not
# after as much data as this, because then a large picture is on its way.
GATHER = 0.01
PLENTY = 32768
MAX_RETRY = 60.0
# More than this since the last keyframe is not worth the memory.
MAX_HELD = 32 * 1024 * 1024
# An ffmpeg that is this far behind does not catch up.
MAX_UNSENT = 32 * 1024 * 1024
# ffmpeg says something every half minute at the latest. Without that it is gone.
IDLE = 120.0
MAX_HEAD = 65536
MAX_BUFFER = 1 << 20
_HEAD_END = b"\r\n\r\n"
_LENGTH = re.compile(rb"\r\ncontent-length:[ \t]*(\d{1,6})", re.IGNORECASE)
_RTCP_TYPES = range(200, 212)
_SENDER_REPORT = 200
# The time of day and the RTP time in a sender report.
_REPORT = struct.Struct("!QI")


class StreamGone(Exception):
    """The stream ended or never worked."""


def starts_keyframe(packet: bytes, codec: str) -> bool:
    """Whether an RTP packet belongs to a picture that decoding can start with."""
    at = 12 + 4 * (packet[0] & 0x0F)
    if packet[0] & 0x10 and len(packet) >= at + 4:
        at += 4 + 4 * int.from_bytes(packet[at + 2 : at + 4])
    if len(packet) < at + 3:
        return False
    if codec == "H264":
        kind = packet[at] & 0x1F
        if kind == 28:  # a part of a larger unit
            kind = packet[at + 1] & 0x1F if packet[at + 1] & 0x80 else 0
        elif kind == 24 and len(packet) > at + 3:  # several small ones
            kind = packet[at + 3] & 0x1F
        return kind in (5, 7)
    kind = packet[at] >> 1 & 0x3F
    if kind == 49:
        kind = packet[at + 2] & 0x3F if packet[at + 2] & 0x80 else 0
    elif kind == 48 and len(packet) > at + 4:
        kind = packet[at + 4] >> 1 & 0x3F
    return 16 <= kind <= 21 or kind in (32, 33)


@dataclass
class _Track:
    kind: str
    control: str
    codec: str
    # How far the RTP times go in a second.
    clock: int


@dataclass(eq=False)
class _Reader:
    """An ffmpeg that reads along."""

    writer: asyncio.StreamWriter
    # The address that it came in with.
    url: str = ""
    # Its channel for each of the camera's.
    channels: dict[int, int] = field(default_factory=dict)

    def send(self, channel: int, packet: bytes) -> None:
        own = self.channels.get(channel)
        # An ffmpeg that has just ended is still in the list for a moment.
        if own is not None and not self.writer.is_closing():
            self.writer.write(b"$" + bytes([own]) + len(packet).to_bytes(2) + packet)


class _Connection:
    """One RTSP connection to the console."""

    def __init__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, url: str
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._url = url
        self._count = 0
        self._session = ""
        self._buffer = b""
        # Whether the last read brought so much that more is waiting.
        self.plenty = False
        self.sdp = ""
        self.tracks: list[_Track] = []

    async def open(self) -> None:
        """Ask for all tracks and start them."""
        head, body = await self._request("DESCRIBE", self._url, "Accept: application/sdp\r\n")
        self.sdp = body.decode(errors="replace")
        self.tracks = _tracks(self.sdp)
        if not any(track.kind == "video" for track in self.tracks):
            raise StreamGone("The stream has no video that can be kept")
        found = re.search(rb"\r\ncontent-base:[ \t]*(\S+)", head, re.IGNORECASE)
        base = found[1].decode("latin-1") if found else self._url
        base += "" if base.endswith("/") else "/"
        for index, track in enumerate(self.tracks):
            ports = f"{index * 2}-{index * 2 + 1}"
            head, _ = await self._request(
                "SETUP",
                _join(base, track.control),
                f"Transport: RTP/AVP/TCP;unicast;interleaved={ports}\r\n",
            )
            if f"interleaved={ports}".encode() not in head:
                raise StreamGone("The console uses other channels than it was asked for")
            if found := re.search(rb"\r\nsession:[ \t]*([^\s;]+)", head, re.IGNORECASE):
                self._session = f"Session: {found[1].decode('latin-1')}\r\n"
        await self._request("PLAY", self._url, "Range: npt=0.000-\r\n")

    def keep_alive(self) -> None:
        """Tell the console that someone is still there, in the two ways ffmpeg does."""
        self._send("OPTIONS", self._url, "")
        for index in range(len(self.tracks)):
            report = struct.pack("!BBHI", 0x80, 201, 1, 1)
            self._writer.write(b"$" + bytes([index * 2 + 1]) + len(report).to_bytes(2) + report)

    def _send(self, method: str, url: str, headers: str) -> None:
        self._count += 1
        head = f"{method} {url} RTSP/1.0\r\nCSeq: {self._count}\r\n{self._session}{headers}\r\n"
        self._writer.write(head.encode())

    async def _request(self, method: str, url: str, headers: str) -> tuple[bytes, bytes]:
        self._send(method, url, headers)
        while True:
            for channel, data in self._split():
                # Pictures that are faster than the answer are lost, like all before.
                if channel is None:
                    head, _, body = data.partition(_HEAD_END)
                    if not re.match(rb"RTSP/1\.\d 200 ", head):
                        status = head.split(b"\r\n", 1)[0].decode("latin-1")
                        raise StreamGone(f"The console refused the stream ({status[:60]})")
                    return head, body
            await self._fill()

    async def _fill(self) -> None:
        if not (data := await self._reader.read(65536)):
            raise StreamGone("The console closed the stream")
        self._buffer += data
        self.plenty = len(data) >= PLENTY

    async def packets(self) -> list[tuple[int, bytes]]:
        """Return the next packets with their channels."""
        await self._fill()
        return [(channel, data) for channel, data in self._split() if channel is not None]

    def _split(self) -> list[tuple[int | None, bytes]]:
        """Take the complete packets and answers (channel ``None``) from the buffer."""
        buffer, at, parts = self._buffer, 0, list[tuple[int | None, bytes]]()
        size = len(buffer)
        while at < size:
            if buffer[at] == 0x24:  # $
                if size < at + 4:
                    break
                end = at + 4 + (buffer[at + 2] << 8 | buffer[at + 3])
                if size < end:
                    break
                parts.append((buffer[at + 1], buffer[at + 4 : end]))
            else:
                head_end = buffer.find(_HEAD_END, at)
                if head_end < 0:
                    if size - at > MAX_HEAD:
                        raise StreamGone("The console sent something that is not RTSP")
                    break
                head = buffer[at : head_end + 2]
                length = _LENGTH.search(head)
                end = head_end + 4 + (int(length[1]) if length else 0)
                if size < end:
                    if end - at > MAX_BUFFER:
                        raise StreamGone("The console sent too long an answer")
                    break
                parts.append((None, buffer[at:end]))
            at = end
        self._buffer = buffer[at:]
        return parts


def _join(base: str, control: str) -> str:
    return control if control.startswith(("rtsp://", "rtsps://")) else base + control


def _tracks(sdp: str) -> list[_Track]:
    tracks: list[_Track] = []
    for part in re.split(r"(?m)^(?=m=)", sdp.replace("\r\n", "\n"))[1:]:
        kind = part[2:].split(" ", 1)[0]
        control = re.search(r"(?m)^a=control:(\S+)", part)
        codec = re.search(r"(?m)^a=rtpmap:\d+ ([^/\s]+)/(\d+)", part)
        name = codec[1].upper() if codec else ""
        wanted = kind == "audio" or (kind == "video" and name in ("H264", "H265"))
        if wanted and control and codec and kind not in (track.kind for track in tracks):
            tracks.append(_Track(kind, control[1], name, int(codec[2])))
    return tracks


class WarmStream:
    """Holds the newest pictures of one camera for whoever wants to watch."""

    def __init__(self, label: Callable[[], str], source: Callable[[], str | None]) -> None:
        """``source`` returns the URL that should be open now, or nothing."""
        self._label = label
        self._source = source
        self._relay: RtspRelay | None = None
        self._server: asyncio.Server | None = None
        self._task: asyncio.Task[None] | None = None
        # Cuts the pause before the next try short.
        self._wake = asyncio.Event()
        self._clients: set[asyncio.Task[None]] = set()
        self._door = Door()
        self._port = 0
        # Why there is no open stream now, and what the log says about it.
        self.last_error: str | None = None
        self._logged: str | None = None
        self._clear()

    def _clear(self) -> None:
        self._url: str | None = None
        self._sdp = ""
        self._tracks: list[_Track] = []
        self._video = -1
        # The packets of the picture track since the last keyframe.
        self._held: list[bytes] = []
        self._held_bytes = 0
        # Where in there the newest picture starts, and its time.
        self._picture_at = 0
        self._picture_time = -1
        # The camera's last report for each track, which ties their clocks.
        self._reports: dict[int, bytes] = {}
        self._heard_at = float("-inf")
        self._readers: set[_Reader] = set()

    def start(self, relay: RtspRelay) -> None:
        if self._task is None:
            self._relay = relay
            self._task = asyncio.create_task(self._run())

    def wake(self) -> None:
        """Try again at once, because the camera is back."""
        self._wake.set()

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
        tasks = [*self._clients, *([self._task] if self._task else [])]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def has(self, url: str) -> bool:
        """Whether a view of this stream can start at once."""
        age = asyncio.get_running_loop().time() - self._heard_at
        return self._url == url and bool(self._held) and age < FRESH

    @property
    def facts(self) -> str | None:
        """What the console said about the open stream, only good for comparing."""
        return facts(self._sdp) or None

    def local_url(self) -> str:
        """Return an address for one connection."""
        return f"rtsp://127.0.0.1:{self._port}{self._door.add()}"

    async def _run(self) -> None:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0, limit=MAX_HEAD)
        self._port = self._server.sockets[0].getsockname()[1]
        delay = 1.0
        loop = asyncio.get_running_loop()
        while True:
            if (url := self._source()) is None:
                self.last_error = None
                await asyncio.sleep(CHECK)
                continue
            began = loop.time()
            try:
                await self._read(url)
                delay = 1.0
                continue
            except (StreamGone, OSError, TimeoutError, CertificateError) as err:
                self.last_error = str(err) or type(err).__name__
            except Exception as err:
                # Without this no view would ever start at once again.
                self.last_error = f"Unexpected: {type(err).__name__}"
                log.exception("%s: the open stream failed", self._label())
            if loop.time() - began > 60:
                delay = 1.0
            if self.last_error != self._logged:
                self._logged = self.last_error
                log.warning("%s: no open stream: %s", self._label(), self.last_error)
            try:
                async with asyncio.timeout(delay):
                    await self._wake.wait()
                delay = 1.0
            except TimeoutError:
                delay = min(delay * 2, MAX_RETRY)
            self._wake.clear()

    async def _read(self, url: str) -> None:
        """Read until another stream is wanted and nobody watches this one."""
        assert self._relay is not None  # noqa: S101
        loop = asyncio.get_running_loop()
        writer: asyncio.StreamWriter | None = None
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                reader, writer, address = await self._relay.connect(url)
                connection = _Connection(reader, writer, address)
                await connection.open()
            self._url, self._sdp, self._tracks = url, connection.sdp, connection.tracks
            self._video = next(i for i, t in enumerate(self._tracks) if t.kind == "video") * 2
            if self._logged is not None:
                log.info("%s: the stream is open again", self._label())
            self.last_error = self._logged = None
            heard = checked = kept = loop.time()
            while True:
                try:
                    async with asyncio.timeout(CHECK):
                        packets = await connection.packets()
                except TimeoutError:
                    packets = []
                now = loop.time()
                if packets:
                    heard = now
                    self._take(packets, now)
                elif now - heard > SILENCE:
                    raise StreamGone("The camera sent no video")
                if now - kept >= KEEP_ALIVE:
                    kept = now
                    connection.keep_alive()
                if now - checked >= CHECK:
                    checked = now
                    if not self._readers and self._source() != url:
                        return
                if not connection.plenty:
                    await asyncio.sleep(GATHER)
        finally:
            if writer is not None:
                writer.transport.abort()
            # They get the stream from somewhere else now.
            for other in self._readers:
                other.writer.transport.abort()
            self._clear()

    def _take(self, packets: list[tuple[int, bytes]], now: float) -> None:
        for channel, packet in packets:
            if len(packet) < 12:
                continue
            if packet[1] in _RTCP_TYPES:
                if packet[1] == _SENDER_REPORT and len(packet) >= 28:
                    self._reports[channel] = packet
            elif channel == self._video:
                self._hold(packet)
                self._heard_at = now
            for reader in self._readers:
                reader.send(channel, packet)
        for reader in list(self._readers):
            if reader.writer.transport.get_write_buffer_size() > MAX_UNSENT:
                self._readers.discard(reader)
                reader.writer.transport.abort()

    def _hold(self, packet: bytes) -> None:
        time = int.from_bytes(packet[4:8])
        if time != self._picture_time:
            self._picture_time = time
            self._picture_at = len(self._held)
        if self._picture_at and starts_keyframe(packet, self._tracks[self._video // 2].codec):
            del self._held[: self._picture_at]
            self._held_bytes = sum(map(len, self._held))
            self._picture_at = 0
        elif not self._held and not starts_keyframe(packet, self._tracks[self._video // 2].codec):
            return
        self._held.append(packet)
        self._held_bytes += len(packet)
        if self._held_bytes > MAX_HELD:
            # Too long without a keyframe. Views start as usual until the next.
            self._held.clear()
            self._held_bytes = self._picture_at = 0

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(self._serve(reader, writer))
        self._clients.add(task)
        task.add_done_callback(self._clients.discard)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Answer an ffmpeg like a camera would."""
        client = _Reader(writer)
        # The numbers of the tracks belong to this connection to the console.
        url, tracks = self._url, len(self._tracks)
        try:
            if (entry := await self._door.enter(reader, writer, self._port)) is None:
                return
            client.url = f"rtsp://127.0.0.1:{self._port}{entry[0]}"
            request = entry[2]
            with contextlib.suppress(
                *(asyncio.IncompleteReadError, asyncio.LimitOverrunError),
                *(OSError, TimeoutError, ValueError),
            ):
                while self._url == url:
                    if request:
                        text = request.decode("latin-1")
                        method, target, _ = text.split("\r\n", 1)[0].split(" ")
                        if not target.startswith(client.url):
                            return
                        writer.write(self._answer(method, target, text, client, tracks))
                        if method == "PLAY":
                            self._join(client)
                        await writer.drain()
                    async with asyncio.timeout(IDLE):
                        request = await _next_request(reader)
        finally:
            self._readers.discard(client)
            writer.transport.abort()

    def _answer(self, method: str, target: str, text: str, client: _Reader, tracks: int) -> bytes:
        count = re.search(r"(?im)^cseq:[ \t]*(\d+)", text)
        head = f"CSeq: {count[1] if count else 0}\r\nSession: 1;timeout=60\r\n"
        body, status = "", "200 OK"
        if method == "OPTIONS":
            head += "Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN\r\n"
        elif method == "DESCRIBE":
            body = self._description()
            head += f"Content-Base: {client.url}/\r\nContent-Type: application/sdp\r\n"
            head += f"Content-Length: {len(body.encode())}\r\n"
        elif method == "SETUP":
            track = re.search(r"/track(\d)$", target)
            ports = re.search(r"interleaved=(\d{1,3})-(\d{1,3})", text)
            if track is None or ports is None or int(track[1]) >= tracks:
                status = "461 Unsupported Transport"
            else:
                for offset in (0, 1):
                    client.channels[int(track[1]) * 2 + offset] = int(ports[offset + 1]) & 0xFF
                head += f"Transport: RTP/AVP/TCP;unicast;{ports[0]}\r\n"
        return f"RTSP/1.0 {status}\r\n{head}\r\n{body}".encode()

    def _description(self) -> str:
        """Return the camera's description with only the kept tracks, at their new places."""
        common, *parts = re.split(r"(?m)^(?=m=)", self._sdp.replace("\r\n", "\n"))
        text = re.sub(r"(?m)^a=control:.*\n?", "", common)
        for index, track in enumerate(self._tracks):
            part = next(p for p in parts if f"a=control:{track.control}" in p.split("\n"))
            text += re.sub(r"(?m)^a=control:.*$", f"a=control:track{index}", part)
        return text.replace("\n", "\r\n")

    def _join(self, client: _Reader) -> None:
        """Send what was held, and from now on everything.

        ffmpeg must decode all pictures since the keyframe, but only the newest
        is worth showing. So the others get times right before it.
        """
        times: dict[bytes, int] = {}
        for packet in self._held:
            times.setdefault(packet[4:8], len(times))
        first = self._picture_time - (len(times) - 1)
        for channel, report in self._reports_for(first):
            client.send(channel, report)
        for packet in self._held:
            time = (first + times[packet[4:8]]) & 0xFFFFFFFF
            client.send(self._video, packet[:4] + time.to_bytes(4) + packet[8:])
        self._readers.add(client)

    def _reports_for(self, first: int) -> list[tuple[int, bytes]]:
        """Return the reports that the camera would send at this time of the video.

        ffmpeg counts from the first report, and takes its first picture for
        the beginning. An old report would leave a gap between the two.
        """
        if (video := self._reports.get(self._video + 1)) is None:
            return []
        clock = self._tracks[self._video // 2].clock
        stamp, time = _REPORT.unpack_from(video, 8)
        moment = stamp + (_signed(first - time) << 32) // clock
        reports = []
        for channel, report in self._reports.items():
            stamp, time = _REPORT.unpack_from(report, 8)
            clock = self._tracks[channel // 2].clock
            time = (time + ((moment - stamp) * clock + (1 << 31) >> 32)) & 0xFFFFFFFF
            now = _REPORT.pack(moment & (1 << 64) - 1, time)
            reports.append((channel, report[:8] + now + report[20:]))
        # The one of the video goes first, as ffmpeg counts from there.
        return sorted(reports, key=lambda item: item[0] != self._video + 1)


async def _next_request(reader: asyncio.StreamReader) -> bytes:
    """Return a request, or nothing for one of the reports between them."""
    first = await reader.readexactly(1)
    if first == b"$":
        head = await reader.readexactly(3)
        await reader.readexactly(int.from_bytes(head[1:]))
        return b""
    return first + await reader.readuntil(_HEAD_END)


def _signed(difference: int) -> int:
    """Return the difference of two RTP times, which start over."""
    return (difference + (1 << 31)) % (1 << 32) - (1 << 31)
