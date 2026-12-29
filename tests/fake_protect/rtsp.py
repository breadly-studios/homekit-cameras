"""An RTSPS server with interleaved RTP, like the console's port 7441."""

from __future__ import annotations

import asyncio
import contextlib
import re
import socket
import ssl
import tempfile
from collections.abc import Callable
from pathlib import Path


class _Forward(asyncio.DatagramProtocol):
    """Puts RTP packets from ffmpeg into the RTSP connection."""

    def __init__(self, session: Session, channel: int) -> None:
        self._session = session
        self._channel = channel

    def datagram_received(self, data: bytes, addr: object) -> None:
        for listener in self._session.audience:
            channel = self._channel + (200 <= data[1] < 212)
            listener.forward(channel, data)
        writer = self._session.writer
        if asyncio.get_running_loop().time() < self._session.joins_at:
            return
        if self._session.frozen:
            return
        if self._session.playing and not writer.is_closing():
            # RTP and its reports (RTCP) have a channel each.
            channel = self._channel + (200 <= data[1] < 212)
            self._session.forward(channel, data)


class Broadcast:
    """A camera that runs all the time, so readers join between two keyframes."""

    def __init__(self, sdp: str, source: Session) -> None:
        self.sdp = sdp
        self.source = source


class Session:
    """One RTSP connection."""

    def __init__(
        self,
        find_clip: Callable[[str], Path | None],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        join_after: float = 0.0,
        broadcasts: dict[Path, Broadcast] | None = None,
        starting: asyncio.Lock | None = None,
    ) -> None:
        self.join_after = join_after
        self._broadcasts = broadcasts
        self._starting = starting or asyncio.Lock()
        # The sessions that get what this one's ffmpeg sends.
        self.audience: set[Session] = set()
        self._listens_to: Session | None = None
        self.sent_bytes = 0
        self._find_clip = find_clip
        self._reader = reader
        self.writer = writer
        self.playing = False
        # The connection stays open but the camera sends nothing.
        self.frozen = False
        # Until then nothing is sent, like joining between two keyframes.
        self.joins_at = 0.0
        self._sockets: list[asyncio.DatagramTransport] = []
        self._process: asyncio.subprocess.Process | None = None
        self.requested_urls: list[str] = []

    async def run(self) -> None:
        try:
            with contextlib.suppress(asyncio.IncompleteReadError, OSError):
                while True:
                    first = await self._reader.readexactly(1)
                    if first == b"$":
                        head = await self._reader.readexactly(3)
                        await self._reader.readexactly(int.from_bytes(head[1:]))
                        continue
                    text = (first + await self._reader.readuntil(b"\r\n\r\n")).decode()
                    await self._answer(text)
        finally:
            await self.close()

    def forward(self, channel: int, data: bytes) -> None:
        if self.playing and not self.writer.is_closing() and not self.frozen:
            self.writer.write(b"$" + bytes([channel]) + len(data).to_bytes(2) + data)
            self.sent_bytes += len(data) + 4

    async def close(self) -> None:
        self.playing = False
        if self._listens_to is not None:
            self._listens_to.audience.discard(self)
        if self._process is not None and self._process.returncode is None:
            self._process.kill()
            await self._process.wait()
        for transport in self._sockets:
            transport.close()
        self.writer.transport.abort()

    async def _answer(self, text: str) -> None:
        method, url, _ = text.split("\r\n", 1)[0].split(" ")
        self.requested_urls.append(url)
        found = re.search(r"^CSeq:\s*(\d+)", text, re.IGNORECASE | re.MULTILINE)
        head = f"CSeq: {found[1] if found else 0}\r\n"
        if method == "OPTIONS":
            self._send("200 OK", head + "Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN\r\n")
        elif method == "DESCRIBE":
            clip = self._find_clip(url)
            if clip is None:
                self._send("404 Not Found", head)
                return
            sdp = await self._description(clip)
            self.joins_at = asyncio.get_running_loop().time() + self.join_after
            head += f"Content-Base: {url}/\r\nContent-Type: application/sdp\r\n"
            self._send("200 OK", head, sdp)
        elif method == "SETUP":
            channels = re.search(r"interleaved=(\d+-\d+)", text)
            if channels is None:
                self._send("461 Unsupported Transport", head)
                return
            transport = f"Transport: RTP/AVP/TCP;unicast;interleaved={channels[1]}\r\n"
            self._send("200 OK", head + transport + "Session: 1;timeout=60\r\n")
        elif method == "PLAY":
            self._send("200 OK", head + "Session: 1\r\n")
            self.playing = True
        else:
            self._send("200 OK", head + "Session: 1\r\n")

    def _send(self, status: str, headers: str, body: str = "") -> None:
        size = f"Content-Length: {len(body.encode())}\r\n" if body else ""
        self.writer.write(f"RTSP/1.0 {status}\r\n{headers}{size}\r\n{body}".encode())

    async def _description(self, clip: Path) -> str:
        if self._broadcasts is None:
            return await self._start_media(clip)
        # Two readers at once must not start two, as nothing would end the first one.
        async with self._starting:
            if clip not in self._broadcasts:
                source = Session(self._find_clip, self._reader, self.writer)
                self._broadcasts[clip] = Broadcast(await source._start_media(clip), source)
        broadcast = self._broadcasts[clip]
        self._listens_to = broadcast.source
        broadcast.source.audience.add(self)
        return broadcast.sdp

    async def _receiver(self, path: Path, channel: int) -> None:
        """Take RTP from ffmpeg. A local socket makes it wait and loses nothing."""
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        sock.bind(str(path))
        sock.setblocking(False)
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: _Forward(self, channel), sock=sock
        )
        self._sockets.append(transport)

    async def _start_media(self, clip: Path) -> str:
        with tempfile.TemporaryDirectory() as folder:
            sdp_file = Path(folder) / "stream.sdp"
            command = ["ffmpeg", "-nostdin", "-loglevel", "error", "-re", "-stream_loop", "-1"]
            command += ["-i", str(clip), "-sdp_file", str(sdp_file)]
            sound = clip.stem.endswith("a")
            for index, kind in enumerate(("v", "a") if sound else ("v",)):
                path = Path(folder) / kind
                await self._receiver(path, index * 2)
                command += ["-map", f"0:{kind}:0", "-c", "copy", "-f", "rtp"]
                command += ["-packetsize", "1300", "-type", "datagram", f"unix:{path}"]
            self._process = await asyncio.create_subprocess_exec(*command)
            async with asyncio.timeout(10):
                while not sdp_file.exists() or sdp_file.read_text().count("m=") < 1 + sound:
                    await asyncio.sleep(0.05)
            await asyncio.sleep(0.1)
            text = sdp_file.read_text()
        text = re.sub(r"(?m)^c=.*$", "c=IN IP4 0.0.0.0", text)
        parts = re.split(r"(?m)^(?=m=)", text.replace("\r\n", "\n"))
        tracks = [f"{part.rstrip()}\na=control:trackID={i}\n" for i, part in enumerate(parts[1:])]
        return (parts[0] + "".join(tracks)).replace("\n", "\r\n")


class RtspServer:
    def __init__(self, find_clip: Callable[[str], Path | None], context: ssl.SSLContext) -> None:
        self._find_clip = find_clip
        self._context = context
        self._server: asyncio.Server | None = None
        self.sessions: set[Session] = set()
        self.port = 0
        self.join_after = 0.0
        self.silent = False
        # With this the cameras run on while nobody reads them.
        self.broadcasts: dict[Path, Broadcast] | None = None
        self._starting = asyncio.Lock()
        self.sent_bytes = 0

    async def start(self, host: str, port: int) -> None:
        self._server = await asyncio.start_server(self._serve, host, port, ssl=self._context)
        self.port = self._server.sockets[0].getsockname()[1]

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.silent:
            with contextlib.suppress(OSError):
                await reader.read()
            writer.close()
            return
        session = Session(
            self._find_clip, reader, writer, self.join_after, self.broadcasts, self._starting
        )
        self.sessions.add(session)
        try:
            await session.run()
        finally:
            self.sessions.discard(session)
            self.sent_bytes += session.sent_bytes

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
        for session in list(self.sessions):
            await session.close()
        for broadcast in (self.broadcasts or {}).values():
            await broadcast.source.close()
