"""A read-only status page and a health check, on asyncio alone."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from html import escape
from urllib.parse import urlsplit

from . import look, qr
from .snapshots import SnapshotNote
from .version import SOURCE_URL

log = logging.getLogger(__name__)
REQUEST_TIMEOUT = 10.0
MAX_CONNECTIONS = 64
# Names that no website on the internet can have.
_HOME_NAMES = ("localhost", ".local", ".lan", ".home", ".internal", ".home.arpa")

_HOST = re.compile(r"[\w.:\[\]-]+")


@dataclass
class CameraRow:
    name: str
    model: str
    connected: bool
    streams: list[str]
    motion: bool
    live_views: int
    recording: str
    last_view: str | None
    notice: str | None
    error: str | None
    last_snapshot: SnapshotNote | None = None
    # The first one after a live view, and how many seconds after it that was.
    snapshot_after_view: tuple[float, SnapshotNote] | None = None
    talk: str = "No speaker"


@dataclass
class LightRow:
    name: str
    model: str
    connected: bool
    on: bool
    brightness: int | None


@dataclass
class Status:
    """What the page shows. It must never hold the API key."""

    version: str | None
    console_connected: bool
    console_error: str | None
    homekit_address: str
    paired: bool
    home_hub_known: bool = True
    cameras: list[CameraRow] = field(default_factory=list)
    # Only filled while nothing is paired: the code lets anyone pair.
    pin: str | None = None
    uri: str | None = None
    pin_hidden: bool = False
    app_version: str = ""
    lights: list[LightRow] = field(default_factory=list)
    lights_offered: bool = False
    lights_error: str | None = None
    pairing_unsaved: bool = False

    def public(self) -> dict[str, object]:
        data = asdict(self)
        del data["pin"], data["uri"], data["pin_hidden"]
        for row, camera in zip(data["cameras"], self.cameras, strict=True):
            last, after = camera.last_snapshot, camera.snapshot_after_view
            row["last_snapshot"] = last.public() if last else None
            row["snapshot_after_view"] = (
                {"seconds_after_view": round(after[0], 3), **after[1].public()} if after else None
            )
        return data


def render(status: Status) -> str:
    """Return the page."""
    console = (
        look.state("good", f"Connected to Protect {escape(status.version or '')}")
        if status.console_connected
        else look.state("critical", f"Not connected. {escape(status.console_error or '')}")
    )
    parts = [
        '<!doctype html><html lang="en" data-theme="night-shift"><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        '<meta http-equiv="refresh" content="15">',
        f"<title>HomeKit cameras</title>{look.HEAD}<style>{look.STYLE}</style>",
        '<body class="br-page br-backdrop"><main>',
        f'<header>{look.LOGO}<h1 class="br-page-title">HomeKit cameras</h1></header>',
        f'<div class="facts"><p>UniFi console: {console}</p>',
    ]
    if status.paired:
        parts.append(f"<p>Apple Home: {look.state('good', 'Paired')}</p>")
    parts.append("</div>")
    if status.pairing_unsaved:
        text = "The last change of the pairing could not be stored. A restart would lose it"
        parts.append(f"<p>{look.state('critical', text)}. Look at the disk of the data folder.</p>")
    if status.pin and status.uri and not status.paired:
        parts.append(
            '<h2 class="br-section-title">Pair with Apple Home</h2>'
            "<p>In the Home app choose Add Accessory and scan"
            f' this code, or type it in.</p><div class="qr">{qr.svg(status.uri)}</div>'
            f'<p class="pin">{escape(status.pin)}</p>'
        )
    elif status.pin_hidden and not status.paired:
        parts.append(
            '<h2 class="br-section-title">Pair with Apple Home</h2>'
            "<p>The pairing code only shows when you open this"
            " page by the server's address, like http://192.0.2.1:8583.</p>"
        )
    if not status.home_hub_known:
        parts.append(
            "<p>No home hub (Apple TV or HomePod) was found on this network. You need one to"
            " watch from away. Until then every live view keeps to the low bit rate that"
            " Apple Home asks for. If you have one, set HOME_HUBS to its address.</p>"
        )
    parts.append(f'<h2 class="br-section-title">Cameras</h2>{_table(status.cameras)}')
    if any(camera.talk == "Off" for camera in status.cameras):
        parts.append(
            "<p>You can talk through the cameras that have a speaker."
            " Set TWO_WAY_TALK to true to turn that on.</p>"
        )
    parts.append(_lights(status))
    parts.append(
        f"<footer><small>HomeKit address: {escape(status.homekit_address)}<br>"
        f"App version: {escape(status.app_version)}<br>Breadly Studios ·"
        f' <a href="{escape(SOURCE_URL)}">Source code</a> (AGPL 3.0)'
        "</small></footer></main>"
    )
    return "".join(parts)


def _table(cameras: list[CameraRow]) -> str:
    if not cameras:
        return "<p>No cameras yet.</p>"
    rows = "".join(
        f"<tr><td>{escape(c.name)}<br><small>{escape(c.model)}</small></td>"
        f"<td>{_link(c.connected)}</td>"
        f"<td>{'<br>'.join(map(escape, c.streams)) or 'None'}</td>"
        f"<td>{'Yes' if c.motion else 'No'}</td>"
        f"<td>{c.live_views}<br><small>{escape(c.last_view or '')}</small></td>"
        f"<td>{_snapshots(c)}</td>"
        f"<td>{escape(c.recording)}</td><td>{escape(c.talk)}</td>"
        f"<td>{escape(c.notice or 'None')}</td>"
        f"<td>{escape(c.error or 'None')}</td></tr>"
        for c in cameras
    )
    return (
        '<div class="br-card scroll"><table class="br-table">'
        "<tr><th>Camera<th>State<th>Streams<th>Motion"
        "<th>Live views<th>Last snapshot<th>Recording<th>Talk<th>Picture quality<th>Last error</tr>"
        f"{rows}</table></div>"
    )


def _lights(status: Status) -> str:
    if not status.lights and not (status.lights_offered and status.lights_error):
        return ""
    parts = ['<h2 class="br-section-title">Lights</h2>']
    if status.lights_error:
        parts.append(f"<p>{look.state('critical', escape(status.lights_error))}</p>")
    if status.lights and not status.lights_offered:
        parts.append(
            "<p>These are not in Apple Home yet. Set LIGHTS to true to switch them from there.</p>"
        )
    if status.lights:
        rows = "".join(
            f"<tr><td>{escape(x.name)}<br><small>{escape(x.model)}</small></td>"
            f"<td>{_link(x.connected)}</td><td>{'On' if x.on else 'Off'}</td>"
            f"<td>{'Fixed' if x.brightness is None else f'{x.brightness} %'}</td></tr>"
            for x in status.lights
        )
        parts.append(
            '<div class="br-card scroll"><table class="br-table">'
            f"<tr><th>Light<th>State<th>Switched<th>Brightness</tr>{rows}</table></div>"
        )
    return "".join(parts)


def _link(connected: bool) -> str:
    return look.state("good", "Connected") if connected else look.state("critical", "Offline")


def _snapshots(camera: CameraRow) -> str:
    if camera.last_snapshot is None:
        return "None"
    text = escape(str(camera.last_snapshot))
    if camera.snapshot_after_view is not None:
        after, note = camera.snapshot_after_view
        text += f"<br><small>First after a view, asked {after:.1f} s after it: {escape(str(note))}"
        text += "</small>"
    return text


def _host(head: bytes) -> str:
    match = re.search(rb"\r\nhost:[ \t]*([^\r\n]*)", head, re.IGNORECASE)
    return match[1].decode("latin-1").strip() if match else ""


def is_home_name(host: str) -> bool:
    """Whether a Host header names this server as only a home network can.

    A website can point its own name at this server and then read the page in
    the browser of a visitor at home (DNS rebinding). It must not get the code.
    """
    try:
        name = (urlsplit(f"//{host}").hostname or "") if _HOST.fullmatch(host) else ""
    except ValueError:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return bool(name) and ("." not in name or name.endswith(_HOME_NAMES))


class StatusServer:
    def __init__(self, collect: Callable[[], Status], healthy: Callable[[], bool]) -> None:
        self._collect = collect
        self._healthy = healthy
        self._server: asyncio.Server | None = None
        self._open: dict[asyncio.StreamWriter, str] = {}
        # Those among them that have sent a whole request.
        self._asked: set[asyncio.StreamWriter] = set()

    async def start(self, host: str, port: int) -> int:
        self._server = await asyncio.start_server(self._handle, host, port, limit=16384)
        bound: int = self._server.sockets[0].getsockname()[1]
        return bound

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        silent = self._open.keys() - self._asked
        self._open[writer] = (writer.get_extra_info("peername") or ("",))[0]
        if len(self._open) > MAX_CONNECTIONS:
            # First those that have not asked for anything. Whoever has the most
            # loses its oldest, so that one device cannot keep the health check
            # or anyone else out.
            some = {w: a for w, a in self._open.items() if w in silent} or self._open
            count = Counter(some.values())
            greedy = max(count, key=lambda address: count[address])
            oldest = next(w for w, address in some.items() if address == greedy)
            del self._open[oldest]
            oldest.transport.abort()
        try:
            await self._serve(reader, writer)
        finally:
            self._open.pop(writer, None)
            self._asked.discard(writer)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(
            OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError
        ):
            async with asyncio.timeout(REQUEST_TIMEOUT):
                head = await reader.readuntil(b"\r\n\r\n")
                self._asked.add(writer)
                parts = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
                method, path = (parts[0], parts[1].split("?")[0]) if len(parts) == 3 else ("", "")
                writer.write(self._answer(method, path, _host(head)))
                await writer.drain()
                writer.close()
                await writer.wait_closed()
        # Also one that sends or takes nothing goes now.
        writer.transport.abort()

    def _answer(self, method: str, path: str, host: str) -> bytes:
        asset = look.FILES.get(path) if method in ("GET", "HEAD") else None
        if asset:
            status, cache, (kind, body) = "200 OK", "max-age=86400", asset
        else:
            status, kind, text = self._route(method, path, host)
            kind, cache, body = f"{kind}; charset=utf-8", "no-store", text.encode()
        headers = (
            f"HTTP/1.1 {status}\r\nContent-Type: {kind}\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n"
            f"Cache-Control: {cache}\r\nX-Content-Type-Options: nosniff\r\n"
            "Content-Security-Policy: default-src 'none'; style-src 'self' 'unsafe-inline';"
            " font-src 'self'; img-src 'self'; frame-ancestors 'self'\r\n"
            "Referrer-Policy: no-referrer\r\n"
            "Cross-Origin-Resource-Policy: same-origin\r\n\r\n"
        )
        return headers.encode() + (b"" if method == "HEAD" else body)

    def _route(self, method: str, path: str, host: str) -> tuple[str, str, str]:
        if method not in ("GET", "HEAD"):
            return "405 Method Not Allowed", "text/plain", "Only GET works here\n"
        if path == "/":
            status = self._collect()
            if status.pin and not is_home_name(host):
                status.pin = status.uri = None
                status.pin_hidden = True
            return "200 OK", "text/html", render(status)
        if path == "/status.json":
            return "200 OK", "application/json", json.dumps(self._collect().public())
        if path == "/healthz":
            # An unreachable console is not a fault of this container, and a
            # restart would not help. The page and status.json show it.
            if self._healthy():
                return "200 OK", "text/plain", "ok\n"
            return "503 Service Unavailable", "text/plain", "stopped\n"
        return "404 Not Found", "text/plain", "Not found\n"
