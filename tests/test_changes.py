"""What the app does when a camera comes back, turns out to be more, or stays broken."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import controller as home
import pytest
from bad_link import PHONE, BadLink, Link
from conftest import free_port, make_config, patience, run, running, until
from fake_protect import FakeProtect
from test_end_to_end import ffmpegs, pair_and_connect, phone_again, streams_known
from test_recovery import NoVideo

from homekit_cameras import app as app_module
from homekit_cameras import ffmpeg, homekit
from homekit_cameras import hub as hub_module
from homekit_cameras.ffmpeg import FfmpegError
from homekit_cameras.hub import CameraState
from homekit_cameras.protect import CONNECTED, Camera
from homekit_cameras.registry import Known
from homekit_cameras.streams import StreamInfo
from homekit_cameras.talk import Talk
from homekit_cameras.video import CameraVideo


def test_a_broken_stream_gets_its_pauses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Also while another camera is offline, for which the hub lists all of them often."""
    monkeypatch.setattr(app_module, "PROBE_RETRY", 0.2)
    looks: list[str] = []

    async def probe(url: str) -> StreamInfo:
        looks.append(url.rsplit("/", 1)[1])
        raise FfmpegError("No data")

    monkeypatch.setattr(ffmpeg, "probe", probe)

    async def main() -> None:
        fake: Any = SimpleNamespace(host="127.0.0.1", port=1, stream_port=1, fingerprint=None)
        app = app_module.App(make_config(fake, tmp_path))
        monkeypatch.setattr(app._relay, "local_url", lambda url: url)

        async def describe(url: str) -> None:
            return None

        monkeypatch.setattr(app._relay, "describe", describe)
        states = app._hub.states
        for name in ("broken", "other"):
            camera = Camera(name, name, CONNECTED, "G5", "AA", True, True, True, False, False)
            states[name] = CameraState(camera, {"high": f"rtsps://x/{name}"})
        states["other"].camera = replace(states["other"].camera, state="DISCONNECTED")
        app._hub.connected = True
        tasks = [
            asyncio.create_task(app._follow_cameras()),
            asyncio.create_task(app._probe_streams()),
        ]
        for _ in range(30):
            app._hub._listener.cameras_changed()
            await asyncio.sleep(0.05)
        # At 0, 0.2, 0.6 and 1.4 seconds.
        assert 2 <= len(looks) <= 4
        assert set(looks) == {"broken"}

        # The other camera is back. That says nothing about this one.
        states["other"].camera = replace(states["other"].camera, state=CONNECTED)
        app._hub._listener.cameras_changed()
        await until(lambda: "other" in looks, 2)
        assert looks.count("broken") <= 4

        # Its own news are a reason to look at once.
        looks.clear()
        states["broken"].streams = {"high": "rtsps://x/new"}
        app._hub._listener.cameras_changed()
        await until(lambda: "new" in looks, 0.5)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    run(main, 20)


@pytest.mark.parametrize("recording", [False, True])
def test_a_late_doorbell_gets_the_numbers_of_an_early_one(tmp_path: Path, recording: bool) -> None:
    """Otherwise the next start would move them, and automations with them."""

    async def main() -> None:
        config = replace(make_config(FakeProtect(tmp_path), tmp_path), cert_fingerprint=None)
        config = replace(config, recording=recording)

        async def numbers(order: list[str]) -> dict[tuple[str, int, str], int]:
            bridge = homekit.HomeKit(config, tmp_path / "homekit.state")
            known = Known(10, "Yard", "G5", "AA", order[0] == "doorbell")
            video = cast(CameraVideo, NoVideo())
            await bridge.add("a", known, video)
            for part in order:
                if part == "talk":
                    bridge.offer_talk("a", Talk(lambda: "Yard", cast(Any, None)))
                else:
                    bridge.offer_doorbell("a")
                    bridge.offer_doorbell("a")
            camera = bridge.accessories["a"]
            (primary,) = [s for s in camera.services if s.is_primary_service]
            assert primary.display_name == "Doorbell"
            found = {}
            for number, service in enumerate(camera.services):
                same = [s for s in camera.services[:number] if s.type_id == service.type_id]
                for part_of in (service, *service.characteristics):
                    key = (service.display_name, len(same), part_of.display_name)
                    found[key] = camera.iid_manager.get_iid(part_of)
            assert len(set(found.values())) == len(found)
            return found

        early = await numbers(["doorbell", "talk"])
        assert await numbers(["talk", "doorbell"]) == early
        assert await numbers(["nothing yet", "talk"]) == early

    run(main, 20)


def test_a_camera_turns_out_to_be_a_doorbell(
    media_folder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hub_module, "REFRESH_INTERVAL", 0.3)
    monkeypatch.setattr(hub_module, "ERROR_REFRESH", 0.3)

    async def main() -> None:
        fake = FakeProtect(media_folder)
        await fake.start()
        yard_id = next(iter(fake.cameras))
        config = replace(make_config(fake, tmp_path), talk=True)
        async with running(fake, config) as app:
            await until(lambda: len(app.app._homekit.accessories) == 3)
            phone = await pair_and_connect(app)
            before = (await phone.accessories())["Test Yard"]
            assert before.has(home.SPEAKER)
            assert not before.has(home.DOORBELL)
            version = app.app._homekit._driver.state.config_version

            fake.cameras[yard_id].package_camera = True
            camera = app.app._homekit.accessories[yard_id]
            await until(lambda: camera._ring is not None, 5)
            assert app.app._homekit._driver.state.config_version == version + 1
            after = (await phone.accessories())["Test Yard"]
            assert after.aid == before.aid
            iids = {s["iid"] for s in before.services}
            assert iids < {s["iid"] for s in after.services}
            button = after.find(home.DOORBELL, home.PRESSED)
            await phone.client.subscribe(after.aid, button)
            fake.event(yard_id, "ring", "event1")
            await phone.client.wait_event(after.aid, button, 0)
            await phone.close()

        # The next start gives everything the same numbers.
        async with running(fake, config) as app:
            await until(lambda: app.app._healthy())
            await phone_again(phone, config.homekit_port)
            again = (await phone.accessories())["Test Yard"]
            assert again.aid == before.aid
            assert {s["iid"]: s["type"] for s in again.services} == {
                s["iid"]: s["type"] for s in after.services
            }
            await phone.close()
        await fake.stop()

    run(main, 60)


def test_recording_is_switched_one_after_the_other(tmp_path: Path) -> None:
    """The buffer counts on HAP-python never to start it while it still stops."""

    async def main() -> None:
        config = replace(make_config(FakeProtect(tmp_path), tmp_path), cert_fingerprint=None)
        bridge = homekit.HomeKit(replace(config, recording=True), tmp_path / "homekit.state")
        steps: list[str] = []

        class Buffer:
            def start(self) -> None:
                steps.append("start")

            async def stop(self) -> None:
                steps.append("stopping")
                await asyncio.sleep(0.05)
                steps.append("stopped")

        video: Any = NoVideo()
        video.buffer = Buffer()
        await bridge.add("a", Known(10, "Yard", "G5", "AA", False), video)
        camera = bridge.accessories["a"]
        wanted = [True]
        camera._recording_media_wanted = lambda: wanted[0]
        for on in (True, False):
            wanted[0] = on
            camera._arm_recording_media()
            await asyncio.sleep(0.01)
        assert steps == ["start", "stopping"]
        wanted[0] = True
        camera._arm_recording_media()
        await until(lambda: len(steps) == 4, 2)
        assert steps == ["start", "stopping", "stopped", "start"]
        await camera.stop()

    run(main, 10)


@pytest.mark.integration
def test_an_open_view_does_not_need_the_api(media_folder: Path, tmp_path: Path) -> None:
    async def main() -> None:
        fake = FakeProtect(media_folder)
        await fake.start()
        fake.rtsp.broadcasts = {}
        config = replace(make_config(fake, tmp_path), instant_start=True)
        async with running(fake, config) as app:
            await until(lambda: streams_known(app), 60)
            video = next(iter(app.app._videos.values()))
            await until(lambda: video._is_warm("high"), 30)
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
            await until(lambda: link.pictures() and link.pictures()[-1].complete)
            await asyncio.sleep(1)
            commands, sessions = ffmpegs(), set(fake.rtsp.sessions)
            assert len(commands) == 1
            loop = asyncio.get_running_loop()
            began = loop.time()
            fake.stop_api()
            await until(lambda: not app.app._hub.connected, 5)
            await asyncio.sleep(5)
            await fake.start_api()
            await until(lambda: app.app._hub.connected, 30)
            await asyncio.sleep(1)
            assert ffmpegs() == commands, "the same ffmpeg goes on"
            assert set(fake.rtsp.sessions) == sessions
            numbers = [p[0] for p in link.packets]
            assert numbers == list(range(numbers[0], numbers[0] + len(numbers)))
            times = [p.when for p in link.pictures() if p.when >= began]
            gaps = [b - a for a, b in pairwise(times)]
            assert max(gaps) < 1.5 * patience(), "no picture is missing"
            await live.stop()
            link.close()
            await phone.close()
        await fake.stop()

    run(main, 150)


@pytest.mark.integration
def test_recording_is_ready_soon_after_a_long_outage(media_folder: Path, tmp_path: Path) -> None:
    async def main() -> None:
        fake = FakeProtect(media_folder)
        await fake.start()
        config = make_config(fake, tmp_path, recording=True)
        async with running(fake, config) as app:
            await until(lambda: streams_known(app), 60)
            phone = await pair_and_connect(app)
            yard = (await phone.accessories())["Test Yard"]
            await phone.enable_recording(yard, (1280, 720, 30))
            yard_id = next(iter(fake.cameras))
            buffer = app.app._videos[yard_id].buffer
            await until(lambda: buffer.filled, 40)

            attempts = 0
            source = buffer._source

            async def counted() -> Any:
                nonlocal attempts
                attempts += 1
                return await source()

            buffer._source = counted
            fake.set_state(yard_id, "DISCONNECTED")
            for session in list(fake.rtsp.sessions):
                await session.close()
            # They come after 2, 4 and 8 seconds, and the next one after 16 more.
            await until(lambda: attempts == 3, 40)
            await asyncio.sleep(2)
            assert not buffer.filled
            fake.set_state(yard_id, CONNECTED)
            # Without waiting for the end of that pause. Looking at the streams again and the
            # first piece of video take about 8 seconds more.
            await until(lambda: attempts == 4, 2 * patience())
            await until(lambda: buffer.filled, 20 * patience())
            assert attempts == 4
            await phone.close()
        await fake.stop()

    run(main, 150)
