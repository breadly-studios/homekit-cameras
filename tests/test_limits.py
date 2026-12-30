"""Limits for what comes from the network, the console and other programs."""

from __future__ import annotations

# isort: off
from controller import STREAMING, Controller, pair

# isort: on

import asyncio
import contextlib
import errno
import importlib
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from conftest import free_port, make_config, run, running, until
from fake_protect import FakeProtect
from pyhap import tlv
from test_end_to_end import pair_and_connect, streams_known
from test_video import make_video
from zeroconf import ServiceStateChange, Zeroconf

from homekit_cameras import app as app_module
from homekit_cameras import ffmpeg, homekit, protect, statefile, status
from homekit_cameras import whereabouts as whereabouts_module
from homekit_cameras.protect import ProtectClient, ProtectError
from homekit_cameras.relay import RtspRelay
from homekit_cameras.tls import Trust
from homekit_cameras.whereabouts import AIRPLAY, Whereabouts, network_of

APP = "127.0.0.1"
OPERATING_MODE, CAMERA_ACTIVE = "21A", "21B"


@pytest.mark.parametrize(
    ("address", "own", "fine"),
    [
        ("192.0.2.7", "192.0.2.1", True),
        ("198.51.100.7", "192.0.2.1", True),
        ("2001:db8::7", "2001:db8::1", True),
        ("127.0.0.1", "127.0.0.1", True),
        ("127.0.0.1", "192.0.2.1", False),
        ("::1", "2001:db8::1", False),
        ("::ffff:127.0.0.1", "2001:db8::1", False),
        ("224.0.0.1", "192.0.2.1", False),
        ("ff02::1", "2001:db8::1", False),
        ("0.0.0.0", "192.0.2.1", False),
        ("::", "2001:db8::1", False),
    ],
)
def test_where_a_phone_can_be(address: str, own: str, fine: bool) -> None:
    with contextlib.nullcontext() if fine else pytest.raises(ValueError, match="phone"):
        homekit.check_target(address, own)


def test_numbers_that_json_does_not_have() -> None:
    orjson = importlib.import_module("orjson")
    for text in (b"NaN", b"[-Infinity]", b'{"value":1e999}', b"-1e999"):
        with pytest.raises(orjson.JSONDecodeError):
            orjson.loads(text)
    assert orjson.loads(b"[1.5,1e3]") == [1.5, 1000.0]
    value = {"a": float("nan"), "b": [float("inf"), 1.5], "c": (1, "NaN")}
    assert orjson.dumps(value) == b'{"a":null,"b":[null,1.5],"c":[1,"NaN"]}'


def test_no_free_socket_does_not_end_the_app(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object) -> None:
        raise OSError(errno.EMFILE, "Too many open files")

    assert app_module.is_local(APP)
    assert not app_module.is_local("192.0.2.1")
    monkeypatch.setattr(socket, "socket", fail)
    assert app_module.is_local(APP)


def test_who_goes_first_when_there_are_too_many(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(homekit, "MAX_STRANGERS", 4)
    connections = homekit.Connections()

    class Connection:
        hap_crypto = None

        def __init__(self, host: str, *, silent: bool = False, knows: bool = False) -> None:
            self.peername = (host, len(connections))
            self.is_silent, self.knows_code = silent, knows
            connections[host] = self

        def cut(self) -> None:
            del connections[self.peername[0]]

    Connection("pairing", knows=True)
    Connection("asked")
    Connection("silent", silent=True)
    Connection("new")
    Connection("other")
    assert list(connections) == ["pairing", "asked", "new", "other"]
    Connection("quiet", silent=True)
    assert list(connections) == ["pairing", "new", "other", "quiet"], "the newest stays"
    Connection("another")
    assert list(connections) == ["pairing", "new", "other", "another"]


def test_a_phone_that_is_pairing_stays(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(homekit, "MAX_STRANGERS", 3)

    async def main() -> None:
        config = make_config(FakeProtect(tmp_path), tmp_path)
        bridge = homekit.HomeKit(config, tmp_path / "homekit.state")
        await bridge.start()
        connections = bridge._driver.http_server.connections
        port = config.homekit_port
        writers: list[asyncio.StreamWriter] = []

        async def crowd() -> None:
            for number in range(5):
                source = (f"127.0.1.{len(writers) + number}", 0)
                writers.append((await asyncio.open_connection(APP, port, local_addr=source))[1])
            await asyncio.sleep(0.2)

        # A pairing gets through at each of its steps while others come in.
        verify = homekit.Connection._note_progress
        steps: list[bool] = []

        def noted(self: homekit.Connection, response: Any) -> None:
            verify(self, response)
            steps.append(self.knows_code)
            assert not self.is_silent

        monkeypatch.setattr(homekit.Connection, "_note_progress", noted)
        await crowd()
        reader, writer = await asyncio.open_connection(APP, port)
        body = tlv.encode(b"\x06", b"\x01", b"\x00", b"\x00")
        head = f"POST /pair-setup HTTP/1.1\r\nHost: x\r\nContent-Length: {len(body)}\r\n\r\n"
        writer.write(head.encode() + body)
        assert b" 200 " in await asyncio.wait_for(reader.readline(), 5)
        await crowd()
        await crowd()
        assert len(connections) == 3
        assert any(not c.is_silent for c in connections.values()), "it is still there"
        writer.close()
        assert steps == [False]
        identity = await pair(APP, port, bridge.pin)
        assert steps == [False, False, True, True]
        phone = Controller(identity)
        await phone.connect(APP, port)
        await crowd()
        assert await phone.accessories()
        await phone.close()
        for each in writers:
            each.close()
        await bridge.stop()

    run(main, 40)


def test_the_pairing_is_stored_at_the_last_moment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(homekit, "LAST_TRIES", (0.0, 0.0, 0.0))
    write = statefile.write
    broken = 0

    def sometimes(path: Path, text: str) -> None:
        nonlocal broken
        if broken:
            broken -= 1
            raise OSError(28, "No space left on device")
        write(path, text)

    monkeypatch.setattr(statefile, "write", sometimes)

    async def main() -> None:
        nonlocal broken
        config = make_config(FakeProtect(tmp_path), tmp_path)
        for failures, lost in ((3, False), (9, True)):
            bridge = homekit.HomeKit(config, tmp_path / "homekit.state")
            await bridge.start()
            await asyncio.sleep(0.2)
            assert not bridge.unsaved
            broken = failures
            bridge._driver.persist()
            assert bridge.unsaved
            await bridge.stop()
            assert bridge.unsaved is lost
            assert ("is lost" in caplog.text) is lost
            broken = 0

    run(main, 20)
    page = status.Status(None, True, None, "x", True, pairing_unsaved=True)
    assert "could not be stored" in status.render(page)


def test_devices_that_do_not_say_what_they_are(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(whereabouts_module, "MAX_DEVICES", 3)
    monkeypatch.setattr(whereabouts_module, "MAX_WAITING", 2)
    monkeypatch.setattr(whereabouts_module, "LOOKUP_RETRY", 0.01)
    monkeypatch.setattr(whereabouts_module, "LATE_RETRY", 0.05)
    answers: set[str] = set()

    class Info:
        def __init__(self, kind: str, name: str) -> None:
            self.name = name
            self.properties = {b"model": b"AppleTV\n" + b"x" * 500}

        async def async_request(self, zeroconf: Zeroconf, timeout: float) -> bool:
            return self.name in answers

        def parsed_addresses(self, version: object) -> list[str]:
            return ["192.0.2.50"]

    monkeypatch.setattr(whereabouts_module, "AsyncServiceInfo", Info)
    added, removed = ServiceStateChange.Added, ServiceStateChange.Removed

    async def main() -> None:
        home = Whereabouts(["192.0.2.9"], [network_of("192.0.2.5")])

        def change(name: str, kind: ServiceStateChange) -> None:
            home._service_changed(cast(Zeroconf, None), AIRPLAY, name, kind)

        def careful() -> str:
            return home.not_at_home("192.0.2.30")

        change("a", added)
        assert "may be" in careful()
        await until(lambda: careful() == "", 5)
        # One that answers late is still found.
        answers.add("a")
        await until(lambda: "192.0.2.50" in home.hubs, 5)
        change("a", removed)
        assert "192.0.2.50" in home.hubs, "it may still be there"

        for name in "bcde":
            change(name, added)
        assert len(home._lookups) == 2
        assert "too many" in careful()
        change("b", removed)
        change("c", removed)
        await until(lambda: careful() == "", 5)
        for name in "fghi":
            change(name, added)
        assert home._incomplete
        monkeypatch.setattr(whereabouts_module, "HUB_MEMORY", -1.0)
        assert home.hubs == {"192.0.2.9"}
        await home.close()

    run(main, 20)


def test_the_status_page_keeps_who_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(status, "MAX_CONNECTIONS", 4)

    async def main() -> None:
        server = status.StatusServer(lambda: pytest.fail("not asked for"), lambda: True)
        port = await server.start(APP, 0)
        busy = [await asyncio.open_connection(APP, port) for _ in range(3)]
        await until(lambda: len(server._open) == 3)
        # As if their answers were still on the way.
        server._asked.update(server._open)
        kept = set(server._open)
        others = [
            await asyncio.open_connection(APP, port, local_addr=(f"127.0.1.{n}", 0))
            for n in range(1, 9)
        ]
        await asyncio.sleep(0.2)
        assert kept < set(server._open)
        assert len(server._open) == 4
        for _, writer in [*busy, *others]:
            writer.close()
        await server.close()

    run(main, 20)


def test_phones_share_the_work_for_pictures(monkeypatch: pytest.MonkeyPatch) -> None:
    now = most = started = 0

    async def scale(image: bytes, width: int, height: int) -> bytes:
        nonlocal now, most, started
        now, started = now + 1, started + 1
        most = max(most, now)
        await asyncio.sleep(0.1)
        now -= 1
        return b"%d" % width

    monkeypatch.setattr(ffmpeg, "resize_jpeg", scale)

    async def main() -> None:
        video = make_video()

        async def picture(camera_id: str, *, high_quality: bool) -> bytes:
            return b"large"

        monkeypatch.setattr(video._hub, "snapshot", picture, raising=False)
        assert await asyncio.gather(*(video.snapshot(640, 360) for _ in range(9))) == [b"640"] * 9
        assert started == 1
        await asyncio.gather(*(video.snapshot(width, 360) for width in range(100, 110)))
        assert most == 4
        assert not video._scaled
        # Whoever would wait too long gets the picture as it is.
        monkeypatch.setattr(ffmpeg, "RESIZE_TIMEOUT", 0.15)
        many = await asyncio.gather(*(video.snapshot(width, 360) for width in range(100, 112)))
        assert many.count(b"large") == 8
        await video.close()

    run(main, 20)


def test_answers_of_the_console_have_an_end(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(protect, "MAX_ANSWER", 1000)
    monkeypatch.setattr(protect, "TOTAL_TIMEOUT", 0.3)

    class Slow(httpx.AsyncByteStream):
        def __init__(self, size: int, pause: float) -> None:
            self._size, self._pause = size, pause

        async def __aiter__(self) -> Any:
            while True:
                yield b"\xff\xd8" + bytes(self._size)
                await asyncio.sleep(self._pause)

    async def main() -> None:
        client = ProtectClient("192.0.2.1", 443, "key", cast(Trust, None))
        for stream, message in ((Slow(400, 0), "too long"), (Slow(1, 0.05), "took too long")):
            transport = httpx.MockTransport(lambda _, s=stream: httpx.Response(200, stream=s))
            client._http = httpx.AsyncClient(transport=transport, base_url="https://192.0.2.1")
            with pytest.raises(ProtectError, match=message):
                await client.snapshot("a", high_quality=False)
            await client._http.aclose()

    run(main, 10)


def test_a_description_has_an_end() -> None:
    async def main() -> None:
        size = 0

        async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await reader.readuntil(b"\r\n\r\n")
            body = b"m=video 0 RTP/AVP 96\r\n".ljust(size)
            writer.write(b"RTSP/1.0 200 OK\r\nContent-Length: %d\r\n\r\n" % size + body)
            writer.close()

        async def context() -> None:
            return None

        server = await asyncio.start_server(serve, APP, 0)
        port = server.sockets[0].getsockname()[1]
        trust = SimpleNamespace(host=APP, port=port, context=context)
        relay = RtspRelay(cast(Trust, trust))
        size = 500
        assert await relay.describe("rtsps://x/y") == "m=video 0 RTP/AVP 96"
        size = 70000
        assert await relay.describe("rtsps://x/y") is None
        server.close()

    run(main, 10)


@pytest.mark.integration
def test_a_camera_that_is_turned_off_shows_nothing(media_folder: Path, tmp_path: Path) -> None:
    async def main() -> None:
        fake = FakeProtect(media_folder)
        await fake.start()
        async with running(fake, make_config(fake, tmp_path, recording=True)) as app:
            await until(lambda: streams_known(app), 40)
            phone = await pair_and_connect(app)
            cameras = await phone.accessories()
            yard, door = cameras["Test Yard"], cameras["Test Door"]
            videos = {v.name: v for v in app.app._videos.values()}

            async def look() -> None:
                ports = free_port(socket.SOCK_DGRAM), free_port(socket.SOCK_DGRAM)
                await phone.start_live(yard, address=APP, video_port=ports[0], audio_port=ports[1])

            await look()
            await until(lambda: videos["Test Yard"].live_views == 1)
            await phone.write(yard, OPERATING_MODE, CAMERA_ACTIVE, 0)
            await until(lambda: videos["Test Yard"].live_views == 0)
            assert (await phone.snapshot(yard, 640, 360))[0] == 500
            with pytest.raises(AssertionError, match="refused the endpoints"):
                await look()
            assert (await phone.snapshot(door, 640, 360))[0] == 200, "the others go on"

            await phone.write(yard, OPERATING_MODE, CAMERA_ACTIVE, 1)
            assert (await phone.snapshot(yard, 640, 360))[0] == 200
            await look()
            await until(lambda: videos["Test Yard"].live_views == 1)
            await phone.close()
        await fake.stop()

    assert STREAMING
    run(main, 90)
