"""Keeps the connection to the console and knows its cameras and events."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass, field, replace

from .config import Config
from .protect import (
    Camera,
    Light,
    Message,
    ProtectAuthError,
    ProtectClient,
    ProtectError,
    TalkSession,
)
from .tls import CertificateError, Trust
from .websocket import WebSocketError

log = logging.getLogger(__name__)

REFRESH_INTERVAL = 300.0
ERROR_REFRESH = 30.0
# A new connection costs the events of a few seconds, like a ring at the door.
# So one is only made after the camera list has failed this often in a row.
LIST_FAILURES = 3
MAX_RETRY_DELAY = 30.0
# If the end of a motion event gets lost, end it after this many seconds.
MOTION_TIMEOUT = 300.0
# Apple Home forgets a camera once a working console has not listed it for this
# long. Its room and automations are lost then, so do not hurry.
FORGET_AFTER = 24 * 3600.0

# The console takes a moment to switch a light.
LIGHT_CHECK = 3.0
LIGHT_TIMEOUT = 5.0

NOT_LISTED = "The console does not list this camera"

MOTION_EVENTS = frozenset({"motion", "smartDetectZone", "smartDetectLine", "smartDetectLoiterZone"})
RING_EVENT = "ring"


@dataclass
class CameraState:
    """A camera with everything known about it at the moment."""

    camera: Camera
    streams: dict[str, str] = field(default_factory=dict)
    error: str | None = None
    motion: bool = False
    # Active motion events with the time they are given up.
    events: dict[str, float] = field(default_factory=dict)


@dataclass
class Listener:
    """What the hub calls when something changes."""

    cameras_changed: Callable[[], None] = lambda: None
    camera_removed: Callable[[str], None] = lambda camera_id: None
    motion_changed: Callable[[str, bool], None] = lambda camera_id, active: None
    rang: Callable[[str], None] = lambda camera_id: None
    lights_changed: Callable[[], None] = lambda: None
    light_removed: Callable[[str], None] = lambda light_id: None


class Hub:
    """Runs until cancelled and reconnects on its own."""

    def __init__(
        self,
        config: Config,
        listener: Listener,
        known: Iterable[str] = (),
        known_lights: Iterable[str] = (),
    ) -> None:
        """``known`` and ``known_lights`` have what Apple Home was offered before."""
        self._config = config
        self._listener = listener
        self._trust = Trust(
            config.unvr_host, config.unvr_port, config.cert_fingerprint, "UNVR_CERT_FINGERPRINT"
        )
        self._client: ProtectClient | None = None
        self.states: dict[str, CameraState] = {}
        # How long each camera has been missing, in seconds of working console.
        self._missing = dict.fromkeys(known, 0.0)
        self._last_list: float | None = None
        # Lights that are devices of their own. Those of cameras are in the states.
        self._lights: dict[str, Light] = {}
        self._missing_lights = dict.fromkeys(known_lights, 0.0)
        self._last_lights: float | None = None
        self._look_at_lights = asyncio.Event()
        # Counts what was heard of them, to notice a list that is older than that.
        self._light_news = 0
        # Whether the lights in cameras may be shown wrong until they are read again.
        self._doubt_cameras = False
        self.lights_error: str | None = None
        self.connected = False
        self.version: str | None = None
        self.last_error: str | None = None
        self.connected_since: float | None = None

    async def run(self) -> None:
        delay = 1.0
        while True:
            try:
                await self._session()
            except* (ProtectError, CertificateError, WebSocketError, OSError) as group:
                self.last_error = "; ".join(sorted({str(e) for e in _leaves(group)}))
            except* Exception as group:
                # Unexpected data must not take HomeKit down as well.
                self.last_error = f"Unexpected: {type(next(iter(_leaves(group)))).__name__}"
                log.error("The console connection failed", exc_info=group)
            if self.connected:
                delay = 1.0
            self._disconnected()
            log.warning("Console: %s. Next try in %.0f s", self.last_error, delay)
            # Spread the retries, so several clients do not come back at once.
            await asyncio.sleep(delay * random.uniform(0.8, 1.2))  # noqa: S311
            delay = min(delay * 2, MAX_RETRY_DELAY)

    async def _session(self) -> None:
        config = self._config
        async with (
            ProtectClient(
                config.unvr_host, config.unvr_port, config.api_key, self._trust
            ) as client,
            # Subscribe before listing, so that no change falls in between.
            client.subscribe("events") as events,
            client.subscribe("devices") as devices,
        ):
            self.version = await client.version()
            self._client = client
            await self._refresh(client)
            self.connected = True
            self.connected_since = time.time()
            self.last_error = None
            log.info("Connected to Protect %s, %d cameras", self.version, len(self.states))
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(self._read(events, self._event))
                tasks.create_task(self._read(devices, self._device))
                tasks.create_task(self._refresh_regularly(client))
                tasks.create_task(self._expire_motion())
                tasks.create_task(self._follow_lights(client))

    def _disconnected(self) -> None:
        self.connected = False
        self.connected_since = None
        self._client = None
        self._last_list = self._last_lights = None
        for camera_id, state in self.states.items():
            state.events.clear()
            self._update_motion(camera_id, state)
        self._listener.cameras_changed()

    async def _read(
        self, messages: AsyncIterator[Message], handle: Callable[[Message], None]
    ) -> None:
        async for message in messages:
            handle(message)

    async def _refresh_regularly(self, client: ProtectClient) -> None:
        failures = 0
        while True:
            # Cameras without a stream are asked again sooner, and so is a list that failed.
            broken = any(s.error and s.error != NOT_LISTED for s in self.states.values())
            soon = failures > 0 or broken
            await asyncio.sleep(min(ERROR_REFRESH, REFRESH_INTERVAL) if soon else REFRESH_INTERVAL)
            try:
                await self._refresh(client)
                failures = 0
            except ProtectAuthError:
                raise
            except ProtectError as err:
                failures += 1
                if failures >= LIST_FAILURES:
                    raise
                # Time without a list does not count as missing.
                self._last_list = None
                log.warning("Cannot list the cameras, trying again: %s", err)

    async def _refresh(self, client: ProtectClient) -> None:
        news = self._light_news
        cameras = {c.id: c for c in await client.cameras() if self._wanted(c)}
        outdated = news != self._light_news
        if outdated:
            self._doubt_cameras = True
            self._look_at_lights.set()
        for camera_id, camera in cameras.items():
            state = self.states.setdefault(camera_id, CameraState(camera))
            if outdated and None not in (camera.flood_light, state.camera.flood_light):
                camera = replace(camera, flood_light=state.camera.flood_light)
            state.camera = camera
            self._missing[camera_id] = 0.0
        now = asyncio.get_running_loop().time()
        elapsed = now - self._last_list if self._last_list is not None else 0.0
        self._last_list = now
        # An empty list is a fault of the console, so it does not count.
        for camera_id in self._missing.keys() - cameras.keys() if cameras else ():
            self._missing[camera_id] += elapsed
            if camera_id in self.states:
                self.states[camera_id].error = NOT_LISTED
            if self._missing[camera_id] >= FORGET_AFTER:
                del self._missing[camera_id]
                self.states.pop(camera_id, None)
                self._listener.camera_removed(camera_id)
        for camera_id in cameras:
            await self._find_streams(client, self.states[camera_id])
        self._listener.cameras_changed()

    def _wanted(self, device: Camera | Light) -> bool:
        return not self._config.excludes(device.id, device.name)

    @property
    def lights(self) -> dict[str, Light]:
        """All flood lights by id. One in a camera has the id of the camera."""
        lights = dict(self._lights)
        for camera_id, state in self.states.items():
            light = Light.of_camera(state.camera)
            if light is not None and self._wanted(light):
                gone = state.error == NOT_LISTED
                lights[camera_id] = replace(light, state="DISCONNECTED") if gone else light
        return lights

    async def _follow_lights(self, client: ProtectClient) -> None:
        """List the lights now and then. Trouble with them never disturbs the cameras.

        Without the setting one look is enough, for the status page.
        """
        while True:
            self._look_at_lights.clear()
            try:
                if self._doubt_cameras:
                    await self._read_camera_lights(client)
                news = self._light_news
                lights = [x for x in await client.lights() if self._wanted(x)]
                if news == self._light_news:
                    self._note_lights(lights)
                else:
                    self._look_at_lights.set()
                self.lights_error = None
            except ProtectError as err:
                self._lights_failed(str(err))
            except Exception as err:
                self._lights_failed(f"Unexpected: {type(err).__name__}")
            self._listener.lights_changed()
            if not self._config.lights:
                return
            wait = REFRESH_INTERVAL if self.lights_error is None else ERROR_REFRESH
            try:
                async with asyncio.timeout(wait):
                    await self._look_at_lights.wait()
            except TimeoutError:
                continue
            # Look only once nothing has changed for a moment.
            while self._look_at_lights.is_set():
                self._look_at_lights.clear()
                await asyncio.sleep(LIGHT_CHECK)

    async def _read_camera_lights(self, client: ProtectClient) -> None:
        """Ask what became of a change to the light in a camera."""
        news = self._light_news
        cameras = await client.cameras()
        if news != self._light_news:
            self._look_at_lights.set()
            return
        self._doubt_cameras = False
        for camera in cameras:
            state = self.states.get(camera.id)
            if state is not None and camera.flood_light is not None:
                state.camera = replace(state.camera, flood_light=camera.flood_light)

    def _lights_failed(self, reason: str) -> None:
        # Time without a list does not count as missing.
        self._last_lights = None
        if self.lights_error != reason:
            log.warning("Cannot list the lights: %s", reason)
        self.lights_error = reason

    def _note_lights(self, listed: list[Light]) -> None:
        now = asyncio.get_running_loop().time()
        elapsed = now - self._last_lights if self._last_lights is not None else 0.0
        self._last_lights = now
        for light in listed:
            self._lights[light.id] = light
        there = {light.id for light in listed} | {
            light_id
            for light_id in self.lights.keys() & self.states.keys()
            if self.states[light_id].error != NOT_LISTED
        }
        self._missing_lights |= dict.fromkeys(there, 0.0)
        for light_id in self._missing_lights.keys() - there:
            if (gone := self._lights.get(light_id)) is not None:
                self._lights[light_id] = replace(gone, state="DISCONNECTED")
            self._missing_lights[light_id] += elapsed
            if self._missing_lights[light_id] >= FORGET_AFTER:
                del self._missing_lights[light_id]
                self._lights.pop(light_id, None)
                self._listener.light_removed(light_id)

    async def _find_streams(self, client: ProtectClient, state: CameraState) -> None:
        """Read the stream URLs and turn on the ones that are missing."""
        camera = state.camera
        try:
            streams = await client.streams(camera.id)
        except ProtectError as err:
            state.error = str(err)
            return
        refused = None
        try:
            missing = [q for q in self._config.qualities if q not in streams]
            if missing and self._config.create_streams and camera.connected:
                log.info("%s: turning on RTSPS for %s", camera.name, ", ".join(missing))
                streams |= await client.create_streams(camera.id, missing)
        except ProtectError as err:
            # The streams that are on already still work.
            refused = str(err)
            log.warning("%s: %s", camera.name, refused)
        state.streams = {q: u for q, u in streams.items() if q in self._config.qualities}
        if not camera.connected:
            state.error = f"The camera is {camera.state.lower()}"
        elif not state.streams:
            state.error = refused or "RTSPS is turned off for this camera"
        else:
            state.error = None

    def _device(self, message: Message) -> None:
        item = message.item
        if item.get("modelKey") == "light":
            self._light(message)
            return
        if item.get("modelKey") != "camera" or message.action != "update":
            return
        # Bulk updates have a list of ids.
        ids = item.get("ids") or item.get("id") or []
        for camera_id in [ids] if isinstance(ids, str) else ids:
            state = self.states.get(str(camera_id))
            if state is None:
                continue
            before = state.camera.flood_light
            state.camera = state.camera.updated(item)
            if state.camera.flood_light != before:
                self._light_news += 1
            if not state.camera.connected:
                state.error = f"The camera is {state.camera.state.lower()}"
            elif state.streams:
                state.error = None
        self._listener.cameras_changed()

    def _light(self, message: Message) -> None:
        if message.action != "update":
            self._look_at_lights.set()
            return
        ids = message.item.get("ids") or message.item.get("id") or []
        for light_id in [ids] if isinstance(ids, str) else ids:
            light = self._lights.get(str(light_id))
            if light is not None and (new := light.updated(message.item)) != light:
                self._lights[light.id] = new
                self._light_news += 1
                self._listener.lights_changed()

    def _event(self, message: Message) -> None:
        item = message.item
        camera_id = str(item.get("device"))
        state = self.states.get(camera_id)
        if state is None or item.get("modelKey") != "event":
            return
        kind = item.get("type")
        if kind == RING_EVENT and message.action == "add":
            log.info("%s: doorbell", state.camera.name)
            self._listener.rang(camera_id)
        elif kind in MOTION_EVENTS:
            event_id = str(item.get("id"))
            if item.get("end") or message.action == "remove":
                state.events.pop(event_id, None)
            else:
                loop = asyncio.get_running_loop()
                state.events[event_id] = loop.time() + MOTION_TIMEOUT
            self._update_motion(camera_id, state)

    async def _expire_motion(self) -> None:
        while True:
            await asyncio.sleep(5)
            now = asyncio.get_running_loop().time()
            for camera_id, state in self.states.items():
                state.events = {k: v for k, v in state.events.items() if v > now}
                self._update_motion(camera_id, state)

    def _update_motion(self, camera_id: str, state: CameraState) -> None:
        active = bool(state.events)
        if active != state.motion:
            state.motion = active
            log.debug("%s: motion %s", state.camera.name, active)
            self._listener.motion_changed(camera_id, active)

    async def snapshot(self, camera_id: str, *, high_quality: bool) -> bytes:
        state = self.states.get(camera_id)
        if self._client is None or state is None or not state.camera.connected:
            raise ProtectError("The camera is not connected")
        return await self._client.snapshot(camera_id, high_quality=high_quality)

    async def talk(self, camera_id: str) -> TalkSession:
        """Ask for the speaker of a camera."""
        state = self.states.get(camera_id)
        if self._client is None or state is None or not state.camera.connected:
            raise ProtectError("The camera is not connected")
        return await self._client.talk(camera_id)

    async def set_light(self, light_id: str, on: bool | None, level: int | None) -> None:
        """Switch a light or change its brightness."""
        light = self.lights.get(light_id)
        if self._client is None or light is None or not light.connected:
            raise ProtectError("The light is not connected")
        try:
            async with asyncio.timeout(LIGHT_TIMEOUT):
                await self._client.set_light(light, on=on, level=level)
        except TimeoutError as err:
            raise ProtectError("The console did not answer in time") from err
        finally:
            self._light_news += 1
            self._doubt_cameras |= light_id not in self._lights
            self._look_at_lights.set()
        # Believe it for now. The console says soon what really happened: a light
        # that sees motion may stay on.
        if light_id in self._lights:
            new = self._lights[light_id]
            if on is not None:
                new = replace(new, on=on)
            if level is not None:
                new = replace(new, level=level)
            self._lights[light_id] = new
        elif on is not None and light_id in self.states:
            state = self.states[light_id]
            state.camera = replace(state.camera, flood_light=on)
        self._listener.lights_changed()


def _leaves(group: BaseExceptionGroup[BaseException]) -> Iterable[BaseException]:
    for err in group.exceptions:
        if isinstance(err, BaseExceptionGroup):
            yield from _leaves(err)
        else:
            yield err
