"""Watches four cameras like a restless family for a long time.

Usage: tests/soak.py minutes [instant]. It starts the app as a process of its own, with a
fake console, and prints what the app holds on to while nobody is watching.
With ``instant`` the streams stay open (INSTANT_START), and the console drops
them all every now and then.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import sys
import tempfile
import time
import urllib.request
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

from bad_link import PHONE, BadLink, Link
from conftest import free_port
from controller import Accessory, Controller, LiveSession, pair
from fake_protect import FakeProtect
from fake_protect.media import Clip
from fake_protect.server import API_KEY, FakeCamera

VIEWERS = 2


def cameras() -> list[FakeCamera]:
    clips = {
        "high": Clip("h264", 2688, 1512, fps=30),
        "medium": Clip("h264", 1280, 720, fps=30),
        "low": Clip("h264", 640, 360, fps=30),
    }
    return [
        FakeCamera(f"66d025b301ebc903e800001{n}", f"Test {n}", "UVC G5 Flex", dict(clips))
        for n in range(4)
    ]


def family(pid: int) -> list[int]:
    """Return a process with all that it started."""
    found = [pid]
    for parent in found:
        for task in Path(f"/proc/{parent}/task").glob("*/children"):
            # It may be gone already.
            with contextlib.suppress(OSError):
                found += map(int, task.read_text().split())
    return found


def measure(pid: int, temporary: Path) -> dict[str, int]:
    status = dict(
        line.split(":", 1) for line in Path(f"/proc/{pid}/status").read_text().splitlines()
    )
    files = []
    for file in Path(f"/proc/{pid}/fd").iterdir():
        with contextlib.suppress(OSError):
            files.append(os.readlink(file))
    return {
        "memory MB": int(status["VmRSS"].split()[0]) // 1024,
        "threads": int(status["Threads"]),
        "files": len(files),
        "sockets": sum(f.startswith("socket:") for f in files),
        "ffmpeg": len(family(pid)) - 1,
        "temporary": len(list(temporary.iterdir())),
    }


class Viewer:
    """A phone that opens views, changes them, and leaves politely or not."""

    def __init__(self, phone: Controller, rooms: list[Accessory], seed: int) -> None:
        self._phone = phone
        self._rooms = rooms
        self._random = random.Random(seed)
        self.count: Counter[str] = Counter()

    async def watch(self) -> None:
        dice = self._random
        link = BadLink(Link(loss=dice.choice((0.0, 0.0, 0.02, 0.12))))
        await link.open()
        away = dice.random() < 0.75
        room = dice.choice(self._rooms)
        size = (1280, 720, 30) if away else (1920, 1080, 30)
        try:
            live = await self._phone.start_live(
                room,
                address=PHONE,
                video_port=link.port,
                audio_port=free_port(),
                keys=(link.key, bytes(30)),
                size=size,
                audio_ms=60 if away else 20,
                max_kbps=299 if away else 2000,
            )
            self.count["away" if away else "home"] += 1
            await self._look(link, live, dice.uniform(0.0, 14.0))
        finally:
            link.close()

    async def _look(self, link: BadLink, live: LiveSession, seconds: float) -> None:
        dice = self._random
        await asyncio.sleep(seconds)
        if link.packets:
            self.count["with picture"] += 1
        elif seconds > 6:
            self.count["no picture in 6 s"] += 1
        if dice.random() < 0.3:
            self.count["changed"] += 1
            await live.reconfigure((640, 360, 30), 132)
            await asyncio.sleep(dice.uniform(0.0, 5.0))
        if dice.random() < 0.2:
            self.count["vanished"] += 1
            return
        await live.stop()

    async def run(self, until: float) -> None:
        while time.monotonic() < until:
            await self.watch()
            if self._random.random() < 0.5:
                status, _ = await self._phone.snapshot(self._random.choice(self._rooms), 640, 360)
                self.count[f"snapshot {status}"] += 1


async def idle(pid: int) -> None:
    async with asyncio.timeout(60):
        while len(family(pid)) > 1:
            await asyncio.sleep(0.5)
    await asyncio.sleep(1)


async def main(minutes: float, instant: bool) -> None:
    media = Path(os.environ.get("TEST_MEDIA_DIR") or tempfile.mkdtemp(prefix="soak-media-"))
    fake = FakeProtect(media, cameras())
    await fake.start()
    if instant:
        fake.rtsp.broadcasts = {}
    with tempfile.TemporaryDirectory(prefix="soak-") as folder:
        data, temporary = Path(folder, "data"), Path(folder, "tmp")
        data.mkdir()
        temporary.mkdir()
        status, homekit = free_port(), free_port()
        settings = {
            "PATH": os.environ["PATH"],
            "TMPDIR": str(temporary),
            "DATA_PATH": str(data),
            "UNVR_HOST": fake.host,
            "UNVR_PORT": str(fake.port),
            "UNVR_STREAM_PORT": str(fake.stream_port),
            "UNVR_API_KEY": API_KEY,
            "UNVR_CERT_FINGERPRINT": fake.fingerprint,
            "HOMEKIT_ADDRESS": "127.0.0.1",
            "HOMEKIT_ADVERTISE": "false",
            "HOMEKIT_PORT": str(homekit),
            "HOME_HUBS": "192.0.2.99",
            "HOME_NETWORKS": "127.0.0.0/8",
            "INSTANT_START": str(instant).lower(),
            "STATUS_HOST": "127.0.0.1",
            "STATUS_PORT": str(status),
        }
        program = Path(sys.executable).with_name("homekit-cameras")
        with open(Path(folder, "log"), "w") as log:
            app = await asyncio.create_subprocess_exec(program, env=settings, stderr=log)
            trouble = asyncio.create_task(drop_streams(fake)) if instant else None
            try:
                await soak(app.pid, temporary, status, homekit, minutes)
            finally:
                if trouble is not None:
                    trouble.cancel()
                if app.returncode is None:
                    app.terminate()
                print("app ended with", await app.wait(), flush=True)
        lines = Path(folder, "log").read_text().splitlines()
        bad = Counter(
            line.split(" ", 2)[2][:110]
            for line in lines
            if " ERROR " in line or " WARNING " in line or "Traceback" in line
        )
        for line, times in bad.most_common(15):
            print(times, "x", line)
    await fake.stop()


async def drop_streams(fake: FakeProtect) -> None:
    while True:
        await asyncio.sleep(random.uniform(20, 60))
        for session in list(fake.rtsp.sessions):
            await session.close()


async def soak(pid: int, temporary: Path, status: int, homekit: int, minutes: float) -> None:
    def page() -> str:
        with urllib.request.urlopen(f"http://127.0.0.1:{status}/", timeout=5) as answer:
            return str(answer.read().decode())

    async with asyncio.timeout(90):
        while True:
            try:
                text = await asyncio.to_thread(page)
                if text.count("low: h264") == 4:
                    break
            except OSError:
                pass
            await asyncio.sleep(0.5)
    pin = text.split('class="pin">')[1][:10]
    identity = await pair("127.0.0.1", homekit, pin)
    phones = [Controller(identity) for _ in range(VIEWERS)]
    for phone in phones:
        await phone.connect("127.0.0.1", homekit)
    rooms = [a for n, a in (await phones[0].accessories()).items() if n.startswith("Test")]
    viewers = [Viewer(phone, rooms, seed) for seed, phone in enumerate(phones)]
    end = time.monotonic() + minutes * 60
    rows, busiest = [], measure(pid, temporary)
    stop = asyncio.Event()

    async def watch_peak() -> None:
        while not stop.is_set():
            now = measure(pid, temporary)
            for key, value in now.items():
                busiest[key] = max(busiest[key], value)
            await asyncio.sleep(1)

    peak = asyncio.create_task(watch_peak())
    while time.monotonic() < end:
        round_end = min(end, time.monotonic() + 90)
        await asyncio.gather(*(v.run(round_end) for v in viewers))
        await idle(pid)
        rows.append(measure(pid, temporary))
        total: Counter[str] = sum((v.count for v in viewers), Counter())
        left = max(0.0, end - time.monotonic()) / 60
        print(f"{left:.0f} min left, idle: {_text(rows[-1])}; so far {_text(total)}", flush=True)
    stop.set()
    await peak
    print("first idle", _text(rows[0]))
    print("last idle ", _text(rows[-1]))
    print("peak      ", _text(busiest))
    for phone in phones:
        await phone.close()


def _text(values: dict[str, int]) -> str:
    return ", ".join(_pairs(values.items()))


def _pairs(items: Iterable[tuple[str, int]]) -> list[str]:
    return [f"{key} {value}" for key, value in items]


if __name__ == "__main__":
    asyncio.run(main(float(sys.argv[1]), "instant" in sys.argv[2:]))
