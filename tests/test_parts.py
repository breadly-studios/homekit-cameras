"""The small parts: commands, MP4, registry, QR code, status page, codes."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import errno
import hashlib
import importlib
import json
import os
import re
import socket
import struct
import subprocess
import sys
import time
import tomllib
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pylibsrtp
import pytest
from conftest import free_port, run, until

from homekit_cameras import app as app_module
from homekit_cameras import ffmpeg, look, qr, statefile, version
from homekit_cameras import status as status_module
from homekit_cameras.app import App
from homekit_cameras.config import Config
from homekit_cameras.ffmpeg import (
    FfmpegError,
    LiveRequest,
    Process,
    SrtpTarget,
    live_command,
    redact,
)
from homekit_cameras.homekit import reported_loss, setup_uri
from homekit_cameras.pacer import CLOCKS, NTP_EPOCH, Pacer
from homekit_cameras.recorder import read_fragments
from homekit_cameras.registry import Registry
from homekit_cameras.snapshots import SnapshotNote
from homekit_cameras.status import CameraRow, Status, StatusServer, render
from homekit_cameras.streams import Choice, StreamInfo
from homekit_cameras.version import SOURCE_URL

INFO = StreamInfo("h264", 1280, 720, 15, "High", True)


def live(
    address: str = "192.0.2.7",
    ssrc: int = 1,
    *,
    copy: bool = True,
    info: StreamInfo = INFO,
    best: bool = False,
    max_kbps: int = 300,
) -> list[str]:
    video = SrtpTarget(address, 5000, "a2V5", ssrc, 99)
    audio = SrtpTarget(address, 5002, "a2V5", 2, 110)
    request = LiveRequest(1280, 720, 30, max_kbps, "high", "3.1", 1378, video, audio, best=best)
    choice = Choice("medium", info, copy)
    return live_command("rtsp://127.0.0.1:1/token", choice, request, "unix:/v", "unix:/a")


def _filters(command: list[str]) -> str:
    return command[command.index("-vf") + 1]


def test_a_copied_view_carries_its_setup_data() -> None:
    command = live()
    assert command[command.index("-c:v") + 1] == "copy"
    # Without this a phone shows a black picture.
    assert command[command.index("-bsf:v") + 1] == "dump_extra=freq=keyframe"


def test_frames_are_not_invented() -> None:
    command = live(copy=False)
    assert ",scale=w='min(1280,iw)'" in _filters(command)
    assert "fps=" not in _filters(command)
    fast = replace(INFO, fps=60)
    assert _filters(live(copy=False, info=fast)).startswith(
        "select='st(0,ld(0)+key)',fps=30,scale="
    )


def test_best_quality_ignores_the_low_request_within_the_level() -> None:
    command = live(copy=False)
    assert command[command.index("-b:v") + 1] == "300k"
    command = live(copy=False, best=True, max_kbps=20000)
    assert command[command.index("-crf") + 1] == "18"
    assert "-b:v" not in command[: command.index("-an") + 40]
    assert command[command.index("-maxrate") + 1] == "14000k"


def test_views_from_away_and_on_a_watch() -> None:
    target = SrtpTarget("192.0.2.7", 1, "", 1, 1)
    phone = LiveRequest(1280, 720, 30, 300, "high", "3.1", 1378, target, target)
    assert not phone.not_at_home
    assert replace(phone, audio_frame_ms=60).not_at_home
    assert replace(phone, width=320).not_at_home


def test_lag_is_measured_against_the_best_moment() -> None:
    async def main() -> float:
        process = await Process.start(["sleep", "5"], "test")
        clock = asyncio.get_running_loop().time
        start = clock()
        process._note(f"out_time_us={int(4e6)}")
        process._note("speed=0.5x")
        process._ahead = clock() - 4 - 3.5
        process._note(f"out_time_us={int((clock() - start + 4) * 1e6)}")
        assert process.last_words == ""
        await process.stop()
        return process.worst_lag

    assert run(main) == pytest.approx(3.5, abs=0.2)


def test_sockets_ssrc_and_packet_size() -> None:
    command = live(ssrc=0xFFFFFFFF)
    assert command[command.index("-ssrc") + 1] == "-1"
    assert command[command.index("-packetsize") + 1] == "1190"
    assert "unix:/v" in command
    assert command[-1] == "unix:/a"
    assert "a2V5" not in command, "keys are visible to other processes"


def test_reported_loss() -> None:
    def block(ssrc: int, lost: int) -> bytes:
        return struct.pack("!IB19x", ssrc, lost)

    receiver = struct.pack("!BBHI", 0x82, 201, 13, 1) + block(8, 200) + block(7, 64)
    assert reported_loss(receiver, 7) == 0.25
    sender = struct.pack("!BBHI20x", 0x81, 200, 12, 1) + block(7, 128)
    assert reported_loss(sender, 7) == 0.5
    description = struct.pack("!BBHI", 0x81, 202, 1, 1)
    assert reported_loss(description + receiver, 7) == 0.25
    assert reported_loss(receiver, 9) is None
    for cut in range(len(sender)):
        reported_loss(sender[:cut], 7)
    assert reported_loss(b"\x81\xc9\xff\xff" + bytes(4), 7) is None


def test_logs_hide_tokens() -> None:
    text = redact(" ".join(live()) + " rtsps://192.0.2.1:7441/token?enableSrtp: error")
    assert "token" not in text
    assert "rtsp://127.0.0.1:1/<hidden>" in text
    talk = redact("-f rtp rtp://192.0.2.7:7004 udp://192.0.2.7:7004: refused")
    assert talk == "-f rtp rtp://<hidden> udp://<hidden> refused"
    assert redact("srtp://192.0.2.8:5000") == "srtp://192.0.2.8:5000"


def box(kind: bytes, body: bytes = b"") -> bytes:
    return (8 + len(body)).to_bytes(4) + kind + body


def test_mp4_is_split_into_fragments() -> None:
    async def split(data: bytes) -> list[tuple[bool, bytes]]:
        reader = asyncio.StreamReader()
        reader.feed_data(data)
        reader.feed_eof()
        return [(f.init, f.data) async for f in read_fragments(reader)]

    head = box(b"ftyp", b"x") + box(b"moov", b"y")
    one, two = (box(b"moof", c) + box(b"mdat", c * 3) for c in (b"1", b"2"))
    data = head + one + two + box(b"mfra")
    assert run(lambda: split(data)) == [(True, head), (False, one), (False, two)]
    # A piece that was cut off is dropped.
    assert run(lambda: split(head + one + two[:-1])) == [(True, head), (False, one)]
    with pytest.raises(FfmpegError):
        run(lambda: split(b"\0\0\0\2junk"))


def test_registry_keeps_numbers(tmp_path: Path) -> None:
    path = tmp_path / "cameras.json"
    registry = Registry(path)
    first = registry.remember("a", "Yard", "G5", "AA", False)
    second = registry.remember("b", "Door", "G4 Doorbell", "BB", True)
    registry.forget("b")

    registry = Registry(path)
    assert not registry.known["b"].present
    third = registry.remember("c", "Gate", "G5", "CC", False)
    assert len({first.aid, second.aid, third.aid}) == 3
    back = registry.remember("b", "Front Door", "G4 Doorbell", "BB", False)
    assert (back.aid, back.name, back.doorbell, back.present) == (
        second.aid,
        "Front Door",
        True,
        True,
    )


def test_qr_code() -> None:
    # Checked once with OpenCV's decoder; this pins the result.
    digest = hashlib.sha256(str(qr.matrix("X-HM://0023ISYWY7OSX")).encode()).hexdigest()
    assert digest[:16] == "920e2b22650ac92b"
    with pytest.raises(ValueError, match="does not fit"):
        qr.matrix("X-HM://0023ISYWY7OSX1")


def test_the_version_names_the_commit_or_the_code(tmp_path: Path) -> None:
    assert version.describe({"APP_COMMIT": "0123456789abcdef"}).endswith("(commit 0123456789)")
    # Anything else is not shown, whatever it may be.
    assert "secret" not in version.describe({"APP_COMMIT": "secret"})
    assert version.describe({"APP_COMMIT": ""}) == version.describe({})

    # The same as git says, so that a running version can be found.
    (tmp_path / "a.py").write_text("a = 1\n")
    (tmp_path / "b.typed").touch()
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "a.pyc").write_text("x")
    assert version.code_hash(tmp_path) == "60b7c92feb3134f4e77e7079527e5cc17b38fefb"


def test_portainer_shows_the_version_of_the_app() -> None:
    folder = Path(__file__).parent.parent
    if not (folder / "docker-compose.yml").exists():
        pytest.skip("The test image has no compose file")
    compose = (folder / "docker-compose.yml").read_text()
    project = tomllib.loads((folder / "pyproject.toml").read_text())["project"]
    assert f"\n    image: homekit-cameras:{project['version']}\n    pull_policy: build\n" in compose
    assert version.describe({}).startswith(f"{project['version']} (code ")


def test_setup_uri() -> None:
    uri = setup_uri("031-45-154", "7OSX")
    value = int(uri.removeprefix("X-HM://")[:9], 36)
    assert value & 0x7FFFFFF == 3145154
    assert value >> 27 & 0xF == 2
    assert value >> 31 & 0xFF == 2
    assert uri.endswith("7OSX")
    assert len(uri) == 20


def row(name: str) -> CameraRow:
    return CameraRow(name, "G5", True, ["medium: h264 1280x720"], False, 0, "Off", None, None, None)


def test_the_page_tells_about_snapshots_and_the_version() -> None:
    camera = row("Yard")
    status = Status(None, True, None, "x", True, cameras=[camera], app_version="0.2.0 (code <1>)")
    assert "0.2.0 (code &lt;1&gt;)" in render(status)
    assert f'<a href="{SOURCE_URL}">Source code</a> (AGPL 3.0)' in render(status)
    camera.last_snapshot = SnapshotNote(datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC), 0.123, "fresh")
    old = replace(camera.last_snapshot, result="failed", age=31.0, seconds=5.0)
    camera.snapshot_after_view = 0.4, old
    page = render(status)
    assert "03:04:05 UTC: fresh, took 0.12 s" in page
    assert "asked 0.4 s after it: 03:04:05 UTC: failed, showed one from 31 s ago" in page
    data = json.loads(json.dumps(status.public()))
    assert data["app_version"] == "0.2.0 (code <1>)"
    assert data["cameras"][0]["last_snapshot"]["seconds"] == 0.123
    assert data["cameras"][0]["snapshot_after_view"]["seconds_after_view"] == 0.4


def test_page_escapes_names_and_hides_the_code() -> None:
    status = Status("7.4.119", True, None, "192.0.2.1:51850", True, cameras=[row("<b>Yard</b>")])
    page = render(status)
    assert "&lt;b&gt;Yard" in page
    assert 'class="qr"' not in page
    status.paired, status.pin, status.uri = False, "031-45-154", "X-HM://0023ISYWY7OSX"
    page = render(status)
    assert "031-45-154" in page
    assert 'class="qr"' in page
    assert "No home hub" not in page
    status.home_hub_known = False
    assert "No home hub" in render(status)
    assert "pin" not in status.public()
    assert "uri" not in status.public()


def test_the_page_loads_only_files_that_the_server_has() -> None:
    linked = re.findall(
        r"url\(((?:fonts|images)/[^)]+)\)", look.FILES["/breadly/breadly.css"][1].decode()
    )
    assert sum(name.startswith("fonts/") for name in linked) == 3
    assert any(name.endswith(".png") for name in linked)  # the backgrounds
    used = re.findall(r'(?:href|src)="([^"?]+)', look.HEAD + look.LOGO)
    assert {f"/breadly/{name}" for name in linked} | set(used) == look.FILES.keys()
    assert re.fullmatch(r"\d+\.\d+\.\d+", look.VERSION)


@pytest.mark.parametrize(
    ("request_line", "answer"),
    [
        ("GET /healthz HTTP/1.1", b"HTTP/1.1 503"),
        ("HEAD / HTTP/1.1", b"HTTP/1.1 200"),
        ("POST / HTTP/1.1", b"HTTP/1.1 405"),
        ("GET /../etc HTTP/1.1", b"HTTP/1.1 404"),
        ("nonsense", b"HTTP/1.1 405"),
        ("GET /breadly/breadly.css?v=1 HTTP/1.1", b"HTTP/1.1 200 OK\r\nContent-Type: text/css"),
        (
            "GET /breadly/images/space.png HTTP/1.1",
            b"HTTP/1.1 200 OK\r\nContent-Type: image/png",
        ),
        ("GET /breadly/../status.py HTTP/1.1", b"HTTP/1.1 404"),
    ],
)
def test_status_server(request_line: str, answer: bytes) -> None:
    async def main() -> bytes:
        status = Status(None, False, "Down", "192.0.2.1:51850", True)
        server = StatusServer(lambda: status, lambda: False)
        port = await server.start("127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(f"{request_line}\r\nHost: x\r\n\r\n".encode())
        data = await reader.read()
        writer.close()
        await server.close()
        return data

    assert run(main, 10).startswith(answer)


@pytest.mark.parametrize(
    ("host", "shown"),
    [
        ("192.0.2.1:8583", True),
        ("[fd00::1]:8583", True),
        ("homelab:8583", True),
        ("server.local", True),
        ("attacker.example.com:8583", False),
        ("attacker.example.com:8583\\@192.0.2.1", False),
        ("", False),
        ("[192.0.2.1", False),
    ],
)
def test_only_a_page_opened_at_home_has_the_code(host: str, shown: bool) -> None:
    """A website can point its name at this server (DNS rebinding)."""

    async def main() -> bytes:
        def status() -> Status:
            return Status(
                None, True, None, "x", False, pin="031-45-154", uri="X-HM://0023ISYWY7OSX"
            )

        server = StatusServer(status, lambda: True)
        port = await server.start("127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(f"GET / HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
        data = await reader.read()
        writer.close()
        await server.close()
        return data

    page = run(main, 10)
    assert (b"031-45-154" in page) is shown
    assert (b'class="qr"' in page) is shown
    assert (b"only shows when" in page) is not shown


def test_the_page_has_room_for_only_so_many(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(status_module, "MAX_CONNECTIONS", 3)
    monkeypatch.setattr(status_module, "REQUEST_TIMEOUT", 0.3)

    async def main() -> None:
        status = Status(None, True, None, "x", True)
        server = StatusServer(lambda: status, lambda: True)
        port = await server.start("127.0.0.1", 0)
        silent = [await asyncio.open_connection("127.0.0.1", port) for _ in range(5)]
        await asyncio.sleep(0.1)
        assert len(server._open) == 3
        # The silent ones are sent away, and the page works again.
        await until(lambda: len(server._open) == 0, 5)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET /healthz HTTP/1.1\r\n\r\n")
        assert (await reader.read()).endswith(b"ok\n")
        for _, other in [*silent, (reader, writer)]:
            other.close()
        await server.close()

    run(main, 10)


def test_json_covers_what_the_homekit_library_uses() -> None:
    """Fails if an update of HAP-python needs more of orjson than hap_json has."""
    import pyhap

    used = {
        name
        for file in Path(pyhap.__file__).parent.rglob("*.py")
        for name in re.findall(r"\borjson\.(\w+)", file.read_text())
    }
    assert used
    assert used <= vars(importlib.import_module("orjson")).keys()


def test_json_for_the_homekit_library() -> None:
    orjson = importlib.import_module("orjson")

    assert orjson.__spec__ is None, "the real orjson must not be loaded"
    assert orjson.dumps({"b": [1, 2], "a": "Einfahrt ü"}, option=orjson.OPT_SORT_KEYS) == (
        '{"a":"Einfahrt ü","b":[1,2]}'.encode()
    )
    assert orjson.loads(b'{"value":true}') == {"value": True}


def test_a_damaged_file_is_replaced_by_its_copy(tmp_path: Path) -> None:
    path = tmp_path / "cameras.json"
    known = Registry(path).remember("a", "Yard", "G5", "AA", False)
    path.write_text('{"cameras": {"a"')
    assert Registry(path).known == {"a": known}
    assert (tmp_path / "cameras.json.damaged").exists()
    assert path.stat().st_mode & 0o777 == 0o600

    path.write_text("")
    (tmp_path / "cameras.json.bak").write_text("{}")
    with pytest.raises(statefile.StateError, match=r"cameras\.json"):
        Registry(path)


def test_a_missing_file_does_not_make_a_new_bridge(tmp_path: Path) -> None:
    path = tmp_path / "cameras.json"
    known = Registry(path).remember("a", "Yard", "G5", "AA", False)
    path.unlink()
    assert Registry(path).known == {"a": known}
    assert path.exists()


def test_an_older_version_can_read_the_cameras(tmp_path: Path) -> None:
    path = tmp_path / "cameras.json"
    known = Registry(path).remember("a", "Yard", "G5", "AA", False)
    data = json.loads(path.read_text())
    data["cameras"]["a"]["later"] = 1
    path.write_text(json.dumps(data))
    assert Registry(path).known == {"a": known}
    assert not (tmp_path / "cameras.json.damaged").exists()


def test_a_full_disk_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "cameras.json"
    registry = Registry(path)
    known = registry.remember("a", "Yard", "G5", "AA", False)

    def full(descriptor: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", full)
    with pytest.raises(OSError, match="No space"):
        registry.remember("b", "Door", "G5", "BB", False)
    with pytest.raises(OSError, match="No space"):
        registry.forget("a")
    assert registry.known == {"a": known} == Registry(path).known


def test_a_kill_while_writing_never_damages_a_file(tmp_path: Path) -> None:
    path = tmp_path / "homekit.state"
    code = f"""
from datetime import UTC, datetime
from pathlib import Path
from homekit_cameras import statefile
import itertools
for n in itertools.count():
    statefile.write(Path({str(path)!r}), str(n % 10) * 200000)
"""
    for turn in range(12):
        writer = subprocess.Popen([sys.executable, "-c", code])
        while not path.exists():
            time.sleep(0.01)
        time.sleep(0.15 + turn * 0.007)
        writer.kill()
        writer.wait()
        for file in (path, tmp_path / "homekit.state.bak"):
            text = file.read_text() if file.exists() else "0" * 200000
            assert len(text) == 200000
            assert len(set(text)) == 1


def test_the_page_says_when_a_port_is_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        for name, value in {
            "UNVR_HOST": "127.0.0.1",
            "UNVR_API_KEY": "key",
            "HOMEKIT_ADDRESS": "127.0.0.1",
            "HOMEKIT_ADVERTISE": "false",
            "HOMEKIT_PORT": str(other.getsockname()[1]),
            "DATA_PATH": str(tmp_path),
        }.items():
            monkeypatch.setenv(name, value)
        with pytest.raises(SystemExit, match=r"address already in use.*HOMEKIT_PORT"):
            app_module.main()


def test_an_address_of_another_computer_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UNVR_HOST", "127.0.0.1")
    monkeypatch.setenv("UNVR_API_KEY", "key")
    monkeypatch.setenv("DATA_PATH", str(tmp_path))
    monkeypatch.setenv("HOMEKIT_ADDRESS", "192.0.2.77")
    with pytest.raises(SystemExit, match=r"HOMEKIT_ADDRESS is 192\.0\.2\.77.*does not have"):
        app_module.main()


def test_a_new_server_address_ends_the_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert app_module.is_local("127.0.0.1")
    assert app_module.is_local("::1") or not socket.has_ipv6
    assert not app_module.is_local("192.0.2.1")
    monkeypatch.setattr(app_module, "ADDRESS_CHECK", 0.02)
    looks = iter([True, False, True, False, False, False])
    monkeypatch.setattr(app_module, "is_local", lambda address: next(looks))

    async def main() -> None:
        app = App(
            Config(
                "127.0.0.1",
                "key",
                unvr_port=1,
                homekit_address="127.0.0.1",
                homekit_port=free_port(),
                advertise=False,
                status_host="127.0.0.1",
                status_port=free_port(),
                data_path=tmp_path,
            )
        )
        with pytest.raises(app_module.AddressGone, match=r"127\.0\.0\.1"):
            await app.run(asyncio.Event())

    run(main, 20)


def test_settings_reach_known_cameras_at_the_start(tmp_path: Path) -> None:
    """Even while the console is down, and without a second restart."""
    registry = Registry(tmp_path / "cameras.json")
    for camera_id, name in (("a", "Yard"), ("b", "Door"), ("c", "Drive")):
        registry.remember(camera_id, name, "G5", "AA", False)
    settings = {
        "UNVR_HOST": "127.0.0.1",
        "UNVR_PORT": "1",
        "UNVR_API_KEY": "key",
        "EXCLUDE_CAMERAS": "yard",
        "DOORBELL_CAMERAS": "Door",
        "HOMEKIT_ADDRESS": "127.0.0.1",
        "HOMEKIT_PORT": str(free_port()),
        "HOMEKIT_ADVERTISE": "false",
        "STATUS_HOST": "127.0.0.1",
        "STATUS_PORT": str(free_port()),
        "DATA_PATH": str(tmp_path),
    }

    async def main() -> None:
        app = App(Config.from_env(settings))
        stop = asyncio.Event()
        task = asyncio.create_task(app.run(stop))
        await until(app._healthy)
        accessories = app._homekit.accessories
        assert accessories.keys() == {"b", "c"}
        assert accessories["b"].get_service("Doorbell") is not None
        assert accessories["c"].get_service("Doorbell") is None
        await until((tmp_path / "homekit.state.bak").exists)
        stop.set()
        await task

    run(main, 20)
    assert not Registry(tmp_path / "cameras.json").known["a"].present


KEY = bytes(range(30))


@contextlib.contextmanager
def fake_phone() -> Iterator[tuple[socket.socket, SrtpTarget]]:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as phone:
        phone.bind(("127.0.0.1", 0))
        phone.setblocking(False)
        port = phone.getsockname()[1]
        yield phone, SrtpTarget("127.0.0.1", port, base64.b64encode(KEY).decode(), 7, 99)


def rtp(number: int, time: int, size: int = 100) -> bytes:
    return struct.pack("!BBHII", 0x80, 99, number, time, 7) + bytes(size)


def test_video_is_sent_evenly_and_complete() -> None:
    async def main() -> tuple[list[bytes], float]:
        with fake_phone() as (phone, target):
            pacer = Pacer(target)
            path = pacer.feed().video_url.removeprefix("unix:")
            loop = asyncio.get_running_loop()

            def burst() -> None:
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
                    for number in range(320):
                        sender.sendto(rtp(number, 0, ffmpeg.MAX_RTP_PACKET - 12), path)

            start = loop.time()
            sending = asyncio.create_task(asyncio.to_thread(burst))
            got = [await loop.sock_recv(phone, 2048) for _ in range(321)]
            took = loop.time() - start
            await sending
            await pacer.close()
            assert not Path(path).parent.exists()
            return got, took

    packets, took = run(main, 10)
    assert took >= 0.08
    policy = pylibsrtp.Policy(key=KEY, ssrc_type=pylibsrtp.Policy.SSRC_ANY_INBOUND)
    session = pylibsrtp.Session(policy)
    numbers = [struct.unpack("!H", session.unprotect(p)[2:4])[0] for p in packets if p[1] == 99]
    assert numbers == list(range(320))


def test_a_second_ffmpeg_takes_over_without_a_break() -> None:
    async def main() -> None:
        policy = pylibsrtp.Policy(key=KEY, ssrc_type=pylibsrtp.Policy.SSRC_ANY_INBOUND)
        session = pylibsrtp.Session(policy)
        loop = asyncio.get_running_loop()
        with (
            fake_phone() as (phone, target),
            socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender,
        ):
            pacer = Pacer(target, replace(target, ssrc=8))

            def give(url: str, packet: bytes) -> None:
                sender.sendto(packet, url.removeprefix("unix:"))

            reports = []

            async def get() -> tuple[int, int]:
                while (data := await loop.sock_recv(phone, 2048))[1] == 200:
                    reports.append(struct.unpack_from("!QI", session.unprotect_rtcp(data), 8))
                number, time = struct.unpack_from("!HI", session.unprotect(data), 2)
                return number, time

            def began(time: int) -> bytes:
                # As from ffmpeg half a second after its clock began.
                half = CLOCKS[time < 1000] // 2
                clock = (NTP_EPOCH + ffmpeg.CLOCK_START // 10**6 << 32) + (1 << 31)
                return struct.pack("!BBHIQIII", 0x80, 200, 6, 7, clock, time + half, 1, 1)

            first, second = pacer.feed(), pacer.feed()
            give(first.video_url, began(4294877000))
            # The sound began at the same moment, but its video came 1 s later.
            give(first.audio_url, began(100))
            give(first.audio_url, rtp(1, 100))
            await get()
            give(first.video_url, rtp(65535, 4294967000))
            assert await get() == (65535, 4294967000)
            # The sound and the reports of the second wait for its video.
            give(second.audio_url, began(1))
            give(second.audio_url, rtp(1, 1))
            give(second.video_url, began(5000))
            await asyncio.sleep(0.1)
            assert not second.live.is_set()

            give(second.video_url, rtp(500, 5000))
            number, time = await get()
            assert number == 0
            # The clock went on for about 0.1 s, past its overflow.
            passed = (time - 4294967000) % (1 << 32)
            assert 9000 <= passed <= 30000
            give(first.video_url, rtp(0, 9))
            give(second.video_url, rtp(501, 5300))
            assert await get() == (1, time + 300)
            (sound_clock, sound_time), (video_clock, video_time) = reports[:2]
            assert reports[2][1] == time, "a new feed reports at once"
            assert (sound_time, video_time) == (100, 4294967000)
            assert (video_clock - sound_clock) / (1 << 32) == pytest.approx(1, abs=0.001)
            await pacer.close()

    run(main, 10)
