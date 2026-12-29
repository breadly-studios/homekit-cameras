"""Keeps the connection to the console and knows its cameras and events."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass, field

from .config import Config
from .protect import Camera, Message, ProtectClient, ProtectError
from .tls import CertificateError, Trust
from .websocket import WebSocketError

log = logging.getLogger(__name__)

REFRESH_INTERVAL = 300.0
ERROR_REFRESH = 30.0
MAX_RETRY_DELAY = 30.0
# If the end of a motion event gets lost, end it after this many seconds.
MOTION_TIMEOUT = 300.0
# Apple Home forgets a camera once a working console has not listed it for this
# long. Its room and automations are lost then, so do not hurry.
FORGET_AFTER = 24 * 3600.0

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


class Hub:
    """Runs until cancelled and reconnects on its own."""

    def __init__(self, config: Config, listener: Listener, known: Iterable[str] = ()) -> None:
        """``known`` has the cameras that Apple Home was offered before."""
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

    def _disconnected(self) -> None:
        self.connected = False
        self.connected_since = None
        self._client = None
        self._last_list = None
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
        while True:
            # Cameras without a stream are asked again sooner.
            broken = any(s.error and s.error != NOT_LISTED for s in self.states.values())
            wait = min(ERROR_REFRESH, REFRESH_INTERVAL) if broken else REFRESH_INTERVAL
            await asyncio.sleep(wait)
            await self._refresh(client)

    async def _refresh(self, client: ProtectClient) -> None:
        cameras = {c.id: c for c in await client.cameras() if self._wanted(c)}
        for camera_id, camera in cameras.items():
            state = self.states.setdefault(camera_id, CameraState(camera))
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

    def _wanted(self, camera: Camera) -> bool:
        return not self._config.excludes(camera.id, camera.name)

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
        if item.get("modelKey") != "camera" or message.action != "update":
            return
        # Bulk updates have a list of ids.
        ids = item.get("ids") or item.get("id") or []
        for camera_id in [ids] if isinstance(ids, str) else ids:
            state = self.states.get(str(camera_id))
            if state is None:
                continue
            state.camera = state.camera.updated(item)
            if not state.camera.connected:
                state.error = f"The camera is {state.camera.state.lower()}"
            elif state.streams:
                state.error = None
        self._listener.cameras_changed()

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


def _leaves(group: BaseExceptionGroup[BaseException]) -> Iterable[BaseException]:
    for err in group.exceptions:
        if isinstance(err, BaseExceptionGroup):
            yield from _leaves(err)
        else:
            yield err
