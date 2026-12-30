"""What the app does when the console, a camera or a phone misbehaves."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import struct
import time
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from bad_link import APP, PHONE, BadLink, Link
from conftest import Running, free_port, make_config, run, running, until
from controller import Controller
from fake_protect import FakeProtect
from fake_protect import server as fake_server
from pyhap import tlv
from test_end_to_end import idle, pair_and_connect

from homekit_cameras import homekit, protect, statefile, websocket
from homekit_cameras import hub as hub_module
from homekit_cameras.config import Config
from homekit_cameras.registry import Known


def all_known(app: Running) -> bool:
    videos = app.app._videos.values()
    return len(videos) == 3 and all(len(v.streams) == 3 for v in videos)


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hub_module, "MAX_RETRY_DELAY", 0.5)
    monkeypatch.setattr(hub_module, "REFRESH_INTERVAL", 0.5)


@pytest.mark.integration
def test_a_view_survives_a_camera_that_drops_out(media_folder: Path, tmp_path: Path) -> None:
    """First the stream stalls on an open connection, then it breaks."""

    async def main() -> None:
        fake = FakeProtect(media_folder)
        await fake.start()
        async with running(fake, make_config(fake, tmp_path)) as app:
            await until(lambda: all_known(app), 40)
            phone = await pair_and_connect(app)
            yard = (await phone.accessories())["Test Yard"]
            link = BadLink(Link())
            await link.open()
            live = await phone.start_live(
                yard,
                address=PHONE,
                video_port=link.port,
                audio_port=free_port(),
                keys=(link.key, bytes(30)),
                size=(640, 360, 30),
                audio_ms=60,
                max_kbps=299,
            )
            for trouble in ("stall", "break"):
                await until(lambda: link.pictures() and link.pictures()[-1].complete)
                await asyncio.sleep(1)
                for session in list(fake.rtsp.sessions):
                    if trouble == "stall":
                        session.frozen = True
                    else:
                        await session.close()
                began = time.monotonic()
                await asyncio.sleep(1)
                seen = len(link.packets)
                await until(lambda seen=seen: len(link.packets) > seen + 50, 20)  # type: ignore[misc]
                print(f"{trouble}: picture back after {time.monotonic() - began:.1f} s")
            numbers = [p[0] for p in link.packets]
            assert numbers == list(range(numbers[0], numbers[0] + len(numbers)))
            assert app.app._videos[next(iter(fake.cameras))].live_views == 1
            await live.stop()
            await until(lambda: idle(fake), 10)
            link.close()
            await phone.close()
        await fake.stop()

    run(main, 100)


@pytest.mark.usefixtures("quick")
def test_the_hub_comes_back_from_everything(
    media_folder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect = websocket.WebSocket.connect.__func__  # type: ignore[attr-defined]

    async def impatient(cls: Any, *args: Any, **options: Any) -> Any:
        return await connect(cls, *args, **options, idle=0.3)

    monkeypatch.setattr(websocket.WebSocket, "connect", classmethod(impatient))
    # It takes several lists without an answer until the hub connects again.
    monkeypatch.setattr(protect, "TIMEOUT", httpx.Timeout(2.0))
    key = fake_server.API_KEY

    async def main() -> None:
        fake = FakeProtect(media_folder)
        await fake.start()
        async with running(fake, make_config(fake, tmp_path)) as app:
            hub = app.app._hub
            await until(lambda: hub.connected)

            # The key is withdrawn while everything runs, and later valid again.
            monkeypatch.setattr(fake_server, "API_KEY", "another-key")
            await until(lambda: not hub.connected, 10)
            await until(lambda: "refused the API key" in (hub.last_error or ""), 10)
            monkeypatch.setattr(fake_server, "API_KEY", key)
            await until(lambda: hub.connected, 10)

            # The console stops answering but keeps the connections open.
            fake.hang()
            await until(lambda: not hub.connected, 40)
            fake._silent.clear()
            await until(lambda: hub.connected, 40)

            # It restarts, and one camera has another name.
            await fake.stop()
            await until(lambda: not hub.connected, 10)
            first = next(iter(fake.cameras.values()))
            first.name = "Garden"
            await fake.start()
            await until(lambda: hub.connected, 10)

            def stored() -> dict[str, Any]:
                cameras = json.loads((tmp_path / "cameras.json").read_text())["cameras"]
                return dict(cameras[first.id])

            # The disk is written beside everything else, so it may take a moment.
            await until(lambda: stored()["name"] == "Garden", 5)
            assert stored()["aid"] == 10
            assert len(app.app._homekit.accessories) == 3
        await fake.stop()

    run(main, 100)


class NoVideo:
    """Stands in for a camera, so that views cost nothing."""

    name = "Yard"
    live_views = 0
    last_error: str | None = None

    def __init__(self) -> None:
        self.opened = 0

    async def live(self, wish: Any, on_end: Any) -> Any:
        self.opened += 1

        class View:
            request = wish.request

            def report(self, loss: float) -> None: ...

            async def stop(self) -> None: ...

        return View()

    def view_ended(self) -> None:
        pass


def test_a_phone_cannot_open_endless_views(tmp_path: Path) -> None:
    async def main() -> None:
        fake = FakeProtect(tmp_path)
        config = replace(make_config(fake, tmp_path), cert_fingerprint=None)
        bridge = homekit.HomeKit(config, tmp_path / "homekit.state")
        video = NoVideo()
        known = Known(10, "Yard", "G5", "AA", False)
        await bridge.add("a", known, video)  # type: ignore[arg-type]
        camera = bridge.accessories["a"]
        settings = {
            **{"address": PHONE, "width": 1280, "height": 720, "fps": 30, "v_profile_id": b"\x01"},
            **{"v_level": b"\x02", "v_srtp_key": "A" * 40, "v_ssrc": 1, "v_payload_type": b"\x63"},
        }

        def session(number: int) -> dict[str, Any]:
            return {"id": UUID(int=number), "stream_idx": 0}

        async def start(number: int) -> bool:
            return await camera.start_stream(session(number), settings | {"v_port": free_port()})

        assert [await start(n) for n in range(6)] == [True] * 4 + [False] * 2
        assert await start(0), "asking twice is no error"
        assert video.opened == 4
        await camera.stop_stream(session(0))
        assert await start(9)
        assert video.live_views == 4

        # Views that are only prepared do not pile up, and running ones stay.
        camera.sessions = {UUID(int=9): session(9)}
        for _ in range(50):
            camera.set_endpoints(setup_request(uuid4()))
        assert len(camera.sessions) <= homekit.MAX_PREPARED + 1
        assert UUID(int=9) in camera.sessions
        await camera.stop()

    run(main, 20)


def setup_request(session: UUID) -> str:
    ports = tlv.encode(
        *(b"\x01", b"\x00", b"\x02", PHONE.encode()),
        *(b"\x03", struct.pack("<H", 5000), b"\x04", struct.pack("<H", 5002)),
    )
    srtp = tlv.encode(b"\x01", b"\x00", b"\x02", bytes(16), b"\x03", bytes(14))
    return str(
        tlv.encode(
            *(b"\x01", session.bytes, b"\x03", ports, b"\x04", srtp, b"\x05", srtp),
            to_base64=True,
        )
    )


def test_sizes_stay_within_what_the_camera_offers() -> None:
    config = {
        **{"address": PHONE, "width": 65535, "height": 0, "fps": 255, "v_port": 5000},
        **{"v_profile_id": b"\x01", "v_level": b"\x02", "v_srtp_key": "", "v_ssrc": 1},
        "v_payload_type": b"\x63",
    }
    request = homekit.live_request(config)
    assert (request.width, request.height, request.fps) == (1920, 16, 30)


def test_strangers_cannot_fill_the_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, media_folder: Path
) -> None:
    monkeypatch.setattr(homekit, "MAX_STRANGERS", 5)

    async def main() -> None:
        fake = FakeProtect(media_folder)
        await fake.start()
        async with running(fake, make_config(fake, tmp_path)) as app:
            await until(lambda: app.app._healthy())
            phone = await pair_and_connect(app)
            port = app.config.homekit_port
            strangers = [
                await asyncio.open_connection(APP, port, local_addr=(f"127.0.1.{n}", 0))
                for n in range(30)
            ]
            await asyncio.sleep(0.2)
            connections = app.app._homekit._driver.http_server.connections
            assert len(connections) == 5 + 1
            assert len(await phone.accessories()) >= 1, "the paired phone stays"
            # The ones that are left go when they say nothing.
            monkeypatch.setattr(homekit, "STRANGER_TIMEOUT", 0.0)
            app.app._homekit._driver.http_server.connections.close_silent()
            assert len(app.app._homekit._driver.http_server.connections) == 1
            for _, writer in strangers:
                writer.close()
            other = Controller(phone.client.identity)
            await other.connect(APP, port)
            await other.close()
            await phone.close()
        await fake.stop()

    run(main, 40)


def test_the_pairing_is_stored_with_a_copy(
    media_folder: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="homekit_cameras")

    async def main() -> None:
        fake = FakeProtect(media_folder)
        await fake.start()
        config = make_config(fake, tmp_path)
        state, copy = tmp_path / "homekit.state", tmp_path / "homekit.state.bak"
        async with running(fake, config) as app:
            await until(lambda: app.app._hub.connected)
            phone = await pair_and_connect(app)
            await until(lambda: json.loads(copy.read_text())["paired_clients"], 5)
            assert state.stat().st_mode & 0o777 == copy.stat().st_mode & 0o777 == 0o600
            assert not list(tmp_path.glob("tmp*"))
            before = (await phone.accessories()).keys()
            await phone.close()
        # Even without the file itself the bridge is the same.
        state.unlink()
        async with running(fake, config) as app:
            await until(lambda: app.app._healthy())
            phone.client = type(phone.client)(phone.client.identity)
            await phone.connect(APP, config.homekit_port)
            assert (await phone.accessories()).keys() == before
            await phone.close()
        assert "new bridge" not in caplog.text
        for file in (state, copy):
            os.unlink(file)
        async with running(fake, config) as app:
            await until(lambda: app.app._healthy())
        assert "this is a new bridge" in caplog.text
        await fake.stop()

    run(main, 60)


def test_one_device_cannot_push_out_a_phone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(homekit, "MAX_STRANGERS", 5)
    connections = homekit.Connections()

    class Connection:
        hap_crypto = None
        is_silent = knows_code = False

        def __init__(self, host: str, port: int) -> None:
            self.peername = (host, port)
            connections[self.peername] = self

        def cut(self) -> None:
            del connections[self.peername]

    Connection("192.0.2.1", 1)
    for port in range(50):
        Connection("192.0.2.66", port)
    Connection("192.0.2.2", 1)
    assert len(connections) == 5
    assert {host for host, _ in connections} == {"192.0.2.1", "192.0.2.2", "192.0.2.66"}


def test_a_pairing_that_was_not_stored_is_stored_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def full(path: Path, text: str) -> None:
        raise OSError(28, "No space left on device")

    async def main() -> None:
        config = Config.from_env(
            {
                "UNVR_HOST": "192.0.2.1",
                "UNVR_API_KEY": "key",
                "HOMEKIT_ADDRESS": APP,
                "HOMEKIT_ADVERTISE": "false",
                "DATA_PATH": str(tmp_path),
            }
        )
        path = tmp_path / "homekit.state"
        driver = homekit.HomeKit(config, path)._driver
        with monkeypatch.context() as patch:
            patch.setattr(statefile, "write", full)
            driver.persist()
            driver.persist()
        assert driver.unsaved
        assert not path.exists()
        assert caplog.text.count("Cannot store the pairing") == 1
        driver.persist()
        assert not driver.unsaved
        assert path.exists()

    run(main)


def test_the_copy_is_whole_while_the_pairing_changes(tmp_path: Path) -> None:
    async def main() -> None:
        driver = homekit.Driver(
            loop=asyncio.get_running_loop(),
            address=APP,
            port=1,
            persist_file=str(tmp_path / "homekit.state"),
            advertise=False,
        )
        driver.persist()

        def store() -> None:
            for _ in range(100):
                driver.state.increment_config_version()
                driver.persist()
                assert not driver.unsaved

        def copy() -> None:
            for _ in range(100):
                driver.keep_copy()

        await asyncio.gather(asyncio.to_thread(store), asyncio.to_thread(copy))
        files = [tmp_path / "homekit.state", tmp_path / "homekit.state.bak"]
        assert files[0].read_text() == files[1].read_text()

    run(main)
