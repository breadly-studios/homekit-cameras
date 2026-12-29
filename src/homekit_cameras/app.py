"""Starts everything and connects the parts."""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import signal
import socket
import sys

from . import datafolder, memory, version
from .config import Config, ConfigError
from .homekit import HomeKit
from .hub import NOT_LISTED, Hub, Listener
from .protect import Camera
from .registry import Registry
from .relay import RtspRelay
from .statefile import StateError
from .status import CameraRow, Status, StatusServer
from .tls import Trust
from .video import CameraVideo

log = logging.getLogger(__name__)
NETWORK_ERRORS = (errno.EADDRINUSE, errno.EADDRNOTAVAIL, errno.ENETUNREACH)
PROBE_RETRY = 15.0
PROBE_RETRY_MAX = 900.0
PROBE_CHECK = 300.0
# The server's address may be away for a moment, so look more than once.
ADDRESS_CHECK = 20.0
ADDRESS_CHECKS = 3


class AddressGone(Exception):
    """The address that Apple Home was told is not the server's any more."""


def is_local(address: str) -> bool:
    """Whether this machine has the address."""
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        try:
            sock.bind((address, 0))
        except OSError as err:
            return err.errno != errno.EADDRNOTAVAIL
    return True


class App:
    """The running program."""

    def __init__(self, config: Config) -> None:
        self._config = config
        self._version = version.describe(os.environ)
        self._changed = asyncio.Event()
        self._probe_wanted = asyncio.Event()
        self._removed: list[str] = []
        self._registry = Registry(config.data_path / "cameras.json")
        self._hub = Hub(
            config,
            Listener(
                cameras_changed=self._changed.set,
                camera_removed=self._removed.append,
                motion_changed=self._motion_changed,
                rang=self._rang,
            ),
            [k for k, v in self._registry.cameras.items() if v.present],
        )
        self._relay = RtspRelay(
            Trust(
                config.unvr_host,
                config.unvr_stream_port,
                config.stream_cert_fingerprint,
                "UNVR_STREAM_CERT_FINGERPRINT",
            )
        )
        self._homekit = HomeKit(config, config.data_path / "homekit.state")
        if self._homekit.is_new and self._registry.cameras:
            log.warning(
                "There are known cameras but no stored pairing, so this is a new bridge for"
                " Apple Home. If that is a surprise, restore homekit.state from a backup"
            )
        self._videos: dict[str, CameraVideo] = {}
        self._status = StatusServer(self._collect, self._healthy)
        self._core: list[asyncio.Task[None]] = []

    async def run(self, stop: asyncio.Event) -> None:
        """Run until ``stop`` is set or a part fails for good."""
        config = self._config
        log.info("homekit-cameras %s", self._version)
        await self._relay.start()
        try:
            for camera_id, known in list(self._registry.cameras.items()):
                if not known.present:
                    continue
                if config.excludes(camera_id, known.name):
                    self._registry.forget(camera_id)
                    continue
                if config.is_doorbell(camera_id, known.name):
                    self._registry.remember(camera_id, known.name, known.model, known.mac, True)
                await self._offer(camera_id)
            await self._homekit.start()
            await self._status.start(config.status_host, config.status_port)
            log.info("Status page on port %d", config.status_port)
            self._core = [
                asyncio.create_task(self._hub.run()),
                asyncio.create_task(self._follow_cameras()),
                asyncio.create_task(self._probe_streams()),
                asyncio.create_task(self._watch_address()),
                asyncio.create_task(memory.keep_small()),
            ]
            stopping = asyncio.create_task(stop.wait())
            done, _ = await asyncio.wait(
                {*self._core, stopping}, return_when=asyncio.FIRST_COMPLETED
            )
            stopping.cancel()
            for task in done:
                task.result()
        finally:
            for task in self._core:
                task.cancel()
            await asyncio.gather(*self._core, return_exceptions=True)
            await self._status.close()
            await self._homekit.stop()
            for video in self._videos.values():
                await video.close()
            await self._relay.close()

    async def _offer(self, camera_id: str) -> CameraVideo:
        known = self._registry.cameras[camera_id]
        video = CameraVideo(camera_id, known.name, self._hub, self._relay, self._config)
        self._videos[camera_id] = video
        await self._homekit.add(camera_id, known, video)
        return video

    async def _follow_cameras(self) -> None:
        """Bring Apple Home up to date whenever the hub reports a change."""
        while True:
            await self._changed.wait()
            self._changed.clear()
            await asyncio.to_thread(self._homekit.keep_copy)
            while self._removed:
                camera_id = self._removed.pop()
                try:
                    await asyncio.to_thread(self._registry.forget, camera_id)
                except OSError as err:
                    log.error("Cannot store that a camera is gone: %s", err)
                await self._homekit.remove(camera_id)
                if (video := self._videos.pop(camera_id, None)) is not None:
                    await video.close()
            for camera_id, state in list(self._hub.states.items()):
                try:
                    await asyncio.to_thread(self._remember, state.camera)
                except OSError as err:
                    # Known cameras go on. The next list from the console tries again.
                    log.error("%s: cannot store the camera: %s", state.camera.name, err)
                    continue
                if camera_id not in self._videos:
                    await self._offer(camera_id)
            self._probe_wanted.set()

    def _remember(self, camera: Camera) -> None:
        doorbell = camera.looks_like_doorbell or self._config.is_doorbell(camera.id, camera.name)
        self._registry.remember(camera.id, camera.name, camera.model, camera.mac, doorbell)

    async def _watch_address(self) -> None:
        """End the app when the server gets another address.

        Apple Home finds the bridge at the address from the start, so only a new
        start helps. Docker does that by itself.
        """
        gone = 0
        while gone < ADDRESS_CHECKS:
            await asyncio.sleep(ADDRESS_CHECK)
            gone = 0 if is_local(self._homekit.host) else gone + 1
        raise AddressGone(f"This server no longer has the address {self._homekit.host}")

    async def _probe_streams(self) -> None:
        """Look at new streams, one camera at a time to spare the console."""
        retry = PROBE_RETRY
        while True:
            # A stream that could not be read is tried again, less and less often.
            complete = all(video.probed for video in self._videos.values())
            try:
                async with asyncio.timeout(PROBE_CHECK if complete else retry):
                    await self._probe_wanted.wait()
                retry = PROBE_RETRY
            except TimeoutError:
                retry = PROBE_RETRY if complete else min(retry * 2, PROBE_RETRY_MAX)
            self._probe_wanted.clear()
            for video in list(self._videos.values()):
                try:
                    await video.probe()
                except Exception:
                    log.exception("%s: cannot look at the streams", video.name)

    def _motion_changed(self, camera_id: str, active: bool) -> None:
        if active and (video := self._videos.get(camera_id)) is not None:
            video.forget_snapshots()
        if (accessory := self._homekit.accessories.get(camera_id)) is not None:
            accessory.set_motion_detected(active)

    def _rang(self, camera_id: str) -> None:
        if (video := self._videos.get(camera_id)) is not None:
            video.forget_snapshots()
        if (accessory := self._homekit.accessories.get(camera_id)) is not None:
            accessory.ring()

    def _healthy(self) -> bool:
        return bool(self._core) and not any(task.done() for task in self._core)

    def _collect(self) -> Status:
        homekit = self._homekit
        status = Status(
            version=self._hub.version,
            console_connected=self._hub.connected,
            console_error=self._hub.last_error,
            homekit_address=homekit.address,
            paired=homekit.paired,
            home_hub_known=homekit.home_hubs > 0,
            app_version=self._version,
        )
        if not homekit.paired:
            status.pin, status.uri = homekit.pin, homekit.uri
        for camera_id, video in self._videos.items():
            status.cameras.append(self._row(camera_id, video))
        return status

    def _row(self, camera_id: str, video: CameraVideo) -> CameraRow:
        known = self._registry.cameras[camera_id]
        state = self._hub.states.get(camera_id)
        recording = "Off" if self._config.recording else "Not used"
        if video.buffer.running:
            recording = "Ready" if video.buffer.filled else "Starting"
        return CameraRow(
            name=known.name,
            model=known.model,
            connected=self._hub.connected and state is not None and state.camera.connected,
            streams=[
                f"{quality}: {info.codec} {info.width}x{info.height}"
                for quality, info in video.streams.items()
            ],
            motion=state is not None and state.motion,
            live_views=video.live_views,
            recording=recording,
            last_view=video.last_view,
            notice=video.notice,
            error=(state.error if state else NOT_LISTED if self._hub.connected else None)
            or video.last_error
            or video.buffer.last_error,
            last_snapshot=video.last_snapshot,
            snapshot_after_view=video.snapshot_after_view,
        )


async def _main(config: Config) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(name, stop.set)
    await App(config).run(stop)


def main() -> None:
    """Entry point of the ``homekit-cameras`` command."""
    try:
        config = Config.from_env(os.environ)
    except ConfigError as err:
        sys.exit(f"Configuration: {err}")
    logging.basicConfig(level=config.log_level, format="%(asctime)s %(levelname)s %(message)s")
    # These log request details at levels that are too chatty here. HAP-python
    # would also log stream keys at DEBUG.
    for name in ("httpx", "httpcore", "pyhap", "zeroconf"):
        logging.getLogger(name).setLevel(max(logging.INFO, logging.getLogger().level))
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if config.homekit_address is not None and not is_local(config.homekit_address):
        sys.exit(
            f"Configuration: HOMEKIT_ADDRESS is {config.homekit_address}, but this server does"
            " not have that address. Set it to one of the server's own, or leave it empty"
        )
    if trouble := datafolder.problem(config.data_path, os.environ):
        sys.exit(trouble)
    try:
        asyncio.run(_main(config))
    except (StateError, AddressGone) as err:
        sys.exit(str(err))
    except OSError as err:
        if err.errno not in NETWORK_ERRORS:
            raise
        sys.exit(f"Network: {err}. Check HOMEKIT_ADDRESS, HOMEKIT_PORT and STATUS_PORT")
