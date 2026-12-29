"""One step of tests/upgrade_check.sh: use a paired bridge with one app version.

Usage: upgrade_step.py <folder> <label> <recording on|off> <talk and lights on|off>
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

import controller as home
from conftest import free_port, make_config, running, until
from controller import Controller, pair
from fake_protect import FakeProtect
from pyhap.client.identity import ClientIdentity
from test_end_to_end import streams_known, watch


def numbers(cameras: dict[str, home.Accessory]) -> dict[str, int]:
    """Return what rooms, automations and notifications hang on."""
    found = {}
    for name, camera in cameras.items():
        found[name] = camera.aid
        for item in camera.services:
            for char in item["characteristics"]:
                key = f"{name}/{item['type']}/{item['iid']}/{char['type']}"
                found[key] = char["iid"]
    return found


async def main(folder: Path, label: str, recording: bool, extras: bool) -> None:
    media = Path(os.environ.get("TEST_MEDIA_DIR") or folder / "media")
    media.mkdir(exist_ok=True)
    fake = FakeProtect(media)
    await fake.start()
    data, identity_file, before_file = folder / "data", folder / "identity", folder / "numbers"
    data.mkdir(exist_ok=True)
    config = make_config(fake, data, recording=recording)
    if extras:
        config = replace(config, talk=True, lights=True)
    async with running(fake, config) as app:
        await until(lambda: streams_known(app), 60)
        first = not identity_file.exists()
        if first:
            identity = await pair("127.0.0.1", config.homekit_port, app.app._homekit.pin)
            identity.save(identity_file)
        phone = Controller(ClientIdentity.load(identity_file))
        await phone.connect("127.0.0.1", config.homekit_port)
        cameras = await phone.accessories()
        yard, door = cameras["Test Yard"], cameras["Test Door"]

        light = next(iter(fake.lights.values())).name
        assert yard.has(home.SPEAKER) == door.has(home.SPEAKER) == (light in cameras) == extras
        now = numbers(cameras)
        moved = "first run"
        if not first:
            before = json.loads(before_file.read_text())
            changed = [k for k in before.keys() & now.keys() if before[k] != now[k]]
            assert not changed, changed
            names = [{k for k in x if "/" not in k and k != light} for x in (before, now)]
            assert names[0] == names[1]
            # A number never gets another meaning.
            meaning = {
                (k.split("/")[0], v): k.split("/")[-1] for k, v in before.items() if "/" in k
            }
            for key, number in ((k, v) for k, v in now.items() if "/" in k):
                kind = key.split("/")[-1]
                assert meaning.get((key.split("/")[0], number), kind) == kind, key
            moved = f"{len(before.keys() - now.keys())} gone, {len(now.keys() - before.keys())} new"
        before_file.write_text(json.dumps(now))

        with tempfile.TemporaryDirectory() as temporary:
            ports, keys = (free_port(), free_port()), (os.urandom(30), os.urandom(30))
            watching = asyncio.create_task(watch(Path(temporary), *ports, keys, 3))
            await asyncio.sleep(0.5)
            live = await phone.start_live(
                door, address="127.0.0.1", video_port=ports[0], audio_port=ports[1], keys=keys
            )
            frames = await watching
            if extras:
                await live.say(1)
            await live.stop()
        motion = yard.find(home.MOTION, home.DETECTED)
        await phone.client.subscribe(yard.aid, motion)
        fake.event(next(iter(fake.cameras)), "motion", "event1")
        await phone.client.wait_event(yard.aid, motion, True)

        recorded = "not offered"
        if yard.has(home.RECORDING):
            if first:
                await phone.enable_recording(yard, (1920, 1080, 30))
            video = app.app._videos[next(iter(fake.cameras))]
            await until(lambda: video.buffer.filled, 40)
            pulled = await phone.record(yard, 5, fragments=1)
            recorded = f"{pulled.kinds.count('mediaFragment')} fragments"
            assert not recorded.startswith("0")
        await phone.close()
    await fake.stop()
    state = json.loads((data / "homekit.state").read_text())
    print(
        f"{label}: still paired, config number {state['config_version']}, "
        f"instance numbers {moved}, live {frames['fps']} fps, motion ok, recording {recorded}"
    )


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]), sys.argv[2], *(x == "on" for x in sys.argv[3:5])))
