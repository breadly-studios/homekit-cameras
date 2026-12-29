"""Checks a running container from the outside: fake console, phone and hub.

Run by tests/container_check.sh, on a Docker network of its own.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import sys
import tempfile
from pathlib import Path

import controller as home
from controller import Controller, pair
from fake_protect import FakeProtect
from fake_protect.media import make
from fake_protect.server import default_cameras
from pyhap.client.identity import ClientIdentity
from test_end_to_end import fetch, probe_frames, watch
from zeroconf import Zeroconf
from zeroconf.asyncio import AsyncServiceBrowser, AsyncZeroconf

APP = os.environ.get("APP_HOST", "app")
STATE = Path("/shared")
KIND = "_hap._tcp.local."


async def status() -> dict[str, object]:
    try:
        data: dict[str, object] = json.loads(await fetch(f"http://{APP}:8583/status.json"))
        return data
    except OSError:
        return {"cameras": []}


async def wait_for_streams(seconds: float = 60) -> None:
    async with asyncio.timeout(seconds):
        while True:
            cameras = (await status())["cameras"]
            assert isinstance(cameras, list)
            if len(cameras) == 3 and all(len(c["streams"]) == 3 for c in cameras):
                return
            await asyncio.sleep(0.5)


async def discover() -> str:
    """Find the bridge with multicast DNS, as Apple Home does."""
    found: asyncio.Queue[str] = asyncio.Queue()

    def changed(zeroconf: Zeroconf, service_type: str, name: str, state_change: object) -> None:
        found.put_nowait(name)

    async with AsyncZeroconf() as browser:
        async with asyncio.timeout(15):
            async with AsyncServiceBrowser(browser.zeroconf, KIND, handlers=[changed]):
                name = await found.get()
        info = await browser.async_get_service_info(KIND, name)
        assert info is not None
        assert info.port == 51850
        assert socket.gethostbyname(APP) in info.parsed_addresses()
    return name


async def report(app: str, port: int) -> None:
    """Send RTCP reports to the app, as a watching phone does."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        while True:
            sock.sendto(b"\x80\xc9\x00\x01\x00\x00\x00\x01", (app, port))
            await asyncio.sleep(1)


async def main(again: bool) -> None:
    fake = FakeProtect(STATE)
    fake.host = "0.0.0.0"
    fake.port, fake.stream_port = 8443, 7441
    for fake_camera in default_cameras():
        for clip in fake_camera.clips.values():
            make(clip, STATE)
    await fake.start()
    await wait_for_streams()
    app = socket.gethostbyname(APP)
    me = socket.gethostbyname(socket.gethostname())
    page = await fetch(f"http://{APP}:8583/")
    saved = STATE / "identity.json"
    if again:
        assert "Paired</span>" in page
        identity = ClientIdentity.load(saved)
    else:
        found = re.search(r'class="pin">([\d-]+)<', page)
        assert found is not None
        identity = await pair(app, 51850, found[1])
        identity.save(saved)
    phone = Controller(identity)
    await phone.connect(app, 51850)
    cameras = await phone.accessories()
    yard, drive = cameras["Test Yard"], cameras["Test Drive"]
    print("accessories:", ", ".join(cameras))
    print("announced on the network as:", await discover())
    code, image = await phone.snapshot(yard, 640, 360)
    print("snapshot: HTTP", code, len(image), "bytes")
    assert code == 200

    door = cameras["Test Door"]
    for camera, name, audio_ms in (
        (yard, "H.264 2K", 20),
        (drive, "HEVC 2K", 20),
        (door, "H.264 1080p", 20),
        (door, "H.264 1080p, from away", 60),
    ):
        keys = os.urandom(30), os.urandom(30)
        with tempfile.TemporaryDirectory() as folder:
            watching = asyncio.create_task(watch(Path(folder), 40000, 40002, keys, 5))
            reporting = asyncio.create_task(report(app, 40000))
            live = await phone.start_live(
                camera, address=me, video_port=40000, audio_port=40002, keys=keys, audio_ms=audio_ms
            )
            frames = await watching
            reporting.cancel()
            await live.stop()
        print(f"live view from {name}:", frames)
        assert frames["video"] >= 60
        assert frames["fps"] == 30
        assert frames["audio"] >= 50

    motion = yard.find(home.MOTION, home.DETECTED)
    await phone.client.subscribe(yard.aid, motion)
    fake.event(next(iter(fake.cameras)), "motion", "e1")
    await phone.client.wait_event(yard.aid, motion, True)
    print("motion: arrived")

    assert yard.has(home.RECORDING) == again
    if again:
        for camera, size, name in (
            (yard, (1920, 1080, 30), "H.264 2K"),
            (drive, (1920, 1080, 30), "HEVC 2K"),
            (door, (1920, 1080, 30), "H.264 1080p"),
        ):
            await phone.enable_recording(camera, size)
            async with asyncio.timeout(40):
                while True:
                    rows = (await status())["cameras"]
                    assert isinstance(rows, list)
                    wanted = camera.value(home.INFORMATION, home.NAME)
                    if any(r["name"] == wanted and r["recording"] == "Ready" for r in rows):
                        break
                    await asyncio.sleep(0.5)
            await asyncio.sleep(3)
            recording = await phone.record(camera, 6)
            picture, sound = await probe_frames(recording.data)
            print(
                f"recording from {name}: {picture['codec_name']} {picture['width']}x"
                f"{picture['height']}, {picture['nb_read_frames']} frames, {sound['codec_name']},"
                f" first fragment after {recording.first_media_after:.1f} s"
            )
            assert picture["codec_name"] == "h264"
            assert picture["height"] == 1080
            assert int(picture["nb_read_frames"]) >= 90
    rows = (await status())["cameras"]
    assert isinstance(rows, list)
    for row in rows:
        print(f"{row['name']}: {row['last_view']}; notice: {row['notice']}")
        assert row["notice"] is None
    await phone.close()
    await fake.stop()
    print("ok")


if __name__ == "__main__":
    asyncio.run(main(again="again" in sys.argv))
