"""A local RTSP door to the console's RTSPS port, for ffmpeg.

ffmpeg cannot check a pinned certificate. This relay listens on the loopback
interface, opens the verified TLS connection itself and passes the data on.
It restores the original address in ffmpeg's requests, so the console sees
an ordinary RTSPS client.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import secrets
import ssl
from urllib.parse import urlsplit

from .tls import CertificateError, Trust

log = logging.getLogger(__name__)
CONNECT_TIMEOUT = 10.0
DESCRIBE_TIMEOUT = 3.0
# What tells one kind of stream from another in its description.
_FACTS = re.compile(r"(?m)^(?:m=(?:video|audio)|a=(?:rtpmap|fmtp|framesize|x-dimensions):)[^\r\n]*")
_LENGTH = re.compile(rb"\r\ncontent-length:\s*(\d+)", re.IGNORECASE)


def facts(description: str) -> str:
    """Return the parts of a description (SDP) that say what kind of stream it is."""
    return "\n".join(_FACTS.findall(description))


class RtspRelay:
    """Forwards to one host and port, which are fixed when it is made."""

    def __init__(self, trust: Trust) -> None:
        self._trust = trust
        self._server: asyncio.Server | None = None
        self._port = 0
        self._tasks: set[asyncio.Task[None]] = set()
        self.last_error: str | None = None
        # Stream paths by their local names, and the other way round.
        self._names: dict[str, str] = {}
        self._paths: dict[bytes, bytes] = {}

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        self._port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    @property
    def upstream_port(self) -> int:
        return self._trust.port

    def local_url(self, rtsps_url: str) -> str:
        """Return the loopback URL for a stream URL from the API.

        Only the path is used. The console may name an address that this
        host cannot reach, and SRTP inside TLS would encrypt twice. The path
        is a lasting key to the stream, and every user of the server can see
        the command line of ffmpeg, so that gets a name for this run only.
        """
        path = urlsplit(rtsps_url).path
        if (name := self._names.get(path)) is None:
            name = self._names[path] = f"/{secrets.token_hex(16)}"
            self._paths[name.encode()] = path.encode()
        return f"rtsp://127.0.0.1:{self._port}{name}"

    async def describe(self, rtsps_url: str) -> str | None:
        """Ask the console what kind of stream this is, without playing it.

        The text is only good for comparing. It is empty if the console refuses
        the stream, and ``None`` if it gives no usable answer.
        """
        host, port = self._trust.host, self._trust.port
        name = f"[{host}]" if ":" in host else host
        url = f"rtsps://{name}:{port}{urlsplit(rtsps_url).path}"
        writer: asyncio.StreamWriter | None = None
        try:
            async with asyncio.timeout(DESCRIBE_TIMEOUT):
                context = await self._trust.context()
                reader, writer = await asyncio.open_connection(host, port, ssl=context)
                request = f"DESCRIBE {url} RTSP/1.0\r\nCSeq: 1\r\nAccept: application/sdp\r\n\r\n"
                writer.write(request.encode())
                head = await reader.readuntil(b"\r\n\r\n")
                length = _LENGTH.search(head)
                if not re.match(rb"RTSP/1\.\d 200 ", head):
                    return ""
                if length is None:
                    return None
                body = (await reader.readexactly(int(length[1]))).decode(errors="replace")
        except (
            *(OSError, TimeoutError, CertificateError),
            *(asyncio.IncompleteReadError, asyncio.LimitOverrunError),
        ):
            return None
        finally:
            if writer is not None:
                writer.transport.abort()
        return facts(body) or None

    async def connect(
        self, rtsps_url: str
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, str]:
        """Open a verified connection for this stream, and return it with the full URL."""
        host, port = self._trust.host, self._trust.port
        name = f"[{host}]" if ":" in host else host
        try:
            context = await self._trust.context()
            reader, writer = await asyncio.open_connection(host, port, ssl=context)
        except ssl.SSLCertVerificationError as err:
            raise await self._trust.explain(err) from err
        return reader, writer, f"rtsps://{name}:{port}{urlsplit(rtsps_url).path}"

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(self._forward(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _forward(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream: asyncio.StreamWriter | None = None
        host, port = self._trust.host, self._trust.port
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                context = await self._trust.context()
                up_reader, upstream = await asyncio.open_connection(host, port, ssl=context)
            self.last_error = None
            name = f"[{host}]" if ":" in host else host
            pumps = {
                asyncio.create_task(self._requests(reader, upstream, f"rtsps://{name}:{port}")),
                asyncio.create_task(_pump(up_reader, writer)),
            }
            try:
                await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for pump in pumps:
                    pump.cancel()
                await asyncio.gather(*pumps, return_exceptions=True)
        except ssl.SSLCertVerificationError as err:
            self._failed(str(await self._trust.explain(err)))
        except (OSError, TimeoutError, CertificateError) as err:
            self._failed(str(err) or type(err).__name__)
        finally:
            writer.transport.abort()
            if upstream is not None:
                upstream.transport.abort()

    def _failed(self, reason: str) -> None:
        self.last_error = reason
        log.warning("Stream connection to the console failed: %s", reason)

    async def _requests(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, origin: str
    ) -> None:
        """Pass on ffmpeg's requests and the RTCP packets between them."""
        local = re.compile(rf"rtsp://127\.0\.0\.1:{self._port}(/[0-9a-f]{{32}})".encode())

        def original(match: re.Match[bytes]) -> bytes:
            return origin.encode() + self._paths.get(match[1], match[1])

        with contextlib.suppress(asyncio.IncompleteReadError, OSError):
            while True:
                first = await reader.readexactly(1)
                if first == b"$":
                    head = await reader.readexactly(3)
                    body = await reader.readexactly(int.from_bytes(head[1:]))
                    writer.write(first + head + body)
                else:
                    text = first + await reader.readuntil(b"\r\n\r\n")
                    length = _LENGTH.search(text)
                    body = await reader.readexactly(int(length[1])) if length else b""
                    writer.write(local.sub(original, text) + body)
                await writer.drain()


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    with contextlib.suppress(OSError):
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
