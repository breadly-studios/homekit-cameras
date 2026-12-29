"""Client for the official UniFi Protect API on the console.

Written against Ubiquiti's published description of API version 7.3.70 (7.4.119 has the same calls):
https://developer.ui.com/protect/v7.3.70/gettingstarted
"""

from __future__ import annotations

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
CONNECTED = "CONNECTED"


class ProtectError(Exception):
    """A request to the console failed."""


class ProtectAuthError(ProtectError):
    """The console does not accept the API key."""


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
        return new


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
    ) -> httpx.Response:
        if self._http is None:
            raise ProtectError("Not connected to the console")
        try:
            response = await self._http.request(method, path, params=params, json=body)
        except httpx.HTTPError as err:
            cause = _certificate_cause(err)
            if cause is not None:
                raise await self._trust.explain(cause) from err
            raise ProtectError(f"Cannot reach the console: {_reason(err)}") from err
        if response.status_code in (401, 403):
            raise ProtectAuthError(f"The console refused the API key (HTTP {response.status_code})")
        if response.status_code != 200:
            raise ProtectError(f"{method} {path} failed with HTTP {response.status_code}")
        return response

    async def _json(self, method: str, path: str, body: object = None) -> Any:
        response = await self._request(method, path, body=body)
        try:
            return response.json()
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
        response = await self._request("GET", f"/cameras/{camera_id}/snapshot", params=params)
        if not response.content.startswith(b"\xff\xd8"):
            raise ProtectError("The snapshot is not a JPEG image")
        return response.content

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
