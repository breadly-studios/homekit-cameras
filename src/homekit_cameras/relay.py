"""A local RTSP door to the console's RTSPS port, for ffmpeg.

ffmpeg cannot check a pinned certificate. This relay listens on the loopback
interface, opens the verified TLS connection itself and passes the data on.
It restores the original address in ffmpeg's requests, so the console sees
an ordinary RTSPS client.

Every user of the server can see the command line of ffmpeg and with it the
local address. So each address lets one connection in and is used up then.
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
# How long an address waits for its ffmpeg, and a connection for its first request.
UNUSED = 60.0
FIRST_REQUEST = 10.0
# An ffmpeg asks at once. Many may come in the same moment, when all cameras are back.
PROMPT = 1.0
MAX_ARRIVING = 256
# Connections that have not asked for anything after that time.
MAX_WAITING = 16
# A connection on which nothing moves for this long is dead.
IDLE = 120.0
MAX_BODY = 65536
# What tells one kind of stream from another in its description.
_FACTS = re.compile(r"(?m)^(?:m=(?:video|audio)|a=(?:rtpmap|fmtp|framesize|x-dimensions):)[^\r\n]*")
_LENGTH = re.compile(rb"\r\ncontent-length:\s*(\d+)", re.IGNORECASE)


def facts(description: str) -> str:
    """Return the parts of a description (SDP) that say what kind of stream it is."""
    return "\n".join(_FACTS.findall(description))


def _length(head: bytes) -> int | None:
    """Return the size of what follows, or nothing if it is not given."""
    return int(found[1]) if (found := _LENGTH.search(head)) else None


class Door:
    """Lets each ffmpeg in once, by a name that was made for it."""

    def __init__(self) -> None:
        # What each name stands for, and when it was made.
        self._names: dict[str, tuple[str, float]] = {}
        # Both without a request so far, the oldest first.
        self._arriving: dict[asyncio.StreamWriter, None] = {}
        self._waiting: dict[asyncio.StreamWriter, None] = {}

    def add(self, meaning: str = "") -> str:
        """Return a new name, which starts with a slash."""
        now = asyncio.get_running_loop().time()
        self._names = {k: v for k, v in self._names.items() if now - v[1] < UNUSED}
        name = f"/{secrets.token_hex(16)}"
        self._names[name] = meaning, now
        return name

    async def enter(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, port: int
    ) -> tuple[str, str, bytes] | None:
        """Wait for the first request, and return its name, the meaning and the request.

        The name is used up then. Without a valid one there is no result.
        """
        self._arriving[writer] = None
        self._limit(self._arriving, MAX_ARRIVING)
        silent = asyncio.get_running_loop().call_later(PROMPT, self._still_silent, writer)
        try:
            async with asyncio.timeout(FIRST_REQUEST):
                request = await reader.readuntil(b"\r\n\r\n")
        except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            return None
        finally:
            silent.cancel()
            self._arriving.pop(writer, None)
            self._waiting.pop(writer, None)
        address = rf"[A-Z_]+ rtsp://127\.0\.0\.1:{port}(/[0-9a-f]{{32}})[/ ]".encode()
        if (match := re.match(address, request)) is None:
            return None
        meaning, made = self._names.pop(name := match[1].decode(), ("", float("-inf")))
        if asyncio.get_running_loop().time() - made >= UNUSED:
            return None
        return name, meaning, request

    def _still_silent(self, writer: asyncio.StreamWriter) -> None:
        if writer in self._arriving:
            del self._arriving[writer]
            self._waiting[writer] = None
            self._limit(self._waiting, MAX_WAITING)

    @staticmethod
    def _limit(connections: dict[asyncio.StreamWriter, None], most: int) -> None:
        if len(connections) > most:
            oldest = next(iter(connections))
            del connections[oldest]
            oldest.transport.abort()


class RtspRelay:
    """Forwards to one host and port, which are fixed when it is made."""

    def __init__(self, trust: Trust) -> None:
        self._trust = trust
        self._server: asyncio.Server | None = None
        self._port = 0
        self._tasks: set[asyncio.Task[None]] = set()
        self.last_error: str | None = None
        # Its names stand for stream paths.
        self._door = Door()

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
        """Return a loopback URL for a stream URL from the API, for one connection.

        Only the path is used. The console may name an address that this
        host cannot reach, and SRTP inside TLS would encrypt twice. The path
        is a lasting key to the stream, so it does not appear in the result.
        """
        return f"rtsp://127.0.0.1:{self._port}{self._door.add(urlsplit(rtsps_url).path)}"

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
                length = _length(head)
                if not re.match(rb"RTSP/1\.\d 200 ", head):
                    return ""
                if length is None or length > MAX_BODY:
                    return None
                body = (await reader.readexactly(length)).decode(errors="replace")
        except (
            *(OSError, TimeoutError, CertificateError),
            *(asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError),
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
            if (entry := await self._door.enter(reader, writer, self._port)) is None:
                return
            async with asyncio.timeout(CONNECT_TIMEOUT):
                context = await self._trust.context()
                up_reader, upstream = await asyncio.open_connection(host, port, ssl=context)
            self.last_error = None
            name = f"[{host}]" if ":" in host else host
            local, path, request = entry
            requests = _Requests(
                f"rtsp://127.0.0.1:{self._port}{local}".encode(),
                f"rtsps://{name}:{port}{path}".encode(),
            )
            answers = _Answers()
            pumps = {
                asyncio.create_task(requests.pump(request, reader, upstream)),
                asyncio.create_task(answers.pump(up_reader, writer)),
            }
            moved = -1
            try:
                # Asked now and then only, as a stream has many packets.
                while moved != (moved := requests.moved + answers.moved):
                    done, _ = await asyncio.wait(
                        pumps, timeout=IDLE, return_when=asyncio.FIRST_COMPLETED
                    )
                    if done:
                        break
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


class _Requests:
    """Passes on ffmpeg's requests and the RTCP packets between them."""

    def __init__(self, local: bytes, original: bytes) -> None:
        self._local = local
        self._original = original
        self.moved = 0

    async def pump(
        self, request: bytes, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        with contextlib.suppress(
            asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError, ValueError
        ):
            while True:
                if request:
                    length = _length(request) or 0
                    if length > MAX_BODY:
                        return
                    body = await reader.readexactly(length)
                    writer.write(request.replace(self._local, self._original) + body)
                await writer.drain()
                self.moved += 1
                request = await reader.readexactly(1)
                if request == b"$":
                    head = await reader.readexactly(3)
                    body = await reader.readexactly(int.from_bytes(head[1:]))
                    writer.write(request + head + body)
                    request = b""
                else:
                    request += await reader.readuntil(b"\r\n\r\n")


class _Answers:
    """Passes on what the console sends."""

    def __init__(self) -> None:
        self.moved = 0

    async def pump(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError):
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
                self.moved += 1
