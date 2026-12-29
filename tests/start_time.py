"""Measures what INSTANT_START gains and costs, on four cameras like real ones.

Usage: uv run python tests/start_time.py [views per setting] [idle seconds]

The app runs twice as a process of its own, once with and once without the
setting. The cameras run all the time, so that views join between keyframes.
"""

from __future__ import annotations

import asyncio
import os
import random
import socket
import statistics
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path

from conftest import free_port, until
from controller import Accessory, Controller, pair
from fake_protect import API_KEY, FakeProtect
from fake_protect.media import Clip, make, still
from fake_protect.server import FakeCamera
from test_end_to_end import fetch

TICKS = os.sysconf("SC_CLK_TCK")
CLIPS = {
    "high": Clip("h264", 2688, 1512, fps=30, keyframe_s=4, kbps=10000),
    "medium": Clip("h264", 1280, 720, fps=30, keyframe_s=4, kbps=2000),
    "low": Clip("h264", 640, 360, fps=30, keyframe_s=4, kbps=500),
}


def family(pid: int) -> list[int]:
    """Return a process and all below it."""
    found = [pid]
    with suppress(OSError):
        for child in Path(f"/proc/{pid}/task/{pid}/children").read_text().split():
            found += family(int(child))
    return found


def cpu_seconds(pid: int) -> float:
    """Return the CPU time of the app and of the children that it had."""
    total = 0
    for member in family(pid):
        with suppress(OSError):
            values = Path(f"/proc/{member}/stat").read_text().rsplit(")", 1)[1].split()
            total += sum(map(int, values[11:15] if member == pid else values[11:13]))
    return total / TICKS


def memory_mb(pid: int) -> float:
    return sum(
        int(line.split()[1]) / 1024
        for member in family(pid)
        for line in Path(f"/proc/{member}/smaps_rollup").read_text().splitlines()
        if line.startswith("Pss:")
    )


class Subject:
    """The app with one setting, its console and a paired phone."""

    def __init__(self, folder: Path, media: Path, instant: bool) -> None:
        self.name = "on" if instant else "off"
        self.first: list[float] = []
        self.live: list[float] = []
        self._folder = folder / self.name
        self._folder.mkdir()
        cameras = [
            FakeCamera(f"66d025b301ebc903e800001{i}", f"Test {i}", "UVC G5", dict(CLIPS))
            for i in range(4)
        ]
        self.fake = FakeProtect(media, cameras)
        self._port, self._page = free_port(), free_port()

    async def start(self) -> None:
        await self.fake.start()
        self.fake.rtsp.broadcasts = {}
        settings = {
            "UNVR_HOST": self.fake.host,
            "UNVR_API_KEY": API_KEY,
            "UNVR_PORT": str(self.fake.port),
            "UNVR_STREAM_PORT": str(self.fake.stream_port),
            "UNVR_CERT_FINGERPRINT": self.fake.fingerprint,
            "HOMEKIT_ADDRESS": "127.0.0.1",
            "HOMEKIT_ADVERTISE": "false",
            "HOMEKIT_PORT": str(self._port),
            "HOME_HUBS": "192.0.2.99",
            "STATUS_HOST": "127.0.0.1",
            "STATUS_PORT": str(self._page),
            "DATA_PATH": str(self._folder),
            "INSTANT_START": "true" if self.name == "on" else "false",
        }
        with (self._folder / "log").open("w") as output:
            self.process = await asyncio.create_subprocess_exec(
                *(sys.executable, "-c", "from homekit_cameras.app import main; main()"),
                env={**os.environ, **settings},
                stdout=output,
                stderr=output,
            )
        log = self._folder / "log"
        await until(lambda: log.read_text().count("Test") >= 12, 90)
        pin = (await fetch(f"http://127.0.0.1:{self._page}/")).split('class="pin">')[1][:10]
        self.phone = Controller(await pair("127.0.0.1", self._port, pin))
        await self.phone.connect("127.0.0.1", self._port)
        found = await self.phone.accessories()
        self.cameras = [found[f"Test {i}"] for i in range(4)]

    def traffic(self) -> int:
        rtsp = self.fake.rtsp
        return rtsp.sent_bytes + sum(session.sent_bytes for session in rtsp.sessions)

    async def view(self, camera: Accessory) -> None:
        """Watch until the picture is live, and note how long that took."""
        loop = asyncio.get_running_loop()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 21)
            sock.bind(("127.0.0.1", 0))
            sock.setblocking(False)
            port = sock.getsockname()[1]
            began = loop.time()
            starting = asyncio.create_task(
                self.phone.start_live(
                    camera, address="127.0.0.1", video_port=port, audio_port=free_port()
                )
            )
            ends: list[float] = []
            async with asyncio.timeout(20):
                while len(ends) < 2:
                    packet = await loop.sock_recv(sock, 2048)
                    # The last packet of a picture has the marker bit.
                    if packet[1] & 0x7F == 99 and packet[1] & 0x80:
                        ends.append(loop.time() - began)
            self.first.append(ends[0])
            self.live.append(ends[1])
            await (await starting).stop()

    async def stop(self) -> None:
        await self.phone.close()
        members = family(self.process.pid)
        self.process.terminate()
        await self.process.wait()
        assert not [p for p in members if Path(f"/proc/{p}").exists()], "something runs on"
        await self.fake.stop()


async def main(views: int, idle: float) -> None:
    media = Path(os.environ.get("TEST_MEDIA_DIR") or tempfile.mkdtemp())
    with ThreadPoolExecutor(3) as pool:
        list(pool.map(lambda clip: make(clip, media), CLIPS.values()))
    still(media, 640, 360)
    with tempfile.TemporaryDirectory() as folder:
        subjects = [Subject(Path(folder), media, instant) for instant in (False, True)]
        try:
            await asyncio.gather(*(s.start() for s in subjects))
            await asyncio.sleep(6)
            before = [(cpu_seconds(s.process.pid), s.traffic()) for s in subjects]
            await asyncio.sleep(idle)
            for s, (cpu, traffic) in zip(subjects, before, strict=True):
                print(
                    f"{s.name:>3} idle: {(cpu_seconds(s.process.pid) - cpu) / idle:.1%} of a core, "
                    f"{memory_mb(s.process.pid):4.0f} MB, "
                    f"{(s.traffic() - traffic) * 8 / idle / 1e6:5.1f} Mbit/s, "
                    f"{len(family(s.process.pid)) - 1} ffmpeg"
                )
            for number in range(views):
                for s in subjects:
                    # Any moment between two keyframes is as likely as another.
                    await asyncio.sleep(random.uniform(0.3, 0.3 + CLIPS["high"].keyframe_s))
                    await s.view(s.cameras[number % 4])
            for s in subjects:
                for what, times in (("first picture", s.first), ("live picture", s.live)):
                    print(
                        f"{s.name:>3} {what}: mean {statistics.mean(times):.2f} s, "
                        f"median {statistics.median(times):.2f} s, "
                        f"from {min(times):.2f} to {max(times):.2f} s ({len(times)} views)"
                    )
            print("load of the computer:", os.getloadavg()[0], "on", os.cpu_count(), "threads")
        except BaseException:
            for s in subjects:
                print((Path(folder) / s.name / "log").read_text()[-3000:])
            raise
        finally:
            await asyncio.gather(*(s.stop() for s in subjects), return_exceptions=True)


if __name__ == "__main__":
    arguments = [int(a) for a in sys.argv[1:]]
    asyncio.run(main(*(arguments + [12, 20][len(arguments) :])))
