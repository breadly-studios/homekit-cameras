"""Client for the official UniFi Protect API on the console.

Written against Ubiquiti's published description of API version 7.3.70 (7.4.119 has the same calls):
https://developer.ui.com/protect/v7.3.70/gettingstarted
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import ssl
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

import httpx

from .tls import Trust
from .websocket import HandshakeRefused, WebSocket

BASE_PATH = "/proxy/protect/integration/v1"
TIMEOUT = httpx.Timeout(15.0, connect=10.0)
# For a whole answer, however many pieces it comes in. A picture has a few MB.
TOTAL_TIMEOUT = 30.0
MAX_ANSWER = 32 * 1024 * 1024
CONNECTED = "CONNECTED"


class ProtectError(Exception):
    """A request to the console failed."""


class ProtectBusyError(ProtectError):
    """Someone else uses this at the moment."""


class ProtectAuthError(ProtectError):
    """The console does not accept the API key."""


@dataclass(frozen=True)
class TalkSession:
    """Where a camera takes sound for its speaker, as the console says it."""

    url: str
    codec: str
    sampling_rate: int


@dataclass(frozen=True)
class Camera:
    """What the API tells about a camera."""

    id: str
    name: str
    state: str
    model: str
    mac: str
    has_mic: bool
    mic_enabled: bool
    full_hd_snapshot: bool
    has_package_camera: bool
    has_lcd: bool
    has_speaker: bool = False
    # Whether its flood light is on. ``None`` for a camera without one.
    flood_light: bool | None = None

    @property
    def connected(self) -> bool:
        return self.state == CONNECTED

    @property
    def looks_like_doorbell(self) -> bool:
        """The API has no doorbell flag, so go by the model and its parts."""
        return "doorbell" in self.model.casefold() or self.has_package_camera or self.has_lcd

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> Camera:
        flags = data.get("featureFlags")
        if not isinstance(flags, dict):
            flags = {}
        return cls(
            id=str(data["id"]),
            name=str(data.get("name") or data.get("type") or "Camera"),
            state=str(data.get("state") or "DISCONNECTED"),
            model=str(data.get("type") or ""),
            mac=str(data.get("mac") or ""),
            has_mic=bool(flags.get("hasMic")),
            mic_enabled=bool(data.get("isMicEnabled")),
            full_hd_snapshot=bool(flags.get("supportFullHdSnapshot")),
            has_package_camera=bool(data.get("hasPackageCamera")),
            has_lcd=bool(data.get("lcdMessage")),
            has_speaker=bool(flags.get("hasSpeaker")),
            flood_light=_flood_light(data),
        )

    def updated(self, changes: Mapping[str, Any]) -> Camera:
        """Return the camera with the fields of a device update applied."""
        new = self
        if changes.get("state"):
            new = replace(new, state=str(changes["state"]))
        if changes.get("name"):
            new = replace(new, name=str(changes["name"]))
        if "isMicEnabled" in changes:
            new = replace(new, mic_enabled=bool(changes["isMicEnabled"]))
        if (flood_light := _flood_light(changes)) is not None:
            new = replace(new, flood_light=flood_light)
        return new


def _flood_light(data: Mapping[str, Any]) -> bool | None:
    settings = data.get("ledSettings")
    value = settings.get("floodLed") if isinstance(settings, dict) else None
    return value if isinstance(value, bool) else None


MAX_LEVEL = 6


@dataclass(frozen=True)
class Light:
    """A flood light: a device of its own, or a part of a camera."""

    id: str
    name: str
    state: str
    model: str
    mac: str
    on: bool
    # Its brightness from 1 to ``MAX_LEVEL``. ``None`` if that cannot be set.
    level: int | None

    @property
    def connected(self) -> bool:
        return self.state == CONNECTED

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> Light:
        return cls(
            id=str(data["id"]),
            name=str(data.get("name") or data.get("type") or "Light"),
            state=str(data.get("state") or "DISCONNECTED"),
            model=str(data.get("type") or ""),
            mac=str(data.get("mac") or ""),
            on=bool(data.get("isLightOn")),
            level=_level(data) or MAX_LEVEL,
        )

    @classmethod
    def of_camera(cls, camera: Camera) -> Light | None:
        if camera.flood_light is None:
            return None
        name = f"{camera.name} Light"
        return cls(
            *(camera.id, name, camera.state, camera.model, camera.mac),
            on=camera.flood_light,
            level=None,
        )

    def updated(self, changes: Mapping[str, Any]) -> Light:
        """Return the light with the fields of a device update applied."""
        new = self
        if changes.get("state"):
            new = replace(new, state=str(changes["state"]))
        if changes.get("name"):
            new = replace(new, name=str(changes["name"]))
        if "isLightOn" in changes:
            new = replace(new, on=bool(changes["isLightOn"]))
        if (level := _level(changes)) is not None:
            new = replace(new, level=level)
        return new


def _level(data: Mapping[str, Any]) -> int | None:
    settings = data.get("lightDeviceSettings")
    value = settings.get("ledLevel") if isinstance(settings, dict) else None
    if not isinstance(value, int | float):
        return None
    return max(1, min(round(value), MAX_LEVEL))


@dataclass(frozen=True)
class Message:
    """An add, update or remove message from a subscription."""

    action: str
    item: Mapping[str, Any]


class ProtectClient:
    """Talks to one console. Use it as an async context manager."""

    def __init__(self, host: str, port: int, api_key: str, trust: Trust) -> None:
        self._host = host
        self._port = port
        self._headers = {"X-API-KEY": api_key}
        self._trust = trust
        self._http: httpx.AsyncClient | None = None

    async def __aenter__(self) -> ProtectClient:
        try:
            context = await self._trust.context()
        except (OSError, TimeoutError) as err:
            raise ProtectError(f"Cannot reach the console: {_reason(err)}") from err
        name = f"[{self._host}]" if ":" in self._host else self._host
        self._http = httpx.AsyncClient(
            base_url=f"https://{name}:{self._port}{BASE_PATH}",
            headers=self._headers,
            verify=context,
            timeout=TIMEOUT,
            trust_env=False,
            follow_redirects=False,
        )
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        body: object = None,
    ) -> bytes:
        if self._http is None:
            raise ProtectError("Not connected to the console")
        content = bytearray()
        try:
            async with (
                asyncio.timeout(TOTAL_TIMEOUT),
                self._http.stream(method, path, params=params, json=body) as response,
            ):
                async for part in response.aiter_bytes():
                    content += part
                    if len(content) > MAX_ANSWER:
                        raise ProtectError(f"{method} {path} gave too long an answer")
        except TimeoutError as err:
            raise ProtectError(f"{method} {path} took too long") from err
        except httpx.HTTPError as err:
            cause = _certificate_cause(err)
            if cause is not None:
                raise await self._trust.explain(cause) from err
            raise ProtectError(f"Cannot reach the console: {_reason(err)}") from err
        if response.status_code in (401, 403):
            raise ProtectAuthError(f"The console refused the API key (HTTP {response.status_code})")
        if response.status_code == 409:
            raise ProtectBusyError("The console says that someone else uses this at the moment")
        if response.status_code != 200:
            raise ProtectError(f"{method} {path} failed with HTTP {response.status_code}")
        return bytes(content)

    async def _json(self, method: str, path: str, body: object = None) -> Any:
        response = await self._request(method, path, body=body)
        try:
            return json.loads(response)
        except ValueError as err:
            raise ProtectError(f"{method} {path} did not return JSON") from err

    async def version(self) -> str:
        """Return the version of the Protect application."""
        info = await self._json("GET", "/meta/info")
        return str(info.get("applicationVersion", "unknown")) if isinstance(info, dict) else "?"

    async def cameras(self) -> list[Camera]:
        """Return all cameras of the console."""
        data = await self._json("GET", "/cameras")
        if not isinstance(data, list):
            raise ProtectError("The camera list has an unknown format")
        return [Camera.from_api(item) for item in data if _has_id(item)]

    async def streams(self, camera_id: str) -> dict[str, str]:
        """Return the RTSPS URLs that are turned on, by quality."""
        return _urls(await self._json("GET", f"/cameras/{camera_id}/rtsps-stream"))

    async def create_streams(self, camera_id: str, qualities: Sequence[str]) -> dict[str, str]:
        """Turn on RTSPS for some qualities and return their URLs."""
        body = {"qualities": list(qualities)}
        return _urls(await self._json("POST", f"/cameras/{camera_id}/rtsps-stream", body))

    async def snapshot(self, camera_id: str, *, high_quality: bool) -> bytes:
        """Return a JPEG image."""
        params = {"highQuality": "true" if high_quality else "false"}
        image = await self._request("GET", f"/cameras/{camera_id}/snapshot", params=params)
        if not image.startswith(b"\xff\xd8"):
            raise ProtectError("The snapshot is not a JPEG image")
        return image

    async def lights(self) -> list[Light]:
        """Return the flood lights that are devices of their own."""
        data = await self._json("GET", "/lights")
        if not isinstance(data, list):
            raise ProtectError("The list of lights has an unknown format")
        return [Light.from_api(item) for item in data if _has_id(item)]

    async def set_light(
        self, light: Light, *, on: bool | None = None, level: int | None = None
    ) -> None:
        """Switch a light or change its brightness."""
        body: dict[str, object] = {}
        if light.level is None:
            if on is not None:
                body["ledSettings"] = {"floodLed": on}
        else:
            if on is not None:
                body["isLightForceEnabled"] = on
            if level is not None:
                body["lightDeviceSettings"] = {"ledLevel": level}
        if body:
            kind = "cameras" if light.level is None else "lights"
            await self._request("PATCH", f"/{kind}/{light.id}", body=body)

    async def talk(self, camera_id: str) -> TalkSession:
        """Ask for the speaker of a camera."""
        data = await self._json("POST", f"/cameras/{camera_id}/talkback-session")
        rate = data.get("samplingRate") if isinstance(data, dict) else None
        if not isinstance(rate, int):
            raise ProtectError("The answer about talking has an unknown format")
        return TalkSession(str(data.get("url") or ""), str(data.get("codec") or ""), rate)

    @contextlib.asynccontextmanager
    async def subscribe(self, topic: str) -> AsyncIterator[AsyncIterator[Message]]:
        """Open the ``events`` or ``devices`` subscription.

        The messages end with an exception when the connection is lost.
        """
        try:
            socket = await WebSocket.connect(
                self._host,
                self._port,
                f"{BASE_PATH}/subscribe/{topic}",
                context=await self._trust.context(),
                headers=self._headers,
            )
        except HandshakeRefused as err:
            if err.status in (401, 403):
                raise ProtectAuthError("The console refused the API key for events") from err
            raise ProtectError(f"Cannot subscribe to {topic}: {err}") from err
        except ssl.SSLCertVerificationError as err:
            raise await self._trust.explain(err) from err
        except (OSError, TimeoutError) as err:
            raise ProtectError(f"Cannot subscribe to {topic}: {_reason(err)}") from err
        async with socket:
            yield _messages(socket)


async def _messages(socket: WebSocket) -> AsyncIterator[Message]:
    while True:
        try:
            data = json.loads(await socket.receive())
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("item"), dict):
            yield Message(str(data.get("type")), data["item"])


def _has_id(item: object) -> bool:
    """Ids become part of request paths, so take only plain ones."""
    return isinstance(item, dict) and re.fullmatch(r"[\w-]+", str(item.get("id", ""))) is not None


def _urls(data: object) -> dict[str, str]:
    if not isinstance(data, dict):
        raise ProtectError("The stream list has an unknown format")
    return {str(k): v for k, v in data.items() if isinstance(v, str) and v}


def _reason(err: BaseException) -> str:
    return str(err) or type(err).__name__


def _certificate_cause(err: BaseException | None) -> ssl.SSLCertVerificationError | None:
    while err is not None:
        if isinstance(err, ssl.SSLCertVerificationError):
            return err
        err = err.__cause__ or err.__context__
    return None
