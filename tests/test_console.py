"""The client side of the console: TLS, WebSocket, API and hub."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest
from conftest import make_config, run, until
from fake_protect import API_KEY, FakeProtect

from homekit_cameras import hub as hub_module
from homekit_cameras import relay as relay_module
from homekit_cameras import websocket
from homekit_cameras.hub import Hub, Listener
from homekit_cameras.protect import (
    Camera,
    ProtectAuthError,
    ProtectClient,
    ProtectError,
    _has_id,
)
from homekit_cameras.relay import RtspRelay
from homekit_cameras.tls import CertificateError, Trust, normalize_fingerprint
from homekit_cameras.websocket import Opcode, encode_frame, read_frame


@contextlib.asynccontextmanager
async def console(folder: Path) -> AsyncIterator[FakeProtect]:
    fake = FakeProtect(folder)
    await fake.start()
    try:
        yield fake
    finally:
        await fake.stop()


def client(fake: FakeProtect, key: str = API_KEY, fingerprint: str | None = "") -> ProtectClient:
    pin = fake.fingerprint if fingerprint == "" else fingerprint
    trust = Trust(fake.host, fake.port, pin, "UNVR_CERT_FINGERPRINT")
    return ProtectClient(fake.host, fake.port, key, trust)


@pytest.mark.parametrize("prefix", ["", "SHA256 Fingerprint=", "sha-256: "])
def test_fingerprint_formats(prefix: str) -> None:
    assert normalize_fingerprint(prefix + ":".join(["AB"] * 32)) == "ab" * 32


def test_api(tmp_path: Path) -> None:
    async def main() -> None:
        async with console(tmp_path) as fake, client(fake) as api:
            assert await api.version() == "7.4.119"
            yard, _, door = await api.cameras()
            assert yard.connected
            assert not yard.looks_like_doorbell
            assert door.looks_like_doorbell
            assert await api.streams(yard.id) == {}
            assert (await api.create_streams(yard.id, ["low"])).keys() == {"low"}
            assert (await api.streams(yard.id)).keys() == {"low"}
            assert (await api.snapshot(yard.id, high_quality=False)).startswith(b"\xff\xd8")
            fake.cameras[yard.id].state = "DISCONNECTED"
            with pytest.raises(ProtectError, match="503"):
                await api.snapshot(yard.id, high_quality=False)
            async with client(fake, key="wrong") as other:
                with pytest.raises(ProtectAuthError):
                    await other.cameras()
                with pytest.raises(ProtectAuthError):
                    async with other.subscribe("events"):
                        pass

    run(main, 20)


@pytest.mark.parametrize("fingerprint", [None, "ab" * 32])
def test_nothing_is_sent_to_an_unknown_certificate(tmp_path: Path, fingerprint: str | None) -> None:
    async def main() -> None:
        async with console(tmp_path) as fake:
            with pytest.raises(CertificateError, match="UNVR_CERT_FINGERPRINT") as caught:
                async with client(fake, fingerprint=fingerprint) as api:
                    await api.cameras()
            # The message has the fingerprint to compare and copy.
            assert normalize_fingerprint(str(caught.value)[-95:]) == fake.fingerprint
            assert fake.requests == []

    run(main, 20)


def test_a_replaced_certificate_is_refused(tmp_path: Path) -> None:
    """The check happens on every connection, not only on the first."""

    async def main() -> None:
        async with console(tmp_path) as fake:
            trust = Trust(fake.host, fake.port, fake.fingerprint, "UNVR_CERT_FINGERPRINT")
            await trust.context()
            await fake.stop()
            (tmp_path / "other").mkdir()
            impostor = FakeProtect(tmp_path / "other")
            impostor.port = fake.port
            await impostor.start()
            # A failure makes `trust` look again, so each check gets its own.
            second = Trust(fake.host, fake.port, fake.fingerprint, "UNVR_CERT_FINGERPRINT")
            second._context = await trust.context()
            async with ProtectClient(fake.host, fake.port, API_KEY, trust) as api:
                with pytest.raises(CertificateError):
                    await api.cameras()
            async with ProtectClient(fake.host, fake.port, API_KEY, second) as api:
                with pytest.raises(CertificateError):
                    async with api.subscribe("events"):
                        pass
            assert impostor.requests == []
            await impostor.stop()

    run(main, 20)


@pytest.mark.parametrize("size", [0, 125, 126, 65535, 65536])
@pytest.mark.parametrize("masked", [True, False])
def test_frames(size: int, masked: bool) -> None:
    async def main() -> tuple[bool, Opcode, bytes]:
        reader = asyncio.StreamReader()
        reader.feed_data(encode_frame(Opcode.TEXT, b"x" * size, masked=masked))
        return await read_frame(reader)

    assert run(main) == (True, Opcode.TEXT, b"x" * size)


def test_messages_in_pieces_and_a_silent_server(tmp_path: Path) -> None:
    async def main() -> None:
        async with console(tmp_path) as fake:
            trust = Trust(fake.host, fake.port, fake.fingerprint, "X")
            socket = await websocket.WebSocket.connect(
                fake.host,
                fake.port,
                "/proxy/protect/integration/v1/subscribe/events",
                context=await trust.context(),
                headers={"X-API-KEY": API_KEY},
                idle=0.2,
            )
            async with socket:
                await until(lambda: fake._sockets["events"])
                (writer,) = fake._sockets["events"]
                writer.write(encode_frame(Opcode.TEXT, b'{"a"', masked=False, final=False))
                writer.write(encode_frame(Opcode.PING, b"hi", masked=False))
                writer.write(encode_frame(Opcode.CONTINUATION, b":1}", masked=False))
                assert json.loads(await socket.receive()) == {"a": 1}
                # The fake answers pings, so silence alone is no problem.
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(1):
                        await socket.receive()

    run(main, 20)


def test_hub_follows_cameras(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(hub_module, "REFRESH_INTERVAL", 0.2)
    monkeypatch.setattr(hub_module, "FORGET_AFTER", 1.0)
    caplog.set_level(logging.DEBUG)
    removed: list[str] = []

    async def main() -> None:
        async with console(tmp_path) as fake:
            hidden, drive, door = fake.cameras.values()
            config = replace(
                make_config(fake, tmp_path),
                exclude_cameras=frozenset({hidden.name.casefold()}),
                qualities=("medium",),
            )
            hub = Hub(config, Listener(camera_removed=removed.append), ["long-gone"])
            task = asyncio.create_task(hub.run())
            await until(lambda: hub.connected)
            assert hub.states.keys() == {drive.id, door.id}
            assert not hidden.enabled
            assert drive.enabled == {"medium"}

            fake.set_state(drive.id, "DISCONNECTED")
            await until(lambda: hub.states[drive.id].error is not None)
            with pytest.raises(ProtectError):
                await hub.snapshot(drive.id, high_quality=False)
            fake.set_state(drive.id, "CONNECTED")
            await until(lambda: hub.states[drive.id].error is None)
            # A bulk update names several cameras at once.
            both = [drive.id, door.id]
            item = {"id": both, "modelKey": "camera", "state": "CONNECTING"}
            fake.push("devices", "update", item)
            await until(lambda: all(not s.camera.connected for s in hub.states.values()))

            # Two overlapping events are one motion.
            fake.event(door.id, "motion", "1")
            fake.event(door.id, "smartDetectZone", "2")
            await until(lambda: len(hub.states[door.id].events) == 2)
            fake.event(door.id, "motion", "1", "update", end=True)
            await until(lambda: len(hub.states[door.id].events) == 1)
            assert hub.states[door.id].motion
            fake.event(door.id, "smartDetectZone", "2", "update", end=True)
            await until(lambda: not hub.states[door.id].motion)

            # A camera from an earlier run that never came back is forgotten.
            await until(lambda: removed == ["long-gone"])
            removed.clear()
            # An empty list is a console problem, not a reason to forget.
            kept, fake.cameras = fake.cameras, {}
            await asyncio.sleep(1.5)
            assert removed == []
            fake.cameras = {k: v for k, v in kept.items() if k != drive.id}
            await asyncio.sleep(0.5)
            assert removed == []
            await until(lambda: removed == [drive.id])
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    run(main, 40)
    assert API_KEY not in caplog.text


def test_a_failed_list_does_not_lose_a_ring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(hub_module, "REFRESH_INTERVAL", 0.3)
    monkeypatch.setattr(hub_module, "MAX_RETRY_DELAY", 0.5)
    rings: list[str] = []
    motion: list[bool] = []

    async def main() -> None:
        async with console(tmp_path) as fake:
            config = make_config(fake, tmp_path)
            listener = Listener(rang=rings.append, motion_changed=lambda _, on: motion.append(on))
            hub = Hub(config, listener)
            task = asyncio.create_task(hub.run())
            await until(lambda: hub.connected)
            yard, _, door = fake.cameras
            sockets = {topic: set(found) for topic, found in fake._sockets.items()}
            fake.event(yard, "motion", "m1")
            await until(lambda: motion == [True])

            def lists() -> int:
                return sum(target.endswith("/cameras") for _, target in fake.requests)

            # One list fails, and someone rings right after it.
            before = lists()
            fake.list_status = 503
            await until(lambda: lists() > before)
            fake.list_status = 200
            await asyncio.sleep(0.05)
            fake.event(door, "ring", "r1")
            await until(lambda: rings == [door], 5)
            await until(lambda: lists() > before + 1)
            assert hub.connected
            assert motion == [True]
            assert fake._sockets == sockets, "both subscriptions stay open"
            assert "Cannot list the cameras" in caplog.text

            # One that keeps failing means that the connection is no good.
            fake.list_status = 503
            await until(lambda: not hub.connected, 5)
            assert motion == [True, False]
            fake.list_status = 200
            await until(lambda: hub.connected, 5)
            # A refused key does not get another chance.
            before = lists()
            fake.list_status = 401
            await until(lambda: not hub.connected, 5)
            assert lists() == before + 1
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    run(main, 30)


def test_working_streams_survive_a_refused_one(tmp_path: Path) -> None:
    async def main() -> None:
        async with console(tmp_path) as fake:
            yard, drive, _ = fake.cameras.values()
            yard.enabled = {"high"}
            fake.refuse_streams = True
            hub = Hub(make_config(fake, tmp_path), Listener())
            task = asyncio.create_task(hub.run())
            await until(lambda: hub.connected)
            assert hub.states[yard.id].streams.keys() == {"high"}
            assert hub.states[yard.id].error is None
            assert "400" in (hub.states[drive.id].error or "")
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    run(main, 20)


def test_odd_data_does_not_stop_the_hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    odd = {"id": "ok", "name": 5, "featureFlags": [], "state": "CONNECTED"}
    camera = Camera.from_api(odd)
    assert (camera.name, camera.has_mic) == ("5", False)
    items = [odd, {"id": "a/../b"}, {"id": "a\n"}, {}, "x"]
    assert [_has_id(item) for item in items] == [True, False, False, False, False]

    async def broken(self: ProtectClient) -> str:
        raise AttributeError("surprise")

    async def main() -> None:
        async with console(tmp_path) as fake:
            hub = Hub(make_config(fake, tmp_path), Listener())
            with monkeypatch.context() as patch:
                patch.setattr(ProtectClient, "version", broken)
                task = asyncio.create_task(hub.run())
                await until(lambda: hub.last_error == "Unexpected: AttributeError")
            await until(lambda: hub.connected)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    run(main, 20)


def test_streams_can_be_left_alone(tmp_path: Path) -> None:
    async def main() -> None:
        async with console(tmp_path) as fake:
            hub = Hub(replace(make_config(fake, tmp_path), create_streams=False), Listener())
            task = asyncio.create_task(hub.run())
            await until(lambda: hub.connected)
            assert all("RTSPS is turned off" in (s.error or "") for s in hub.states.values())
            assert {method for method, _ in fake.requests} == {"GET"}
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    run(main, 20)


def test_only_a_known_address_reaches_the_console(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(relay_module, "FIRST_REQUEST", 0.5)
    monkeypatch.setattr(relay_module, "IDLE", 0.3)
    reached: list[bytes] = []

    class NoTrust:
        host, port = "127.0.0.1", 0

        async def context(self) -> None:
            return None

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(asyncio.IncompleteReadError):
            while True:
                reached.append(await reader.readuntil(b"\r\n\r\n"))
                writer.write(b"RTSP/1.0 200 OK\r\n\r\n")
        writer.close()

    async def main() -> None:
        console = await asyncio.start_server(serve, "127.0.0.1", 0)
        trust = NoTrust()
        trust.port = console.sockets[0].getsockname()[1]
        relay = RtspRelay(cast(Trust, trust))
        await relay.start()
        url = "rtsps://192.0.2.1:7441/secret?enableSrtp"

        async def ask(*requests: str) -> int:
            """Send these and return how many answers come before the end."""
            reader, writer = await asyncio.open_connection("127.0.0.1", relay._port)
            for request in requests:
                writer.write(request.encode())
                await asyncio.sleep(0.05)
            received = b""
            with contextlib.suppress(ConnectionError):
                while part := await asyncio.wait_for(reader.read(65536), 5):
                    received += part
            writer.close()
            return received.count(b"200 OK")

        def options(address: str, more: str = "") -> str:
            return f"OPTIONS {address} RTSP/1.0\r\nCSeq: 1\r\n{more}\r\n"

        address = relay.local_url(url)
        assert await ask(options(address), options(f"{address}/track1")) == 2, "it ends when idle"
        origin = f"rtsps://127.0.0.1:{trust.port}/secret"
        assert [line.split()[1].decode() for line in reached] == [origin, f"{origin}/track1"]
        reached.clear()
        for bad in (options(address), options(address[:-4] + "0000"), "nonsense\r\n\r\n", ""):
            assert await ask(bad) == 0
        assert await ask(options(relay.local_url(url), "Content-Length: 70000\r\n")) == 0
        assert not reached
        # Many that come in the same moment all get in, also while others are silent.
        silent = [await asyncio.open_connection("127.0.0.1", relay._port) for _ in range(40)]
        urls = [relay.local_url(url) for _ in range(40)]
        burst = [await asyncio.open_connection("127.0.0.1", relay._port) for _ in urls]
        for one, (_, writer) in zip(urls, burst, strict=True):
            writer.write(options(one).encode())
        answers = await asyncio.gather(*(r.read(15) for r, _ in burst), return_exceptions=True)
        assert answers == [b"RTSP/1.0 200 OK"] * 40
        silent += burst
        # Those that stay silent are few, and cannot keep an ffmpeg out.
        monkeypatch.setattr(relay_module, "FIRST_REQUEST", 60.0)
        monkeypatch.setattr(relay_module, "PROMPT", 0.2)
        silent += [await asyncio.open_connection("127.0.0.1", relay._port) for _ in range(40)]
        await until(lambda: len(relay._door._waiting) == 16 and not relay._door._arriving)
        assert await ask(options(relay.local_url(url))) == 1
        monkeypatch.setattr(relay_module, "PROMPT", 60.0)
        monkeypatch.setattr(relay_module, "MAX_ARRIVING", 20)
        silent += [await asyncio.open_connection("127.0.0.1", relay._port) for _ in range(40)]
        await until(lambda: len(relay._door._arriving) == 20)
        assert await ask(options(relay.local_url(url))) == 1
        for _, writer in silent:
            writer.close()
        with monkeypatch.context() as patch:
            patch.setattr(relay_module, "UNUSED", 0.0)
            assert await ask(options(relay.local_url(url))) == 0
        await relay.close()
        console.close()

    run(main, 30)


@pytest.mark.integration
def test_relay_looks_like_a_normal_client(media_folder: Path) -> None:
    from homekit_cameras import ffmpeg

    async def main() -> None:
        async with console(media_folder) as fake:
            camera = next(iter(fake.cameras.values()))
            camera.enabled = {"low"}
            seen: list[str] = []
            find = fake.rtsp._find_clip
            fake.rtsp._find_clip = lambda url: seen.append(url) or find(url)  # type: ignore[func-returns-value]
            relay = RtspRelay(Trust(fake.host, fake.stream_port, fake.fingerprint, "X"))
            await relay.start()
            local = relay.local_url(fake._url(camera, "low"))
            # Others can see the command line of ffmpeg, so the token stays out.
            assert camera.token("low") not in local
            info = await ffmpeg.probe(local)
            assert (info.codec, info.width) == ("h264", 640)
            assert seen == [f"rtsps://{fake.host}:{fake.stream_port}/{camera.token('low')}"]
            # One address is good for one connection.
            with pytest.raises(ffmpeg.FfmpegError):
                await ffmpeg.probe(local)
            assert len(seen) == 1
            assert relay.last_error is None
            await relay.close()

            relay = RtspRelay(Trust(fake.host, fake.stream_port, "ab" * 32, "THE_SETTING"))
            await relay.start()
            with pytest.raises(ffmpeg.FfmpegError):
                await ffmpeg.probe(relay.local_url(fake._url(camera, "low")))
            assert "THE_SETTING" in (relay.last_error or "")
            await relay.close()

    run(main, 40)
