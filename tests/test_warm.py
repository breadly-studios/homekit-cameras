"""The stream that stays open, between a console and an ffmpeg made of plain sockets."""

from __future__ import annotations

import asyncio
import contextlib
import struct
from collections.abc import AsyncIterator
from typing import cast

import pytest
from conftest import run, until

from homekit_cameras import warm as warm_module
from homekit_cameras.relay import RtspRelay
from homekit_cameras.warm import WarmStream, starts_keyframe

SDP = (
    "v=0\r\ns=x\r\na=control:*\r\n"
    "m=audio 0 RTP/AVP 97\r\na=rtpmap:97 MPEG4-GENERIC/16000/1\r\na=control:trackID=1\r\n"
    "m=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=control:trackID=0\r\n"
)
VIDEO = 2  # the channel, as the video is the second track
IDR, SPS, FRAME = b"\x65key", b"\x67set", b"\x41pic"


def rtp(time: int, payload: bytes) -> bytes:
    return struct.pack("!BBHII", 0x80, 96, 1, time & 0xFFFFFFFF, 7) + payload


def report(time: int) -> bytes:
    return struct.pack("!BBHIQIII", 0x80, 200, 6, 7, 1 << 32, time, 0, 0)


@pytest.mark.parametrize(
    ("payload", "codec", "expected"),
    [
        (b"\x65aa", "H264", True),
        (b"\x67aa", "H264", True),
        (b"\x41aa", "H264", False),
        (b"\x7c\x85a", "H264", True),
        (b"\x7c\x05a", "H264", False),
        (b"\x78\x00\x04\x67aaa", "H264", True),
        (b"\x26\x01a", "H265", True),
        (b"\x42\x01a", "H265", True),
        (b"\x02\x01a", "H265", False),
        (b"\x62\x01\x93", "H265", True),
        (b"\x62\x01\x13", "H265", False),
        (b"", "H264", False),
    ],
)
def test_keyframes_are_recognised(payload: bytes, codec: str, expected: bool) -> None:
    assert starts_keyframe(rtp(0, payload), codec) is expected
    # The same with a header extension of one word.
    extended = bytearray(rtp(0, struct.pack("!HHI", 1, 1, 0) + payload))
    extended[0] |= 0x10
    assert starts_keyframe(bytes(extended), codec) is expected


class Console:
    """Accepts one stream at a time and sends what the test wants."""

    def __init__(self) -> None:
        self.writers: list[asyncio.StreamWriter] = []
        self.asked: list[str] = []

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(asyncio.IncompleteReadError, OSError):
            while True:
                first = await reader.readexactly(1)
                if first == b"$":
                    head = await reader.readexactly(3)
                    await reader.readexactly(int.from_bytes(head[1:]))
                    continue
                text = (first + await reader.readuntil(b"\r\n\r\n")).decode()
                method = text.split(" ", 1)[0]
                self.asked.append(text.split("\r\n", 1)[0])
                line = next(x for x in text.split("\r\n") if x.startswith("CSeq"))
                extra, body = "", ""
                if method == "DESCRIBE":
                    body, extra = SDP, f"Content-Length: {len(SDP)}\r\n"
                if method == "SETUP":
                    ports = text.split("interleaved=")[1].split("\r\n")[0]
                    extra = (
                        f"Transport: RTP/AVP/TCP;interleaved={ports}\r\nSession: 5;timeout=60\r\n"
                    )
                writer.write(f"RTSP/1.0 200 OK\r\n{line}\r\n{extra}\r\n{body}".encode())
                if method == "PLAY":
                    self.writers.append(writer)

    def send(self, *packets: bytes, channel: int = VIDEO) -> None:
        for packet in packets:
            # In two parts, as the network may deliver it.
            data = b"$" + bytes([channel]) + len(packet).to_bytes(2) + packet
            self.writers[-1].write(data[:7])
            self.writers[-1].write(data[7:])


@contextlib.asynccontextmanager
async def warm(source: list[str | None]) -> AsyncIterator[tuple[Console, WarmStream]]:
    console = Console()
    server = await asyncio.start_server(console.serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    class Relay:
        async def connect(self, url: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, str]:
            return *await asyncio.open_connection("127.0.0.1", port), f"rtsps://console{url}"

    stream = WarmStream(lambda: "Yard", lambda: source[0])
    stream.start(cast(RtspRelay, Relay()))
    try:
        yield console, stream
    finally:
        await stream.close()
        server.close()


class Ffmpeg:
    """Joins the stream like ffmpeg does."""

    async def join(self, stream: WarmStream, path: str = "") -> str:
        self.url = url = path or stream.local_url()
        port = int(url.split(":")[2].split("/")[0])
        self.reader, self.writer = await asyncio.open_connection("127.0.0.1", port)
        await self._ask("OPTIONS", url)
        description = await self._ask("DESCRIBE", url)
        for index in (0, 1):
            ports = f"Transport: RTP/AVP/TCP;unicast;interleaved={index * 2}-{index * 2 + 1}\r\n"
            await self._ask("SETUP", f"{url}/track{index}", ports)
        await self._ask("PLAY", url)
        return description

    async def _ask(self, method: str, url: str, headers: str = "") -> str:
        self.writer.write(f"{method} {url} RTSP/1.0\r\nCSeq: 3\r\n{headers}\r\n".encode())
        head = (await self.reader.readuntil(b"\r\n\r\n")).decode()
        assert "200 OK" in head
        if "Content-Length" not in head:
            return ""
        size = int(head.split("Content-Length: ")[1].split("\r\n")[0])
        return (await self.reader.readexactly(size)).decode()

    async def packet(self) -> tuple[int, bytes]:
        head = await self.reader.readexactly(4)
        assert head[:1] == b"$"
        return head[1], await self.reader.readexactly(int.from_bytes(head[2:]))


def test_a_view_gets_everything_since_the_keyframe() -> None:
    async def main() -> None:
        url = "/high"
        async with warm([url]) as (console, stream):
            await until(lambda: console.writers)
            assert not stream.has(url)
            top = (1 << 32) - 3000
            console.send(rtp(1, FRAME))  # nothing can start with this one
            console.send(rtp(1000, SPS), rtp(1000, IDR), rtp(4000, FRAME))
            console.send(report(1000), channel=3)
            console.send(report(9), channel=1)
            # The next keyframe replaces all that, and the times start over.
            console.send(rtp(top - 3000, SPS), rtp(top - 3000, IDR))
            console.send(rtp(top, FRAME), rtp(top, FRAME), rtp(top + 3000, FRAME))
            await until(lambda: len(stream._held) == 5)
            assert stream.has(url)
            assert not stream.has("/low")

            ffmpeg = Ffmpeg()
            description = await ffmpeg.join(stream)
            assert "a=control:track1" in description
            assert "trackID" not in description
            assert stream.facts is not None
            assert "H264" in stream.facts
            got = [await ffmpeg.packet() for _ in range(7)]
            # The reports name the same moment as before, but that of the first picture.
            assert [channel for channel, _ in got[:2]] == [3, 1]
            (moment, video), (also, audio) = (struct.unpack_from("!QI", p, 8) for _, p in got[:2])
            assert moment == also
            assert (moment - (1 << 32)) * 90000 / (1 << 32) == pytest.approx(-1002, abs=0.1)
            assert video == (1 << 32) - 2
            assert audio == (1 << 32) + 9 - round(1002 * 16000 / 90000)
            assert [p[12:] for _, p in got[2:]] == [SPS, IDR, FRAME, FRAME, FRAME]
            # All are placed right before the newest one, whose time is 0 here.
            times = [int.from_bytes(p[4:8]) for _, p in got[2:]]
            assert times == [(1 << 32) - 2, (1 << 32) - 2, (1 << 32) - 1, (1 << 32) - 1, 0]

            console.send(rtp(3000, FRAME))
            console.send(rtp(5, b"sound"), channel=0)
            assert await ffmpeg.packet() == (VIDEO, rtp(3000, FRAME))
            assert await ffmpeg.packet() == (0, rtp(5, b"sound"))

            # Another user of the server can neither guess an address nor use one again.
            for address in (stream.local_url()[:-4] + "0000", ffmpeg.url):
                with pytest.raises((AssertionError, asyncio.IncompleteReadError, OSError)):
                    await Ffmpeg().join(stream, address)
            assert len(stream._readers) == 1
            ffmpeg.writer.close()
            await until(lambda: not stream._readers)

    run(main, 20)


def test_the_stream_comes_back_and_follows_the_camera(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(warm_module, "CHECK", 0.1)
    monkeypatch.setattr(warm_module, "SILENCE", 0.5)
    monkeypatch.setattr(warm_module, "FRESH", 0.3)
    monkeypatch.setattr(warm_module, "KEEP_ALIVE", 0.2)

    async def main() -> None:
        source: list[str | None] = ["/high"]
        async with warm(source) as (console, stream):
            await until(lambda: console.writers)
            console.send(rtp(0, IDR))
            await until(lambda: stream.has("/high"))
            ffmpeg = Ffmpeg()
            await ffmpeg.join(stream)
            await ffmpeg.packet()

            # The console closes the stream: ffmpeg ends too, and a view starts as usual.
            console.writers[0].close()
            assert await ffmpeg.reader.read() == b""
            assert not stream.has("/high")
            await until(lambda: len(console.writers) == 2, 5)
            assert not stream.has("/high"), "nothing old is shown"
            console.send(rtp(0, IDR))
            await until(lambda: stream.has("/high"))

            # The camera falls silent.
            await until(lambda: not stream.has("/high"), 2)
            await until(lambda: len(console.writers) == 3, 5)
            assert "The camera sent no video" in caplog.text
            assert stream.last_error is None

            # Another stream is wanted, then none.
            source[0] = "/medium"
            await until(lambda: "/medium" in console.asked[-1] and len(console.writers) == 4, 5)
            console.send(rtp(0, IDR))
            await until(lambda: stream.has("/medium"))
            await asyncio.sleep(0.25)
            assert any(line.startswith("OPTIONS") for line in console.asked), "keeps it alive"
            source[0] = None
            await until(lambda: stream._url is None, 2)
            await asyncio.sleep(0.3)
            assert len(console.writers) == 4
            source[0] = "/high"
            await until(lambda: len(console.writers) == 5, 5)
        assert not stream._clients

    run(main, 30)


def test_a_stream_that_is_watched_stays_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(warm_module, "CHECK", 0.1)

    async def main() -> None:
        source: list[str | None] = ["/high"]
        async with warm(source) as (console, stream):
            await until(lambda: console.writers)
            console.send(rtp(0, IDR))
            await until(lambda: stream.has("/high"))
            ffmpeg = Ffmpeg()
            await ffmpeg.join(stream)
            assert await ffmpeg.packet() == (VIDEO, rtp(0, IDR))
            for number, wanted in enumerate((None, "/medium"), 1):
                source[0] = wanted
                await asyncio.sleep(0.4)
                console.send(rtp(number, FRAME))
                assert await ffmpeg.packet() == (VIDEO, rtp(number, FRAME))
            assert len(console.writers) == 1
            # Once nobody watches, the other one takes its place.
            ffmpeg.writer.close()
            await until(lambda: len(console.writers) == 2, 5)
            assert "/medium" in console.asked[-1]

    run(main, 20)


def test_a_stream_is_opened_at_once_when_the_camera_is_back() -> None:
    async def main() -> None:
        attempts: list[float] = []

        class Gone:
            async def connect(self, url: str) -> None:
                attempts.append(asyncio.get_running_loop().time())
                raise OSError("Nobody there")

        stream = WarmStream(lambda: "Yard", lambda: "/high")
        stream.start(cast(RtspRelay, Gone()))
        await until(lambda: len(attempts) == 3, 5)  # after 0, 1 and 3 s; the next at 7 s
        stream.wake()
        await until(lambda: len(attempts) == 4, 1)
        await until(lambda: len(attempts) == 5, 2)  # and quickly from there
        await stream.close()

    run(main, 20)


def test_too_much_without_a_keyframe_is_not_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(warm_module, "MAX_HELD", 100)

    async def main() -> None:
        async with warm(["/high"]) as (console, stream):
            await until(lambda: console.writers)
            console.send(rtp(0, IDR), *(rtp(n, FRAME) for n in range(1, 20)))
            await asyncio.sleep(0.3)
            assert not stream.has("/high")
            console.send(rtp(99, IDR))
            await until(lambda: stream.has("/high"))

    run(main, 10)


@pytest.mark.parametrize("answer", [b"RTSP/1.0 404 Not Found\r\n\r\n", b"x" * 70000, b""])
def test_a_console_that_makes_no_sense_is_asked_again(
    answer: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def main() -> None:
        async with warm(["/high"]) as (_, stream):

            async def nonsense(
                self: Console, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
            ) -> None:
                writer.write(answer)
                await writer.drain()
                writer.close()

            await stream.close()
            monkeypatch.setattr(Console, "serve", nonsense)
        async with warm(["/high"]) as (_, stream):
            await until(lambda: stream.last_error)
            assert not str(stream.last_error).startswith("Unexpected")
            assert stream._task is not None
            assert not stream._task.done()

    run(main, 10)
