"""The console's API, in the shape of Ubiquiti's description of 7.4.119."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import ssl
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from homekit_cameras.websocket import Opcode, accept_key, encode_frame, read_frame

from . import media
from .media import Clip
from .rtsp import RtspServer

API_KEY = "test-key-for-the-fake-console"  # not a secret
BASE = "/proxy/protect/integration/v1"


@dataclass
class FakeCamera:
    id: str
    name: str
    model: str
    clips: dict[str, Clip]
    state: str = "CONNECTED"
    package_camera: bool = False
    enabled: set[str] = field(default_factory=set)
    speaker: bool = False
    flood_light: bool | None = None

    def token(self, quality: str) -> str:
        return hashlib.sha256(f"{self.id}/{quality}".encode()).hexdigest()[:16]

    def to_api(self) -> dict[str, Any]:
        flood = {} if self.flood_light is None else {"floodLed": self.flood_light}
        return {
            "ledSettings": {"isEnabled": True} | flood,
            "id": self.id,
            "modelKey": "camera",
            "state": self.state,
            "name": self.name,
            "type": self.model,
            "guid": None,
            "mac": hashlib.sha256(self.id.encode()).hexdigest()[:12].upper(),
            "isMicEnabled": True,
            "lcdMessage": {},
            "micVolume": 100,
            "videoMode": "default",
            "hdrType": "auto",
            "featureFlags": {
                "supportFullHdSnapshot": True,
                "hasHdr": False,
                "smartDetectTypes": ["person"],
                "smartDetectAudioTypes": [],
                "videoModes": ["default"],
                "hasMic": True,
                "hasLedStatus": True,
                "hasSpeaker": self.speaker,
            },
            "hasPackageCamera": self.package_camera,
        }


@dataclass
class FakeLight:
    id: str
    name: str
    state: str = "CONNECTED"
    on: bool = False
    level: int = 6

    def to_api(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "modelKey": "light",
            "state": self.state,
            "name": self.name,
            "type": "UP FloodLight",
            "mac": hashlib.sha256(self.id.encode()).hexdigest()[:12].upper(),
            "lightModeSettings": {"mode": "motion", "enableAt": "dark"},
            "lightDeviceSettings": {"isIndicatorEnabled": True, "ledLevel": self.level},
            "isDark": False,
            "isLightOn": self.on,
            "isLightForceEnabled": self.on,
            "camera": None,
        }


def default_cameras() -> list[FakeCamera]:
    """A 2K camera with H.264, one with HEVC, and a 1080p doorbell.

    The first and the last one have a speaker.
    """

    def clips(codec: str, high: tuple[int, int] = (2688, 1512)) -> dict[str, Clip]:
        return {
            "high": Clip(codec, *high, fps=30),
            "medium": Clip(codec, 1280, 720),
            "low": Clip(codec, 640, 360),
        }

    return [
        FakeCamera(
            "66d025b301ebc903e8000001", "Test Yard", "UVC G5 Flex", clips("h264"), speaker=True
        ),
        FakeCamera("66d025b301ebc903e8000002", "Test Drive", "UVC G6 Bullet", clips("hevc")),
        FakeCamera(
            "66d025b301ebc903e8000003",
            "Test Door",
            "UVC G4 Doorbell",
            clips("h264", (1920, 1080)),
            speaker=True,
        ),
    ]


class FakeProtect:
    """Start and stop it at will; the ports stay the same."""

    def __init__(self, folder: Path, cameras: list[FakeCamera] | None = None) -> None:
        self.folder = folder
        self.cameras = {c.id: c for c in (cameras or default_cameras())}
        self.lights = {"66d025b301ebc903e8000101": FakeLight("66d025b301ebc903e8000101", "Flood")}
        # Where the speakers listen, and as what.
        self.talk = {"url": "rtp://127.0.0.1:9", "codec": "opus", "samplingRate": 24000}
        self.talk |= {"bitsPerSample": 16}
        self.talk_busy = False
        self.refuse_lights = False
        self.host = "127.0.0.1"
        self.port = 0
        self.stream_port = 0
        self.refuse_streams = False
        # What the camera list answers with. Anything but 200 is a failure.
        self.list_status = 200
        self.requests: list[tuple[str, str]] = []
        self.broken = False
        self._silent = asyncio.Event()
        self._sockets: dict[str, set[asyncio.StreamWriter]] = {"events": set(), "devices": set()}
        self._server: asyncio.Server | None = None
        self._rtsp: RtspServer | None = None
        self._connections: set[asyncio.StreamWriter] = set()
        cert, key = media.certificate(folder)
        self._context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._context.load_cert_chain(cert, key)
        self.fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).hexdigest()

    @property
    def rtsp(self) -> RtspServer:
        assert self._rtsp is not None
        return self._rtsp

    async def start(self) -> None:
        self._rtsp = RtspServer(self._find_clip, self._context)
        await self._rtsp.start(self.host, self.stream_port)
        self.stream_port = self._rtsp.port
        await self.start_api()

    async def start_api(self) -> None:
        self._server = await asyncio.start_server(
            self._serve, self.host, self.port, ssl=self._context
        )
        self.port = self._server.sockets[0].getsockname()[1]

    def hang(self) -> None:
        """Keep connections open but never answer again."""
        self._silent.set()
        self.rtsp.silent = True

    async def stop(self) -> None:
        """Vanish like a console that loses power."""
        if self._rtsp is not None:
            await self._rtsp.stop()
        self.stop_api()

    def stop_api(self) -> None:
        """Lose everything but the streams, like a console whose API restarts."""
        if self._server is not None:
            self._server.close()
        for writer in list(self._connections):
            writer.transport.abort()

    def _find_clip(self, url: str) -> Path | None:
        token = urlsplit(url).path.strip("/")
        for camera in self.cameras.values():
            for quality in camera.enabled:
                if camera.token(quality) == token and camera.state == "CONNECTED":
                    return media.make(camera.clips[quality], self.folder)
        return None

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._connections.add(writer)
        try:
            with contextlib.suppress(asyncio.IncompleteReadError, OSError):
                while True:
                    head = (await reader.readuntil(b"\r\n\r\n")).decode()
                    line, *rest = head.split("\r\n")
                    method, target, _ = line.split(" ")
                    headers = {
                        k.lower(): v.strip() for k, _, v in (r.partition(":") for r in rest if r)
                    }
                    body = await reader.readexactly(int(headers.get("content-length", 0)))
                    self.requests.append((method, target))
                    if self._silent.is_set():
                        await asyncio.Event().wait()
                    if headers.get("x-api-key") != API_KEY:
                        self._reply(writer, 401, {"error": "Unauthorized", "name": "AUTH"})
                    elif self.broken:
                        self._reply(writer, 500, {"error": "Broken", "name": "API_ERROR"})
                    elif target.startswith(f"{BASE}/subscribe/"):
                        await self._subscribe(target.rsplit("/", 1)[1], headers, reader, writer)
                        return
                    else:
                        self._route(writer, method, target, body)
                    await writer.drain()
        finally:
            self._connections.discard(writer)
            writer.transport.abort()

    def _reply(self, writer: asyncio.StreamWriter, status: int, body: object) -> None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        kind = "image/jpeg" if isinstance(body, bytes) else "application/json"
        head = f"HTTP/1.1 {status} X\r\nContent-Type: {kind}\r\nContent-Length: {len(data)}\r\n\r\n"
        writer.write(head.encode() + data)

    def _route(self, writer: asyncio.StreamWriter, method: str, target: str, body: bytes) -> None:
        url = urlsplit(target)
        parts = url.path.removeprefix(BASE).strip("/").split("/")
        camera = self.cameras.get(parts[1]) if len(parts) > 1 else None
        if parts == ["meta", "info"]:
            self._reply(writer, 200, {"applicationVersion": "7.4.119"})
        elif parts == ["cameras"] and self.list_status != 200:
            self._reply(writer, self.list_status, {"error": "Busy", "name": "API_ERROR"})
        elif parts == ["cameras"]:
            self._reply(writer, 200, [c.to_api() for c in self.cameras.values()])
        elif parts[0] == "lights" and self.refuse_lights:
            self._reply(writer, 403, {"error": "Forbidden", "name": "FORBIDDEN"})
        elif parts == ["lights"]:
            self._reply(writer, 200, [light.to_api() for light in self.lights.values()])
        elif parts[0] == "lights" and method == "PATCH" and parts[1] in self.lights:
            light, changes = self.lights[parts[1]], json.loads(body)
            light.on = changes.get("isLightForceEnabled", light.on)
            light.level = changes.get("lightDeviceSettings", {}).get("ledLevel", light.level)
            self._reply(writer, 200, light.to_api())
            self.push_light(light)
        elif camera is not None and method == "PATCH" and len(parts) == 2:
            camera.flood_light = json.loads(body)["ledSettings"]["floodLed"]
            self._reply(writer, 200, camera.to_api())
        elif camera is not None and parts[2:] == ["talkback-session"] and method == "POST":
            if self.talk_busy:
                self._reply(writer, 409, {"error": "Busy", "name": "CONFLICT"})
            else:
                self._reply(writer, 200, self.talk)
        elif camera is not None and parts[2:] == ["rtsps-stream"]:
            if method == "POST" and self.refuse_streams:
                self._reply(writer, 400, {"error": "Not supported", "name": "BAD_REQUEST"})
            elif method == "POST":
                wanted = json.loads(body)["qualities"]
                camera.enabled |= set(wanted)
                self._reply(writer, 200, {q: self._url(camera, q) for q in wanted})
            else:
                urls = {
                    q: self._url(camera, q) if q in camera.enabled else None
                    for q in ("high", "medium", "low", "package")
                }
                self._reply(writer, 200, urls)
        elif camera is not None and parts[2:] == ["snapshot"]:
            if camera.state != "CONNECTED":
                self._reply(writer, 503, {"error": "Offline", "name": "API_ERROR"})
                return
            high = parse_qs(url.query).get("highQuality") == ["true"]
            size = (1920, 1080) if high else (640, 360)
            self._reply(writer, 200, media.still(self.folder, *size))
        else:
            self._reply(writer, 404, {"error": "Not found", "name": "NOT_FOUND"})

    def _url(self, camera: FakeCamera, quality: str) -> str:
        # The real console may name an address the client cannot use.
        return f"rtsps://192.0.2.1:7441/{camera.token(quality)}?enableSrtp"

    async def _subscribe(
        self,
        topic: str,
        headers: dict[str, str],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        accept = accept_key(headers["sec-websocket-key"])
        writer.write(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            + f"Sec-WebSocket-Accept: {accept}\r\n\r\n".encode()
        )
        self._sockets[topic].add(writer)
        try:
            while True:
                _, opcode, payload = await read_frame(reader)
                if opcode is Opcode.PING:
                    writer.write(encode_frame(Opcode.PONG, payload, masked=False))
                elif opcode is Opcode.CLOSE:
                    return
        finally:
            self._sockets[topic].discard(writer)

    def push(self, topic: str, action: str, item: dict[str, Any]) -> None:
        """Send a message to everyone who subscribed."""
        data = json.dumps({"type": action, "item": item}).encode()
        for writer in self._sockets[topic]:
            writer.write(encode_frame(Opcode.TEXT, data, masked=False))

    def event(
        self, camera_id: str, kind: str, event_id: str, action: str = "add", *, end: bool = False
    ) -> None:
        start = 1766707200000
        item = {"id": event_id, "modelKey": "event", "type": kind, "start": start}
        item |= {"device": camera_id, "end": start + 5000 if end else None}
        self.push("events", action, item)

    def push_light(self, light: FakeLight) -> None:
        item = {"id": light.id, "modelKey": "light", "isLightOn": light.on, "state": light.state}
        self.push("devices", "update", item | {"lightDeviceSettings": {"ledLevel": light.level}})

    def set_state(self, camera_id: str, state: str) -> None:
        self.cameras[camera_id].state = state
        self.push("devices", "update", {"id": camera_id, "modelKey": "camera", "state": state})
