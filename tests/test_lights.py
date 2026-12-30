"""Flood lights: from the console to Apple Home and back."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import controller as home
import pytest
from conftest import make_config, run, running, until
from fake_protect import FakeLight
from pyhap.errors import HapStatusError
from test_console import console
from test_end_to_end import fetch, pair_and_connect

from homekit_cameras import app as app_module
from homekit_cameras import homekit
from homekit_cameras import hub as hub_module
from homekit_cameras.hub import Hub, Listener
from homekit_cameras.lights import LightAccessory, level_of, percent_of
from homekit_cameras.protect import Camera, Light, ProtectError
from homekit_cameras.registry import FIRST_LIGHT_AID, Known, Registry

LIGHT = Light("a", "Flood", "CONNECTED", "UP FloodLight", "AA", False, 6)


def test_levels() -> None:
    assert [percent_of(level) for level in range(1, 7)] == [17, 33, 50, 67, 83, 100]
    assert [level_of(percent_of(level)) for level in range(1, 7)] == list(range(1, 7))
    assert (level_of(1), level_of(100)) == (1, 6)


def test_lights_have_numbers_of_their_own(tmp_path: Path) -> None:
    path = tmp_path / "lights.json"
    registry = Registry(path, FIRST_LIGHT_AID)
    assert registry.remember("a", "Flood", "", "AA", dimmable=True).aid == 1000
    assert registry.remember("b", "Yard Light", "", "BB").aid == 1001
    registry.forget("a")
    again = Registry(path, FIRST_LIGHT_AID)
    # It can still be dimmed when it is back, or its services would change.
    known = again.remember("a", "Flood", "", "AA")
    assert (known.aid, known.dimmable, known.present) == (1000, True, True)


def test_lights_come_and_go(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hub_module, "REFRESH_INTERVAL", 0.2)
    monkeypatch.setattr(hub_module, "ERROR_REFRESH", 0.2)
    monkeypatch.setattr(hub_module, "LIGHT_CHECK", 0.1)
    monkeypatch.setattr(hub_module, "FORGET_AFTER", 1.0)
    removed: list[str] = []

    async def main() -> None:
        async with console(tmp_path) as fake:
            yard, _, door = fake.cameras.values()
            yard.flood_light = False
            # A light can be left out by its name, without its camera.
            door.flood_light = False
            fake.refuse_lights = True
            config = replace(
                make_config(fake, tmp_path),
                qualities=("medium",),
                lights=True,
                exclude_cameras=frozenset({"test door light"}),
            )
            hub = Hub(config, Listener(light_removed=removed.append), (), ["long-gone"])
            task = asyncio.create_task(hub.run())
            # A key without the right to see lights costs nothing but the lights.
            await until(lambda: hub.lights_error is not None)
            assert hub.connected
            assert hub.lights.keys() == {yard.id}
            await asyncio.sleep(1.3)
            assert removed == []
            fake.refuse_lights = False
            (flood,) = fake.lights.values()
            await until(lambda: hub.lights.keys() == {yard.id, flood.id})
            assert hub.connected
            assert hub.lights_error is None
            await until(lambda: removed == ["long-gone"])

            await hub.set_light(flood.id, True, 3)
            assert (flood.on, flood.level) == (True, 3)
            await hub.set_light(flood.id, None, 4)
            assert (flood.on, flood.level) == (True, 4)
            await hub.set_light(yard.id, True, None)
            assert yard.flood_light is True
            assert hub.lights[yard.id].on
            # One in a camera can only be switched.
            assert hub.lights[yard.id].level is None

            fake.lights["new"] = FakeLight("66d025b301ebc903e8000102", "New")
            fake.push("devices", "add", fake.lights["new"].to_api())
            await until(lambda: len(hub.lights) == 3)
            del fake.lights["new"]
            await until(lambda: removed[1:] == ["66d025b301ebc903e8000102"])

            flood.state = "DISCONNECTED"
            fake.push_light(flood)
            await until(lambda: not hub.lights[flood.id].connected)
            with pytest.raises(ProtectError):
                await hub.set_light(flood.id, True, None)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    run(main, 40)


def test_a_moving_slider_sends_only_the_latest(tmp_path: Path) -> None:
    sent: list[tuple[bool | None, int | None]] = []
    broken = False

    async def write(on: bool | None, level: int | None) -> None:
        sent.append((on, level))
        await asyncio.sleep(0.05)
        if broken:
            raise ProtectError("refused")

    async def main() -> None:
        nonlocal broken
        fake: Any = SimpleNamespace(host="127.0.0.1", port=1, stream_port=1, fingerprint=None)
        bridge = homekit.HomeKit(make_config(fake, tmp_path), tmp_path / "homekit.state")
        known = Known(1000, "Flood", "UP FloodLight", "AA", False, dimmable=True)
        light = LightAccessory(bridge._driver, known, write)

        async def dim(percent: int) -> None:
            await light.change({light._brightness: percent})

        assert not light.available
        light.show(LIGHT, reachable=True)
        assert light.available
        await asyncio.gather(light.change({light._on: 1}), *(dim(p) for p in (10, 30, 50, 80)))
        assert sent == [(True, None), (None, 5)]
        await dim(0)
        assert len(sent) == 2
        # Everyone whose wish was in it hears that it failed.
        broken = True
        results = await asyncio.gather(*(dim(p) for p in (10, 30, 50)), return_exceptions=True)
        assert [type(r) for r in results] == [HapStatusError] * 3
        broken = False
        await light.change({light._on: 0, light._brightness: 40})
        assert sent[-1] == (False, 2)
        # 80 percent means the same level as the 83 percent of the console.
        light._brightness.value = 80
        light.show(replace(LIGHT, level=5), reachable=True)
        assert light._brightness.value == 80
        light.show(replace(LIGHT, level=1, on=True), reachable=False)
        assert (light._on.value, light._brightness.value) == (True, 17)
        assert not light.available
        light.show(LIGHT, reachable=True)
        light.gone()
        assert not light.available

    run(main, 20)


class SlowConsole:
    """Answers with what was true when it was asked, or does not switch at all."""

    def __init__(self) -> None:
        self.camera = Camera.from_api(
            {
                "id": "c",
                "name": "Yard",
                "state": "CONNECTED",
                "ledSettings": {"floodLed": False},
            }
        )
        self.light = LIGHT
        self.obeys = True
        self.delay = 0.0
        self.asked = 0

    async def cameras(self) -> list[Camera]:
        answer = [self.camera]
        await asyncio.sleep(self.delay)
        return answer

    async def lights(self) -> list[Light]:
        self.asked += 1
        return [self.light]

    async def streams(self, camera_id: str) -> dict[str, str]:
        return {"high": "rtsps://192.0.2.1/x"}

    async def set_light(self, light: Light, *, on: bool | None, level: int | None) -> None:
        if self.obeys and light.id == "c":
            self.camera = replace(self.camera, flood_light=on)


def hub_with(client: SlowConsole, folder: Path, *, lights: bool, listener: Listener) -> Hub:
    fake: Any = SimpleNamespace(host="127.0.0.1", port=1, stream_port=1, fingerprint=None)
    config = replace(make_config(fake, folder), lights=lights, qualities=("high",))
    hub = Hub(config, listener)
    hub._client = client  # type: ignore[assignment]
    return hub


def test_no_old_state_of_a_light_stays(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hub_module, "LIGHT_CHECK", 0.3)

    async def main() -> None:
        client: Any = SlowConsole()
        hub = hub_with(client, tmp_path, lights=True, listener=Listener())
        await hub._refresh(client)
        # A list of cameras from before the switch does not undo it.
        client.delay = 0.1
        refresh = asyncio.create_task(hub._refresh(client))
        await asyncio.sleep(0.05)
        await hub.set_light("c", True, None)
        await refresh
        assert hub.lights["c"].on
        client.delay = 0.0

        follow = asyncio.create_task(hub._follow_lights(client))
        await asyncio.sleep(0.05)
        assert client.asked == 1
        # The console takes this one and does nothing.
        client.obeys = False
        await hub.set_light("c", False, None)
        assert not hub.lights["c"].on
        await until(lambda: hub.lights["c"].on, 5)

        # Each change starts the wait again.
        asked = client.asked
        for _ in range(5):
            await hub.set_light("a", True, None)
            await asyncio.sleep(0.1)
        assert client.asked == asked
        await until(lambda: client.asked == asked + 1, 5)
        assert not hub.lights["a"].on
        follow.cancel()
        await asyncio.gather(follow, return_exceptions=True)

    run(main, 20)


def test_without_the_setting_lights_are_listed_once(tmp_path: Path) -> None:
    heard: list[str] = []

    async def main() -> None:
        client: Any = SlowConsole()
        listener = Listener(
            cameras_changed=lambda: heard.append("cameras"),
            lights_changed=lambda: heard.append("lights"),
        )
        hub = hub_with(client, tmp_path, lights=False, listener=listener)
        async with asyncio.timeout(5):
            await hub._follow_lights(client)
        assert (client.asked, heard) == (1, ["lights"])

    run(main, 20)


@pytest.mark.parametrize("lights", [False, True])
def test_a_damaged_list_of_lights_costs_only_the_lights(tmp_path: Path, lights: bool) -> None:
    (tmp_path / "lights.json").write_text("{")

    async def main() -> None:
        fake: Any = SimpleNamespace(host="127.0.0.1", port=1, stream_port=1, fingerprint=None)
        app = app_module.App(replace(make_config(fake, tmp_path), lights=lights))
        assert app._lights is None
        error = app._collect().lights_error
        assert (error is not None and "lights.json is damaged" in error) == lights

    run(main, 20)


def test_news_of_a_light_leaves_the_streams_alone(tmp_path: Path) -> None:
    async def main() -> None:
        fake: Any = SimpleNamespace(host="127.0.0.1", port=1, stream_port=1, fingerprint=None)
        app = app_module.App(replace(make_config(fake, tmp_path), lights=True))
        task = asyncio.create_task(app._follow_cameras())
        news = [False]
        video: Any = SimpleNamespace(follow=lambda: news[0])
        app._videos["a"] = video
        app._hub._listener.lights_changed()
        await until(lambda: not app._changed.is_set(), 5)
        await asyncio.sleep(0.1)
        assert not app._probe_wanted.is_set()
        news[0] = True
        app._hub._listener.cameras_changed()
        await until(app._probe_wanted.is_set, 5)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    run(main, 20)


@pytest.mark.integration
def test_switching_from_apple_home(
    media_folder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hub_module, "LIGHT_CHECK", 0.1)

    async def main() -> None:
        async with console(media_folder) as fake:
            fake.cameras["66d025b301ebc903e8000001"].flood_light = False
            (flood,) = fake.lights.values()
            off = make_config(fake, tmp_path)
            page = f"http://127.0.0.1:{off.status_port}"
            async with running(fake, off) as app:
                await until(lambda: len(app.app._hub.lights) == 2)
                phone = await pair_and_connect(app)
                # Without the setting the page shows them, and Apple Home does not.
                assert "Set LIGHTS to true" in await fetch(page)
                assert not any(a.has(home.LIGHT) for a in (await phone.accessories()).values())
                await phone.close()
            assert not (tmp_path / "lights.json").exists()

            folder = tmp_path / "second"
            folder.mkdir()
            async with running(fake, replace(off, lights=True, data_path=folder)) as app:
                await until(lambda: len(app.app._homekit.lights) == 2)
                await until(lambda: all(x.available for x in app.app._homekit.lights.values()))
                phone = await pair_and_connect(app)
                accessories = await phone.accessories()
                light, inside = accessories["Flood"], accessories["Test Yard Light"]
                assert light.value(home.LIGHT, home.BRIGHTNESS) == 100
                on = light.find(home.LIGHT, home.ON)
                await phone.client.subscribe(light.aid, on)
                await phone.write(light, home.LIGHT, home.ON, 1)
                assert flood.on
                await phone.write(light, home.LIGHT, home.BRIGHTNESS, 50)
                assert flood.level == 3
                await phone.write(inside, home.LIGHT, home.ON, 1)
                assert fake.cameras["66d025b301ebc903e8000001"].flood_light

                # Someone else switches it off, and Apple Home hears of it.
                flood.on = False
                fake.push_light(flood)
                await phone.client.wait_event(light.aid, on, False)

                # A refused change is an error in Apple Home, not a lie.
                fake.refuse_lights = True
                body = {"characteristics": [{"aid": light.aid, "iid": on, "value": 1}]}
                frame = await phone.client._request(
                    b"PUT", b"/characteristics", json.dumps(body).encode()
                )
                assert json.loads(frame.body)["characteristics"][0]["status"] == -70402
                assert not flood.on
                await phone.close()

    run(main, 60)
