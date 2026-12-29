from __future__ import annotations

import asyncio
import contextlib
import os
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, fields, replace
from pathlib import Path

import pytest
from fake_protect import API_KEY, FakeProtect
from fake_protect.media import make
from fake_protect.server import default_cameras

from homekit_cameras.app import App
from homekit_cameras.config import Config

FIELDS = {field.name for field in fields(Config)}


@pytest.fixture(scope="session")
def media_folder(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Encode the clips before the tests, so nothing waits for them later."""
    folder = Path(os.environ.get("TEST_MEDIA_DIR") or tmp_path_factory.mktemp("media"))
    folder.mkdir(parents=True, exist_ok=True)
    clips = {clip for camera in default_cameras() for clip in camera.clips.values()}
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda clip: make(clip, folder), clips))
    return folder


def free_port(kind: socket.SocketKind = socket.SOCK_STREAM) -> int:
    with socket.socket(socket.AF_INET, kind) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def patience() -> float:
    """Return by how much to stretch time limits: 1, or more if others keep the CPU busy."""
    return max(1.0, os.getloadavg()[0] / (os.cpu_count() or 1))


async def until(check: Callable[[], object], timeout: float = 20.0) -> None:
    """Wait until something is true."""
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.05)


@dataclass
class Running:
    app: App
    fake: FakeProtect
    config: Config


def make_config(fake: FakeProtect, data: Path, *, recording: bool = False) -> Config:
    config = Config(
        unvr_host=fake.host,
        api_key=API_KEY,
        unvr_port=fake.port,
        unvr_stream_port=fake.stream_port,
        cert_fingerprint=fake.fingerprint,
        stream_cert_fingerprint=fake.fingerprint,
        homekit_port=free_port(),
        homekit_address="127.0.0.1",
        advertise=False,
        status_host="127.0.0.1",
        status_port=free_port(),
        data_path=data,
    )
    # Versions from before this setting always offered recording.
    if "recording" not in FIELDS:
        return config
    # A known home hub, so that other addresses count as phones at home.
    return replace(config, recording=recording, home_hubs=frozenset({"192.0.2.99"}))


@contextlib.asynccontextmanager
async def running(fake: FakeProtect, config: Config) -> AsyncIterator[Running]:
    app = App(config)
    stop = asyncio.Event()
    task = asyncio.create_task(app.run(stop))
    try:
        yield Running(app, fake, config)
    finally:
        stop.set()
        await task


def run[T](main: Callable[[], Awaitable[T]], timeout: float = 120.0) -> T:
    """Run an async test."""

    async def limited() -> T:
        async with asyncio.timeout(timeout):
            return await main()

    return asyncio.run(limited())
