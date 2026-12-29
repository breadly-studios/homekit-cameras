"""A small WebSocket client (RFC 6455): text messages, no extensions."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import os
import ssl
from collections.abc import Mapping
from enum import IntEnum
from types import TracebackType

MAX_MESSAGE = 8 * 1024 * 1024
CONNECT_TIMEOUT = 15.0
_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WebSocketError(Exception):
    """The connection failed or the peer broke the protocol."""


class HandshakeRefused(WebSocketError):
    """The server answered the upgrade with an HTTP status."""

    def __init__(self, status: int) -> None:
        super().__init__(f"WebSocket refused with HTTP {status}")
        self.status = status


class Opcode(IntEnum):
    CONTINUATION = 0x0
    TEXT = 0x1
    BINARY = 0x2
    CLOSE = 0x8
    PING = 0x9
    PONG = 0xA


def accept_key(key: str) -> str:
    """Return the Sec-WebSocket-Accept value for a key."""
    digest = hashlib.sha1((key + _GUID).encode(), usedforsecurity=False).digest()
    return base64.b64encode(digest).decode()


def _apply_mask(payload: bytes, mask: bytes) -> bytes:
    if not payload:
        return b""
    size = len(payload)
    repeated = (mask * (size // 4 + 1))[:size]
    return (int.from_bytes(payload) ^ int.from_bytes(repeated)).to_bytes(size)


def encode_frame(opcode: Opcode, payload: bytes, *, masked: bool, final: bool = True) -> bytes:
    """Return one frame. Clients must mask, servers must not."""
    head = bytes([(0x80 if final else 0) | opcode])
    flag = 0x80 if masked else 0
    if len(payload) < 126:
        head += bytes([flag | len(payload)])
    elif len(payload) < 65536:
        head += bytes([flag | 126]) + len(payload).to_bytes(2)
    else:
        head += bytes([flag | 127]) + len(payload).to_bytes(8)
    if not masked:
        return head + payload
    mask = os.urandom(4)
    return head + mask + _apply_mask(payload, mask)


async def read_frame(reader: asyncio.StreamReader) -> tuple[bool, Opcode, bytes]:
    """Return the next frame as (final, opcode, payload)."""
    first, second = await reader.readexactly(2)
    if first & 0x70:
        raise WebSocketError("The peer used an extension that was not agreed on")
    try:
        opcode = Opcode(first & 0x0F)
    except ValueError as err:
        raise WebSocketError(f"Unknown opcode {first & 0x0F}") from err
    size = second & 0x7F
    if size == 126:
        size = int.from_bytes(await reader.readexactly(2))
    elif size == 127:
        size = int.from_bytes(await reader.readexactly(8))
    if size > MAX_MESSAGE:
        raise WebSocketError("The peer sent a message that is too large")
    mask = await reader.readexactly(4) if second & 0x80 else b""
    payload = await reader.readexactly(size)
    return bool(first & 0x80), opcode, _apply_mask(payload, mask) if mask else payload


class WebSocket:
    """A client connection. Read it with :meth:`receive`."""

    def __init__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, idle: float
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._idle = idle

    @classmethod
    async def connect(
        cls,
        host: str,
        port: int,
        path: str,
        *,
        context: ssl.SSLContext,
        headers: Mapping[str, str],
        idle: float = 30.0,
    ) -> WebSocket:
        """Open a connection. ``idle`` seconds of silence trigger a ping."""
        async with asyncio.timeout(CONNECT_TIMEOUT):
            reader, writer = await asyncio.open_connection(host, port, ssl=context)
            try:
                key = base64.b64encode(os.urandom(16)).decode()
                name = f"[{host}]" if ":" in host else host
                lines = [
                    f"GET {path} HTTP/1.1",
                    f"Host: {name}:{port}",
                    "Upgrade: websocket",
                    "Connection: Upgrade",
                    f"Sec-WebSocket-Key: {key}",
                    "Sec-WebSocket-Version: 13",
                    *(f"{k}: {v}" for k, v in headers.items()),
                ]
                writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
                await writer.drain()
                await cls._check_handshake(reader, key)
            except BaseException:
                writer.transport.abort()
                raise
        return cls(reader, writer, idle)

    @staticmethod
    async def _check_handshake(reader: asyncio.StreamReader, key: str) -> None:
        try:
            raw = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError) as err:
            raise WebSocketError("The server gave no valid answer") from err
        status_line, *header_lines = raw.decode("latin-1").split("\r\n")
        parts = status_line.split(" ", 2)
        if len(parts) < 2 or not parts[1].isdecimal():
            raise WebSocketError("The server gave no valid answer")
        if parts[1] != "101":
            raise HandshakeRefused(int(parts[1]))
        answer = {
            name.strip().lower(): value.strip()
            for name, _, value in (line.partition(":") for line in header_lines if line)
        }
        if answer.get("sec-websocket-accept") != accept_key(key):
            raise WebSocketError("The server did not accept the WebSocket key")

    async def receive(self) -> str:
        """Return the next message; raise when the connection ends."""
        message = b""
        while True:
            final, opcode, payload = await self._next_frame()
            if opcode is Opcode.PING:
                await self._send(Opcode.PONG, payload)
            elif opcode is Opcode.CLOSE:
                raise WebSocketError("The server closed the connection")
            elif opcode is not Opcode.PONG:
                message += payload
                if len(message) > MAX_MESSAGE:
                    raise WebSocketError("The peer sent a message that is too large")
                if final:
                    return message.decode(errors="replace")

    async def _next_frame(self) -> tuple[bool, Opcode, bytes]:
        pinged = False
        # The task survives a timeout, so a slow frame is never cut in half.
        reading = asyncio.ensure_future(read_frame(self._reader))
        try:
            while True:
                done, _ = await asyncio.wait({reading}, timeout=self._idle)
                if done:
                    return reading.result()
                if pinged:
                    raise WebSocketError("The server stopped answering")
                await self._send(Opcode.PING, b"")
                pinged = True
        except (OSError, asyncio.IncompleteReadError) as err:
            raise WebSocketError("The connection was lost") from err
        finally:
            reading.cancel()

    async def _send(self, opcode: Opcode, payload: bytes) -> None:
        self._writer.write(encode_frame(opcode, payload, masked=True))
        await self._writer.drain()

    async def close(self) -> None:
        """Say goodbye and drop the connection."""
        with contextlib.suppress(OSError, TimeoutError):
            async with asyncio.timeout(1):
                await self._send(Opcode.CLOSE, (1000).to_bytes(2))
        self._writer.transport.abort()

    async def __aenter__(self) -> WebSocket:
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        err: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()
