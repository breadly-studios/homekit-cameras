"""Starts everything and connects the parts."""

from __future__ import annotations

import asyncio
import contextlib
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
from .lights import percent_of
from .protect import Camera
from .registry import FIRST_LIGHT_AID, Known, Registry
from .relay import RtspRelay
from .statefile import StateError
from .status import CameraRow, LightRow, Status, StatusServer
from .talk import Talk
from .tls import Trust
from .video import MAX_SCALING, CameraVideo

log = logging.getLogger(__name__)
NETWORK_ERRORS = (errno.EADDRINUSE, errno.EADDRNOTAVAIL, errno.ENETUNREACH)
PROBE_RETRY = 15.0
PROBE_RETRY_MAX = 300.0
PROBE_CHECK = 300.0
# The server's address may be away for a moment, so look more than once.
ADDRESS_CHECK = 20.0
ADDRESS_CHECKS = 3


class AddressGone(Exception):
    """The address that Apple Home was told is not the server's any more."""


def is_local(address: str) -> bool:
    """Whether this machine has the address."""
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.bind((address, 0))
    except OSError as err:
        # Anything else, like too many open files, says nothing about the address.
        return err.errno != errno.EADDRNOTAVAIL
    return True


class App:
    """The running program."""

    def __init__(self, config: Config) -> None:
        self._config = config
        self._version = version.describe(os.environ)
        self._changed = asyncio.Event()
        self._probe_wanted = asyncio.Event()
        # The cameras that came back, or have other streams than before.
        self._news: set[str] = set()
        self._removed: list[str] = []
        self._removed_lights: list[str] = []
        self._registry = Registry(config.data_path / "cameras.json")
        # In a file of its own, so that an older version can still take over.
        self._lights: Registry | None = None
        self._lights_trouble: str | None = None
        if config.lights:
            try:
                self._lights = Registry(config.data_path / "lights.json", FIRST_LIGHT_AID)
            except StateError as err:
                # The cameras go on. Starting with an empty list would give the
                # numbers of the lights to others.
                self._lights_trouble = str(err)
                log.error("Going on without lights: %s", err)
        self._hub = Hub(
            config,
            Listener(
                cameras_changed=self._changed.set,
                camera_removed=self._removed.append,
                motion_changed=self._motion_changed,
                rang=self._rang,
                lights_changed=self._changed.set,
                light_removed=self._removed_lights.append,
            ),
            [k for k, v in self._registry.known.items() if v.present],
            [k for k, v in self._lights.known.items() if v.present] if self._lights else (),
        )
        self._relay = RtspRelay(
            Trust(
                config.unvr_host,
                config.unvr_stream_port,
                config.stream_cert_fingerprint,
                "UNVR_STREAM_CERT_FINGERPRINT",
            )
        )
        # Pictures that are scaled at the same time, for all cameras together.
        self._scaling = asyncio.Semaphore(MAX_SCALING)
        self._homekit = HomeKit(config, config.data_path / "homekit.state")
        if self._homekit.is_new and self._registry.known:
            log.warning(
                "There are known cameras but no stored pairing, so this is a new bridge for"
                " Apple Home. If that is a surprise, restore homekit.state from a backup"
            )
        self._videos: dict[str, CameraVideo] = {}
        self._talks: dict[str, Talk] = {}
        self._status = StatusServer(self._collect, self._healthy)
        self._core: list[asyncio.Task[None]] = []

    async def run(self, stop: asyncio.Event) -> None:
        """Run until ``stop`` is set or a part fails for good."""
        config = self._config
        log.info("homekit-cameras %s", self._version)
        await self._relay.start()
        try:
            for camera_id, known in list(self._registry.known.items()):
                if not known.present:
                    continue
                if config.excludes(camera_id, known.name):
                    self._registry.forget(camera_id)
                    continue
                if config.is_doorbell(camera_id, known.name):
                    self._registry.remember(camera_id, known.name, known.model, known.mac, True)
                await self._offer(camera_id)
            for light_id, known in self._lights.known.items() if self._lights else ():
                if known.present and not config.excludes(light_id, known.name):
                    self._offer_light(light_id, known)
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
        known = self._registry.known[camera_id]
        video = CameraVideo(
            camera_id, known.name, self._hub, self._relay, self._config, self._scaling
        )
        self._videos[camera_id] = video
        await self._homekit.add(camera_id, known, video)
        self._offer_talk(camera_id)
        return video

    def _offer_talk(self, camera_id: str) -> None:
        """Offer the speaker of a camera, also one that is only found later."""
        speaker = self._registry.known[camera_id].speaker
        if self._config.talk and speaker and camera_id not in self._talks:
            video = self._videos[camera_id]
            talk = Talk(lambda: video.name, lambda: self._hub.talk(camera_id))
            self._talks[camera_id] = talk
            self._homekit.offer_talk(camera_id, talk)

    def _offer_light(self, light_id: str, known: Known) -> None:
        async def write(on: bool | None, level: int | None) -> None:
            await self._hub.set_light(light_id, on, level)

        self._homekit.add_light(light_id, known, write)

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
                self._talks.pop(camera_id, None)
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
                if self._registry.known[camera_id].doorbell:
                    self._homekit.offer_doorbell(camera_id)
                self._offer_talk(camera_id)
            if self._lights is not None:
                await self._follow_lights(self._lights)
            # Other news, like that of a light, are no reason to ask for a
            # broken stream again.
            if news := {k for k, video in self._videos.items() if video.follow()}:
                self._news |= news
                self._probe_wanted.set()

    async def _follow_lights(self, registry: Registry) -> None:
        while self._removed_lights:
            light_id = self._removed_lights.pop()
            try:
                await asyncio.to_thread(registry.forget, light_id)
            except OSError as err:
                log.error("Cannot store that a light is gone: %s", err)
            self._homekit.remove_light(light_id)
        lights = self._hub.lights
        for light_id, light in lights.items():
            facts = light.id, light.name, light.model, light.mac
            try:
                known = await asyncio.to_thread(
                    registry.remember, *facts, dimmable=light.level is not None
                )
            except OSError as err:
                log.error("%s: cannot store the light: %s", light.name, err)
                continue
            if light_id not in self._homekit.lights:
                self._offer_light(light_id, known)
        # Look again: they may have changed while the disk was busy.
        lights = self._hub.lights
        for light_id, accessory in self._homekit.lights.items():
            if (now := lights.get(light_id)) is not None:
                accessory.show(now, reachable=self._hub.connected)
            else:
                accessory.gone()

    def _remember(self, camera: Camera) -> None:
        doorbell = camera.looks_like_doorbell or self._config.is_doorbell(camera.id, camera.name)
        self._registry.remember(
            camera.id, camera.name, camera.model, camera.mac, doorbell, camera.has_speaker
        )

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
        clock = asyncio.get_running_loop().time
        # A stream that could not be read is tried again, less and less often:
        # the time of the next try, and the pause after that.
        waiting: dict[str, tuple[float, float]] = {}
        while True:
            self._probe_wanted.clear()
            for camera_id, video in list(self._videos.items()):
                if camera_id in self._news:
                    self._news.discard(camera_id)
                    waiting.pop(camera_id, None)
                due, pause = waiting.pop(camera_id, (0.0, PROBE_RETRY))
                if clock() >= due:
                    try:
                        await video.probe()
                    except Exception:
                        log.exception("%s: cannot look at the streams", video.name)
                    if video.probed:
                        continue
                    due, pause = clock() + pause, min(pause * 2, PROBE_RETRY_MAX)
                waiting[camera_id] = due, pause
            waiting = {k: v for k, v in waiting.items() if k in self._videos}
            wait = min([PROBE_CHECK, *(due - clock() for due, _ in waiting.values())])
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(max(wait, 0)):
                    await self._probe_wanted.wait()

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
            pairing_unsaved=homekit.unsaved,
        )
        if not homekit.paired:
            status.pin, status.uri = homekit.pin, homekit.uri
        for camera_id, video in self._videos.items():
            status.cameras.append(self._row(camera_id, video))
        status.lights_error = self._lights_trouble or self._hub.lights_error
        status.lights_offered = self._config.lights
        for light in self._hub.lights.values():
            status.lights.append(
                LightRow(
                    name=light.name,
                    model=light.model,
                    connected=self._hub.connected and light.connected,
                    on=light.on,
                    brightness=None if light.level is None else percent_of(light.level),
                )
            )
        return status

    def _row(self, camera_id: str, video: CameraVideo) -> CameraRow:
        known = self._registry.known[camera_id]
        state = self._hub.states.get(camera_id)
        recording = "Off" if self._config.recording else "Not used"
        if video.buffer.running:
            recording = "Ready" if video.buffer.filled else "Starting"
        talk = self._talks.get(camera_id)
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
            or video.buffer.last_error
            or (talk.last_error if talk else None),
            last_snapshot=video.last_snapshot,
            snapshot_after_view=video.snapshot_after_view,
            talk="No speaker"
            if not known.speaker
            else "Off"
            if talk is None
            else "Talking"
            if talk.talking
            else "Ready",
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
