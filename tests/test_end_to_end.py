"""The whole app between a fake console and a real HomeKit controller."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import struct
import subprocess
import time
import urllib.request
from base64 import b64encode
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from statistics import median
from typing import TYPE_CHECKING, Any

import controller as home
import pylibsrtp
import pytest
from conftest import Running, free_port, make_config, patience, run, running, until
from controller import Controller, PairingRefused, pair
from fake_protect import FakeProtect

from homekit_cameras import app as app_module
from homekit_cameras import ffmpeg, homekit
from homekit_cameras import video as video_module
from homekit_cameras.pacer import Pacer
from homekit_cameras.relay import RtspRelay
from homekit_cameras.streams import Choice
from homekit_cameras.tls import Trust

if TYPE_CHECKING:
    # Not there in older versions, which upgrade_check.sh also runs.
    from homekit_cameras.live import LiveView

pytestmark = pytest.mark.integration


async def probe_frames(data: bytes) -> list[dict[str, Any]]:
    """Decode a video file and return its streams with frame counts."""
    process = await asyncio.create_subprocess_exec(
        *("ffprobe", "-v", "error", "-count_frames", "-show_streams", "-of", "json", "pipe:0"),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    output, errors = await process.communicate(data)
    assert not errors, errors.decode()
    streams: list[dict[str, Any]] = json.loads(output)["streams"]
    return streams


async def watch(
    folder: Path, video_port: int, audio_port: int, keys: tuple[bytes, bytes], seconds: int = 5
) -> dict[str, int]:
    """Receive and decode a live view like a phone; return frames by kind.

    The picture starts at the camera's next keyframe, so also return its rate.
    """
    suite = "AES_CM_128_HMAC_SHA1_80"
    sdp = folder / f"{video_port}.sdp"
    sdp.write_text(
        "v=0\no=- 0 0 IN IP4 127.0.0.1\ns=-\nc=IN IP4 127.0.0.1\nt=0 0\n"
        f"m=video {video_port} RTP/SAVP 99\na=rtpmap:99 H264/90000\n"
        f"a=fmtp:99 packetization-mode=1\na=crypto:1 {suite} inline:{b64encode(keys[0]).decode()}\n"
        f"m=audio {audio_port} RTP/SAVP 110\na=rtpmap:110 opus/48000/2\n"
        f"a=crypto:1 {suite} inline:{b64encode(keys[1]).decode()}\n"
    )
    process = await asyncio.create_subprocess_exec(
        *("ffmpeg", "-hide_banner", "-loglevel", "error"),
        *("-protocol_whitelist", "file,udp,rtp,srtp,crypto", "-i", str(sdp)),
        *("-t", str(seconds), "-map", "0:v", "-map", "0:a"),
        *("-fps_mode", "passthrough", "-f", "framemd5", "-"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(seconds + 15):
            output, _ = await process.communicate()
    except TimeoutError:
        process.kill()
        output, errors = await process.communicate()
        pytest.fail(f"No live view arrived: {errors.decode()[-500:]}")
    lines = [line for line in output.decode().splitlines() if not line.startswith("#")]
    found = re.search(r"#tb 0: 1/(\d+)", output.decode())
    assert found is not None
    # ffmpeg shows the first picture early, so it does not count for the rate.
    times = [int(line.split(",")[2]) for line in lines if line.startswith("0,")][1:]
    assert len(times) > 1, "No video arrived"
    return {
        # The median, because the test clips have a gap where they start over.
        "fps": round(int(found[1]) / median(b - a for a, b in pairwise(times))),
        "video": sum(line.startswith("0,") for line in lines),
        "audio": sum(line.startswith("1,") for line in lines),
    }


async def pair_and_connect(app: Running) -> Controller:
    port = app.config.homekit_port
    identity = await pair("127.0.0.1", port, app.app._homekit.pin)
    phone = Controller(identity)
    await phone.connect("127.0.0.1", port)
    return phone


def streams_known(app: Running) -> bool:
    videos = app.app._videos.values()
    return len(videos) == 3 and all(len(v.streams) == 3 for v in videos)


async def fetch(url: str) -> str:
    def get() -> str:
        with urllib.request.urlopen(url, timeout=5) as response:
            return str(response.read().decode())

    return await asyncio.to_thread(get)


def test_everything_apple_home_does(
    media_folder: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="homekit_cameras")

    async def main() -> None:
        fake = FakeProtect(media_folder)
        await fake.start()
        config = make_config(fake, tmp_path, recording=True)
        page = f"http://127.0.0.1:{config.status_port}"
        async with running(fake, config) as app:
            await until(lambda: streams_known(app), 40)

            # The page shows the pairing code only until someone has paired.
            pin = app.app._homekit.pin
            assert pin in await fetch(page)
            with pytest.raises(PairingRefused):
                await pair("127.0.0.1", config.homekit_port, "000-00-001")
            assert "the phone sent a wrong code" in caplog.text
            phone = await pair_and_connect(app)
            after = await fetch(page) + await fetch(f"{page}/status.json")
            assert pin not in after
            assert config.api_key not in after
            assert await fetch(f"{page}/healthz") == "ok\n"

            cameras = await phone.accessories()
            assert {"Test Yard", "Test Drive", "Test Door"} < cameras.keys()
            yard, drive, door = (cameras[n] for n in ("Test Yard", "Test Drive", "Test Door"))
            assert door.has(home.DOORBELL)
            assert not yard.has(home.DOORBELL)

            status, image = await phone.snapshot(yard, 640, 360)
            assert status == 200
            (picture,) = await probe_frames(image)
            assert (picture["codec_name"], picture["width"]) == ("mjpeg", 640)

            # Only a stream that fits is copied. From away the app keeps to the
            # bit rate that was asked for. The full frame rate always arrives.
            for camera, audio_ms, how in (
                (yard, 20, "converted with up to 8000 kbit/s"),
                (drive, 20, "converted with up to 8000 kbit/s"),
                (door, 20, "high copied"),
                (door, 60, "(away: sound as from away), high converted with up to 800 kbit/s"),
            ):
                caplog.clear()
                ports = free_port(), free_port()
                keys = os.urandom(30), os.urandom(30)
                # Phone and app share an address here, so the phone takes its
                # ports first. The app then goes without the viewer check.
                watching = asyncio.create_task(watch(tmp_path, *ports, keys))
                await asyncio.sleep(1)
                live = await phone.start_live(
                    camera,
                    address="127.0.0.1",
                    video_port=ports[0],
                    audio_port=ports[1],
                    keys=keys,
                    audio_ms=audio_ms,
                )
                frames = await watching
                await live.stop()
                assert how in caplog.text
                # The camera starts with a keyframe after 2 s. Less than this means that
                # the picture lags behind the sound.
                assert frames["video"] >= 60, frames
                assert frames["fps"] == 30, frames
                assert frames["audio"] >= 50, frames
            await until(lambda: not any(v.live_views for v in app.app._videos.values()))

            # Motion starts and ends, and the doorbell rings.
            motion = yard.find(home.MOTION, home.DETECTED)
            await phone.client.subscribe(yard.aid, motion)
            ids = {c.name: c.id for c in fake.cameras.values()}
            fake.event(ids["Test Yard"], "motion", "event1")
            await phone.client.wait_event(yard.aid, motion, True)
            fake.event(ids["Test Yard"], "motion", "event1", "update", end=True)
            await phone.client.wait_event(yard.aid, motion, False)
            button = door.find(home.DOORBELL, home.PRESSED)
            await phone.client.subscribe(door.aid, button)
            fake.event(ids["Test Door"], "ring", "event2")
            await phone.client.wait_event(door.aid, button, 0)

            # Recordings start with buffered video, copied or converted.
            for camera, size, how in (
                (door, (1920, 1080, 30), "copied"),
                (yard, (1280, 720, 30), "converted"),
                (drive, (1920, 1080, 30), "converted"),
            ):
                caplog.clear()
                await phone.enable_recording(camera, size)
                video = app.app._videos[ids[camera.value(home.INFORMATION, home.NAME)]]
                await until(lambda video=video: video.buffer.filled)  # type: ignore[misc]
                await asyncio.sleep(3)
                recording = await phone.record(camera, 8, fragments=2)
                assert how in caplog.text
                assert recording.kinds[0] == "mediaInitialization"
                assert recording.kinds.count("mediaFragment") >= 2
                assert recording.first_media_after is not None
                assert recording.first_media_after < 5 * patience()
                picture, sound = await probe_frames(recording.data)
                assert picture["codec_name"] == "h264"
                assert picture["height"] == size[1]
                # More than 8 s cannot arrive live, so this proves the buffer.
                assert int(picture["nb_read_frames"]) >= 120
                assert picture["r_frame_rate"] == "30/1"
                assert sound["codec_name"] == "aac"
            await phone.close()
        await fake.stop()

    run(main, 150)


def test_console_outage(media_folder: Path, tmp_path: Path) -> None:
    """Cameras, pairing and recording survive a lost console and a restart."""

    async def main() -> None:
        fake = FakeProtect(media_folder)
        await fake.start()
        config = make_config(fake, tmp_path, recording=True)
        async with running(fake, config) as app:
            await until(lambda: streams_known(app), 40)
            phone = await pair_and_connect(app)
            before = await phone.accessories()
            yard = before["Test Yard"]
            await phone.enable_recording(yard, (1280, 720, 30))
            video = app.app._videos[next(iter(fake.cameras))]
            await until(lambda: video.buffer.filled)
            motion = yard.find(home.MOTION, home.DETECTED)
            await phone.client.subscribe(yard.aid, motion)
            fake.event(next(iter(fake.cameras)), "motion", "event1")
            await phone.client.wait_event(yard.aid, motion, True)

            await fake.stop()
            await until(lambda: not app.app._hub.connected)
            # Motion does not hang when its end can no longer arrive.
            await phone.client.wait_event(yard.aid, motion, False)
            await until(lambda: not video.buffer.filled)
            assert (await phone.accessories()).keys() == before.keys()

            await fake.start()
            await until(lambda: app.app._hub.connected, 30)
            await until(lambda: video.buffer.filled, 40)
            fake.event(next(iter(fake.cameras)), "motion", "event2")
            await phone.client.wait_event(yard.aid, motion, True)
            await phone.close()

        # A new start without the console: same pairing, cameras and settings.
        await fake.stop()
        async with running(fake, config) as app:
            await until(lambda: app.app._healthy())
            await phone_again(phone, config.homekit_port)
            after = await phone.accessories()
            assert {n: a.aid for n, a in after.items()} == {n: a.aid for n, a in before.items()}
            assert after["Test Yard"].services[0] == before["Test Yard"].services[0]
            status, _ = await phone.snapshot(after["Test Yard"], 640, 360)
            assert status != 200
            await fake.start()
            video = app.app._videos[next(iter(fake.cameras))]
            await until(lambda: video.buffer.filled, 60)
            recording = await phone.record(after["Test Yard"], 8, fragments=2)
            assert recording.kinds.count("mediaFragment") >= 2
            await phone.close()
        await fake.stop()

    run(main, 100)


def test_picture_quality_notices(
    media_folder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_module, "PROBE_RETRY", 1.0)
    # So slow that no computer keeps up.
    monkeypatch.setattr(ffmpeg, "PRESETS", ("placebo",))

    async def main() -> None:
        fake = FakeProtect(media_folder)
        await fake.start()
        find = fake.rtsp._find_clip
        yard_id = next(iter(fake.cameras))
        high = fake.cameras[yard_id].token("high")
        fake.rtsp._find_clip = lambda url: None if high in url else find(url)
        async with running(fake, make_config(fake, tmp_path, recording=True)) as app:
            await until(lambda: len(app.app._videos) == 3)
            video = app.app._videos[yard_id]
            await until(lambda: len(video.streams) == 2, 40)
            assert video.notice == "The high stream is not available, using medium"
            phone = await pair_and_connect(app)
            yard = (await phone.accessories())["Test Yard"]
            await phone.enable_recording(yard, (1920, 1080, 30))
            await until(lambda: video.buffer.filled, 40)
            assert video._buffered is not None
            assert video._buffered[0] == "medium"

            # The buffer moves to the sharp stream once it is back.
            fake.rtsp._find_clip = find
            await until(lambda: video._buffered and video._buffered[0] == "high", 40)
            await until(lambda: video.buffer.filled, 30)
            assert video.notice is None

            live = await phone.start_live(
                yard, address="127.0.0.1", video_port=free_port(), audio_port=free_port()
            )
            await until(lambda: "live view fell" in (video.notice or ""), 25)
            assert "too slow" in await fetch(f"http://127.0.0.1:{app.config.status_port}")
            await live.stop()
            await phone.close()
        await fake.stop()

    run(main, 100)


@pytest.mark.parametrize("kind", ["copied", "converted", "open stream"])
def test_picture_and_sound_share_a_clock(media_folder: Path, kind: str) -> None:
    """The reports of a real ffmpeg, which joins the camera between keyframes."""
    copy, warm = kind == "copied", kind == "open stream"

    from homekit_cameras.pacer import NTP_EPOCH
    from homekit_cameras.warm import WarmStream

    async def main() -> None:
        fake = FakeProtect(media_folder)
        await fake.start()
        # The door, or for the open stream the small HEVC one.
        camera = fake.cameras[f"66d025b301ebc903e800000{2 if warm else 3}"]
        quality = "low" if warm else "high"
        camera.enabled = {quality}
        if warm:
            fake.rtsp.broadcasts = {}
        relay = RtspRelay(Trust(fake.host, fake.stream_port, fake.fingerprint, ""))
        await relay.start()
        real_url = fake._url(camera, quality)
        info = await ffmpeg.probe(relay.local_url(real_url))
        url = relay.local_url(real_url)
        stream = WarmStream(lambda: "Drive", lambda: real_url)
        if warm:
            stream.start(relay)
            await until(lambda: stream.has(real_url))
            # A second after a keyframe, so that there is something to skip.
            await until(lambda: stream._picture_at == 0)
            await asyncio.sleep(1)
            url = stream.local_url()
        loop = asyncio.get_running_loop()
        key = bytes(range(30))
        with (
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as video,
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as audio,
        ):
            targets = []
            for ssrc, sock in enumerate((video, audio), 1):
                sock.bind(("127.0.0.1", 0))
                sock.setblocking(False)
                port = sock.getsockname()[1]
                targets.append(
                    ffmpeg.SrtpTarget("127.0.0.1", port, b64encode(key).decode(), ssrc, 99)
                )
            # Small, so that a busy computer keeps up with the conversion.
            size = (1920, 1080) if copy else (640, 360)
            request = ffmpeg.LiveRequest(
                *(*size, 30, 4000, "high", "4.0", 1378), video=targets[0], audio=targets[1]
            )
            pacer = Pacer(*targets)
            feed = pacer.feed()
            choice = Choice(quality, info, copy)
            urls = feed.video_url, feed.audio_url
            process = await ffmpeg.Process.start(
                ffmpeg.live_command(url, choice, request, *urls, warm=warm), "test"
            )

            async def delay(sock: socket.socket, rate: int) -> float:
                """Return how old the packets are by the reports when they arrive.

                A busy computer delivers some late, but none too early. So the
                most punctual one counts.
                """
                policy = pylibsrtp.Policy(key=key, ssrc_type=pylibsrtp.Policy.SSRC_ANY_INBOUND)
                session = pylibsrtp.Session(policy)
                until_then = loop.time() + 6
                packets: list[tuple[float, int]] = []
                report = (0, 0)
                while loop.time() < until_then:
                    data = await loop.sock_recv(sock, 2048)
                    if data[1] == 200:
                        report = struct.unpack_from("!QI", session.unprotect_rtcp(data), 8)
                    else:
                        packets.append((time.time(), struct.unpack_from("!I", data, 4)[0]))
                clock, stamp = report

                def age(when: float, rtp_time: int) -> float:
                    since = ((rtp_time - stamp + (1 << 31)) % (1 << 32) - (1 << 31)) / rate
                    return when + NTP_EPOCH - clock / (1 << 32) - since

                return min(age(*packet) for packet in packets)

            seen, heard = await asyncio.gather(delay(video, 90000), delay(audio, 48000))
            print(f"picture {seen:.2f} s old, sound {heard:.2f} s old")
            await process.stop()
            await pacer.close()
        await stream.close()
        await relay.close()
        await fake.stop()
        # Converting takes its time on a busy computer.
        assert abs(seen - heard) < (0.3 if copy else 0.3 * patience())

    run(main, 40)


def idle(fake: FakeProtect) -> bool:
    """Whether nothing reads a camera: no ffmpeg of ours and no stream."""
    children = Path(f"/proc/self/task/{os.getpid()}/children").read_text().split()
    commands = [Path(f"/proc/{pid}/cmdline").read_text() for pid in children]
    return not fake.rtsp.sessions and not any("ff" in c for c in commands)


def test_without_recording_nothing_runs_until_someone_watches(
    media_folder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An old look at a stream must not lead to a new one.
    monkeypatch.setattr(video_module, "STREAM_AGE", 0.5)
    monkeypatch.setattr(app_module, "PROBE_CHECK", 0.5)

    async def main() -> None:
        fake = FakeProtect(media_folder)
        await fake.start()
        async with running(fake, make_config(fake, tmp_path)) as app:
            await until(lambda: streams_known(app), 40)
            phone = await pair_and_connect(app)
            cameras = await phone.accessories()
            yard, door = cameras["Test Yard"], cameras["Test Door"]
            assert not yard.has(home.RECORDING)
            assert not yard.has(home.TRANSPORT)
            assert door.has(home.DOORBELL)
            await until(lambda: idle(fake))
            for _ in range(20):
                await asyncio.sleep(0.1)
                assert idle(fake)

            motion = yard.find(home.MOTION, home.DETECTED)
            await phone.client.subscribe(yard.aid, motion)
            yard_id = next(iter(fake.cameras))
            fake.event(yard_id, "motion", "event1")
            await phone.client.wait_event(yard.aid, motion, True)
            # A camera that was away needs no new look either.
            fake.set_state(yard_id, "DISCONNECTED")
            await asyncio.sleep(0.5)
            fake.set_state(yard_id, "CONNECTED")
            await asyncio.sleep(1)
            assert idle(fake)

            # Someone changed the codec in Protect: the next view notices it.
            high = fake.cameras[yard_id].clips["high"]
            fake.cameras[yard_id].clips["high"] = replace(high, codec="hevc")
            live = await phone.start_live(
                yard, address="127.0.0.1", video_port=free_port(), audio_port=free_port()
            )
            video = app.app._videos[yard_id]
            await until(lambda: video.live_views == 1)
            assert video.streams["high"].codec == "hevc"
            assert not idle(fake)
            await live.stop()
            await until(lambda: idle(fake), 10)
            await phone.close()
        await fake.stop()

    run(main, 60)


async def phone_again(phone: Controller, port: int) -> None:
    phone.client = type(phone.client)(phone.client.identity)
    await phone.connect("127.0.0.1", port)


def test_live_view_ends_when_the_phone_is_gone(
    media_folder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(homekit, "VIEWER_TIMEOUT", 3.0)

    async def main() -> None:
        fake = FakeProtect(media_folder)
        await fake.start()
        async with running(fake, make_config(fake, tmp_path, recording=True)) as app:
            await until(lambda: streams_known(app), 40)
            phone = await pair_and_connect(app)
            yard = (await phone.accessories())["Test Yard"]
            video = app.app._videos[next(iter(fake.cameras))]
            await phone.start_live(
                yard, address="127.0.0.2", video_port=free_port(), audio_port=free_port()
            )
            await until(lambda: video.live_views == 1)
            await until(lambda: video.live_views == 0, 10)

            # Closing a view while it still starts must not leave it running.
            views: list[LiveView] = []
            start = video.live

            async def slow(*args: Any) -> LiveView:
                await asyncio.sleep(1)
                views.append(await start(*args))
                return views[-1]

            monkeypatch.setattr(video, "live", slow)
            session = await phone.start_live(
                yard, address="127.0.0.2", video_port=free_port(), audio_port=free_port()
            )
            await session.stop()
            await until(
                lambda: views and views[0]._processes[0]._process.returncode is not None,
                10,
            )
            assert video.live_views == 0
            accessory = next(iter(app.app._homekit.accessories.values()))
            # The end of ffmpeg is not yet the end of closing the view.
            await until(lambda: set(accessory._streaming_status) == {b"\x00"}, 5)
            await phone.close()
        await fake.stop()

    run(main, 80)


def test_a_hanging_console_does_not_hold_up_pairing(
    media_folder: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The phone gets its answers while the console accepts requests and stays silent."""
    monkeypatch.setattr(video_module, "SNAPSHOT_TIMEOUT", 3.0)
    caplog.set_level(logging.INFO, logger="homekit_cameras")

    async def main() -> None:
        fake = FakeProtect(media_folder)
        await fake.start()
        next(iter(fake.cameras.values())).state = "DISCONNECTED"
        async with running(fake, make_config(fake, tmp_path)) as app:
            await until(lambda: len(app.app._homekit.accessories) == 3)
            fake.hang()
            began = time.monotonic()
            phone = await pair_and_connect(app)
            accessories = await phone.accessories()
            assert len(accessories) == 4
            assert app.app._homekit.paired
            assert time.monotonic() - began < 3

            assert "Pairing: a phone started" in caplog.text
            assert "Pairing: done" in caplog.text

            # A picture that does not come must not hold up another connection,
            # and its own only for a moment.
            asked = time.monotonic()
            picture = asyncio.create_task(phone.snapshot(accessories["Test Drive"], 640, 360))
            await asyncio.sleep(0.5)
            began = time.monotonic()
            other = Controller(phone.client.identity)
            await other.connect("127.0.0.1", app.config.homekit_port)
            assert len(await other.accessories()) == 4
            assert time.monotonic() - began < 1
            status, _ = await picture
            assert status != 200
            assert time.monotonic() - asked < 5
            assert len(await phone.accessories()) == 4
            await other.close()
            await phone.close()
        await fake.stop()

    run(main, 60)


def test_an_open_stream_starts_a_view_at_once(
    media_folder: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="homekit_cameras")

    async def main() -> None:
        fake = FakeProtect(media_folder)
        await fake.start()
        fake.rtsp.broadcasts = {}
        config = replace(make_config(fake, tmp_path), instant_start=True)
        async with running(fake, config) as app:
            await until(lambda: streams_known(app), 60)
            videos = list(app.app._videos.values())
            await until(lambda: all(video._is_warm("high") for video in videos), 30)
            await until(lambda: len(fake.rtsp.sessions) == 3)
            assert not ffmpegs(), "nothing is converted while nobody watches"
            phone = await pair_and_connect(app)
            yard = (await phone.accessories())["Test Yard"]

            ports, keys = (free_port(), free_port()), (os.urandom(30), os.urandom(30))
            watching = asyncio.create_task(watch(tmp_path, *ports, keys, 8))
            await asyncio.sleep(1)
            live = await phone.start_live(
                yard, address="127.0.0.1", video_port=ports[0], audio_port=ports[1], keys=keys
            )
            pacer = app.app._homekit.accessories[videos[0].camera_id]
            await until(lambda: pacer._views)
            (session,) = pacer._views.values()
            await until(lambda: session.view._pacer.still_for is not None)
            assert len(fake.rtsp.sessions) == 3, "the view reads the open stream"
            await asyncio.sleep(3)

            # The console drops all streams. The view goes on with a new one.
            for connection in list(fake.rtsp.sessions):
                await connection.close()
            frames = await watching
            assert frames["fps"] == 30, frames
            assert frames["audio"] > 100, frames
            assert "starting it again" in caplog.text
            await until(lambda: all(video._is_warm("high") for video in videos), 30)
            await live.stop()
            await until(lambda: not ffmpegs())
            await until(lambda: len(fake.rtsp.sessions) == 3)
            await phone.close()
        await until(lambda: not fake.rtsp.sessions)
        await fake.stop()
        assert idle(fake), "what is left here would disturb the next tests"

    run(main, 150)


def ffmpegs() -> list[str]:
    """Return the commands of the app that run; the cameras' own end in datagrams too."""
    children = Path(f"/proc/self/task/{os.getpid()}/children").read_text().split()
    commands = [Path(f"/proc/{pid}/cmdline").read_text().replace("\0", " ") for pid in children]
    return [c for c in commands if "rtsp://127.0.0.1" in c]
