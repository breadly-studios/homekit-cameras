"""Which stream a camera uses while streams fail, return and get better."""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from conftest import run, until

from homekit_cameras import ffmpeg, recorder
from homekit_cameras import video as video_module
from homekit_cameras.config import Config
from homekit_cameras.ffmpeg import FfmpegError, LiveRequest, Process, SrtpTarget
from homekit_cameras.hub import CameraState, Hub
from homekit_cameras.live import Wish
from homekit_cameras.pacer import Pacer
from homekit_cameras.protect import CONNECTED, Camera, ProtectError
from homekit_cameras.recorder import Fragment, Prebuffer
from homekit_cameras.relay import RtspRelay
from homekit_cameras.streams import StreamInfo
from homekit_cameras.video import CameraVideo

HIGH = StreamInfo("h264", 1920, 1080, 30, "High", True)
MEDIUM = StreamInfo("h264", 1280, 720, 30, "High", True)
SOURCE = ("rtsp://x/high", HIGH)


class Streams:
    """Stands in for ffprobe; a stream without an entry does not work."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **working: StreamInfo) -> None:
        self.working = working
        self.measuring = asyncio.Event()
        self.measuring.set()
        monkeypatch.setattr(ffmpeg, "probe", self._probe)
        monkeypatch.setattr(ffmpeg, "keyframe_interval", self._keyframe_interval)

    async def _probe(self, url: str) -> StreamInfo:
        if (info := self.working.get(url)) is None:
            raise FfmpegError("No data")
        return info

    async def _keyframe_interval(self, url: str) -> float:
        await self.measuring.wait()
        return 2.0


def make_video(config: Config | None = None) -> CameraVideo:
    camera = Camera("a", "Yard", CONNECTED, "G5", "AA", True, True, True, False, False)
    state = CameraState(camera, {"high": "high", "medium": "medium"})
    hub = cast(Hub, SimpleNamespace(states={"a": state}, connected=True))

    async def describe(url: str) -> None:
        return None

    relay = cast(
        RtspRelay, SimpleNamespace(local_url=lambda url: url, last_error=None, describe=describe)
    )
    return CameraVideo("a", "Yard", hub, relay, config or Config("192.0.2.1", "key"))


def test_a_stream_that_stops_working_is_given_up(monkeypatch: pytest.MonkeyPatch) -> None:
    async def main() -> None:
        streams = Streams(monkeypatch, high=HIGH, medium=MEDIUM)
        video = make_video()
        await video.probe()
        assert (await video._find_source())[0] == "high"
        assert video.probed
        assert video.notice is None

        del streams.working["high"]
        video._looked.clear()
        await video.probe()
        assert (await video._find_source())[0] == "medium"
        assert video.notice == "The high stream is not available, using medium"
        assert not video.probed, "it must be looked at again soon"

        streams.working["high"] = HIGH
        await video.probe()
        assert (await video._find_source())[0] == "high"
        assert video.notice is None

    run(main, 5)


def test_the_buffer_moves_up_only_when_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    async def main() -> None:
        streams = Streams(monkeypatch, medium=MEDIUM)
        video = make_video()
        switches: list[Callable[[], recorder.Source]] = []
        monkeypatch.setattr(Prebuffer, "running", True)
        monkeypatch.setattr(video.buffer, "renew", switches.append)
        assert (await video._buffer_source())[0] == "medium"

        streams.working["high"] = HIGH
        streams.measuring.clear()
        await video.probe()
        await asyncio.sleep(0.01)
        assert not switches, "the keyframes are not measured yet"
        streams.measuring.set()
        await until(lambda: switches)
        assert video._buffered is not None
        assert video._buffered[0] == "medium", "a recording may still be running"
        assert switches[0]()[0] == "high"
        assert video._buffered == ("high", replace(HIGH, keyframe_interval=2.0))

        # One failed look does not take the sharp stream away from the buffer.
        del streams.working["high"]
        video._looked.clear()
        await video.probe()
        await asyncio.sleep(0.01)
        assert len(switches) == 1
        assert video._buffered[0] == "high"

        await video.close()

    run(main, 5)


class FakeProcess:
    """An ffmpeg that writes what the test tells it to."""

    def __init__(self) -> None:
        self.stdout = asyncio.StreamReader()
        self.last_words = ""
        self.may_stop = asyncio.Event()

    def write(self, *fragments: bytes) -> None:
        for body in fragments:
            kind = b"moov" if body.startswith(b"init") else b"mdat"
            self.stdout.feed_data((8 + len(body)).to_bytes(4) + kind + body)

    async def stop(self) -> None:
        await self.may_stop.wait()


def test_a_recording_during_the_switch_gets_the_new_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    async def main() -> None:
        old, new = FakeProcess(), FakeProcess()
        started = iter((old, new))

        async def start(*args: object, **kwargs: object) -> FakeProcess:
            return next(started)

        async def source() -> recorder.Source:
            return SOURCE

        monkeypatch.setattr(Process, "start", start)
        buffer = Prebuffer("Yard", source, 4)
        buffer.start()
        old.write(b"init old", b"old 1")
        await until(lambda: buffer.filled)

        switched = asyncio.Event()

        def switch() -> recorder.Source:
            switched.set()
            return SOURCE

        with buffer.tap():
            buffer.renew(switch)
            old.write(b"old 2")
            await until(lambda: len(buffer._kept) == 2)
            assert not switched.is_set(), "a recording is running"
        old.write(b"old 3")
        await switched.wait()

        # The old ffmpeg is still ending when this recording starts.
        with buffer.tap() as tap:
            got: list[Fragment] = []
            fragments = tap.fragments()
            new.write(b"init new", b"new 1")
            old.may_stop.set()
            new.may_stop.set()
            got = [await anext(fragments), await anext(fragments)]
        assert [f.data[8:] for f in got] == [b"init new", b"new 1"]
        await buffer.stop()

    run(main, 5)


def test_waiting_for_a_keyframe_is_not_falling_behind(monkeypatch: pytest.MonkeyPatch) -> None:
    async def main() -> None:
        Streams(monkeypatch, high=HIGH, medium=MEDIUM)
        video = make_video()
        await video.probe()
        clock = [100.0]
        loop = SimpleNamespace(time=lambda: clock[0])
        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "get_running_loop", lambda: loop)
            for wait in (5.0, 5.0):
                video.buffer._add(Fragment(b""))
                clock[0] += wait
        assert video.buffer.longest_gap == 5
        slow = cast(Process, SimpleNamespace(worst_lag=5.5))
        video._conversions["recording"] = slow
        assert video.notice is None
        video._conversions["live view"] = slow
        assert "live view fell 6 s behind" in (video.notice or "")
        video._conversions = {"recording": cast(Process, SimpleNamespace(worst_lag=8.0))}
        assert "recording fell 8 s behind" in (video.notice or "")

    run(main, 5)


@pytest.mark.parametrize(
    ("low_cpu", "asked", "limit"),
    [(False, 300, 3000), (False, 9000, 3000), (True, 300, 300), (True, 9000, 3000)],
)
def test_the_bit_rate_setting_is_a_maximum(
    monkeypatch: pytest.MonkeyPatch, low_cpu: bool, asked: int, limit: int
) -> None:
    async def main() -> list[str]:
        Streams(monkeypatch, high=replace(HIGH, codec="hevc"))
        commands: list[list[str]] = []

        async def start(command: list[str], label: str) -> Process:
            commands.append(command)
            raise FfmpegError("Enough seen")

        monkeypatch.setattr(Process, "start", start)
        video = make_video(Config("192.0.2.1", "key", low_cpu=low_cpu, max_kbps=3000))
        target = SrtpTarget("127.0.0.1", 9, "A" * 40, 1, 99)
        request = LiveRequest(1920, 1080, 30, asked, "high", "4.0", 1378, target, target)
        with pytest.raises(FfmpegError, match="Enough"):
            await video.live(Wish(request), lambda reason: None)
        return commands[0]

    command = run(main, 5)
    assert command[command.index("-maxrate") + 1] == f"{limit}k"


def test_a_view_that_cannot_be_prepared_leaves_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    async def main() -> None:
        with pytest.raises(FfmpegError, match="Cannot prepare"):
            Pacer(SrtpTarget("127.0.0.1", 9, "not base64", 1, 99))

    run(main, 5)
    assert not list(tmp_path.iterdir())


def test_an_older_picture_is_better_than_none(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(video_module, "SNAPSHOT_TIMEOUT", 0.2)
    answers: list[bytes | Exception | None] = []
    asked = 0

    async def from_console(camera_id: str, *, high_quality: bool) -> bytes:
        nonlocal asked
        asked += 1
        answer = answers.pop(0) if answers else None
        if answer is None:
            await asyncio.sleep(0.5)
            return b"late"
        if isinstance(answer, Exception):
            raise answer
        assert answer is not None
        return answer

    async def same(image: bytes, width: int, height: int) -> bytes:
        return image

    monkeypatch.setattr(ffmpeg, "resize_jpeg", same)

    async def main() -> None:
        video = make_video()
        monkeypatch.setattr(video._hub, "snapshot", from_console, raising=False)

        def noted() -> str:
            assert video.last_snapshot is not None
            return video.last_snapshot.result

        # Without any picture the failure shows.
        answers.append(ProtectError("Broken"))
        with pytest.raises(ProtectError, match="Broken"):
            await video.snapshot(640, 360)
        assert noted() == "failed"
        assert video.last_snapshot is not None
        assert video.last_snapshot.age is None

        answers.append(b"first")
        assert await video.snapshot(640, 360) == b"first"
        assert noted() == "fresh"
        assert await video.snapshot(640, 360) == b"first"
        assert noted() == "reused"
        assert asked == 2

        # After motion a new one is wanted. Two phones wait no longer than one.
        video.forget_snapshots()
        began = asyncio.get_running_loop().time()
        both = await asyncio.gather(video.snapshot(640, 360), video.snapshot(640, 360))
        assert list(both) == [b"first", b"first"]
        assert asyncio.get_running_loop().time() - began < 0.35
        assert noted() == "failed"
        assert video.last_snapshot.age is not None
        assert video.last_snapshot.seconds >= 0.2
        # The slow answer still comes, and serves the next time.
        await asyncio.sleep(0.4)
        assert await video.snapshot(640, 360) == b"late"
        assert asked == 3
        video.forget_snapshots()
        answers.append(ProtectError("Broken"))
        assert await video.snapshot(640, 360) == b"late"
        answers.append(b"second")
        assert await video.snapshot(640, 360) == b"second"

        monkeypatch.setattr(video_module, "OLD_SNAPSHOT_AGE", -1.0)
        video.forget_snapshots()
        with pytest.raises(ProtectError, match="slow"):
            await video.snapshot(640, 360)
        await video.close()
        assert all(fetch.done() for fetch in video._fetches.values())

    run(main)
    assert caplog.text.count("showing one from") == 2


def test_a_busy_server_shows_the_picture_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow(*args: object) -> bytes:
        raise ffmpeg.FfmpegSlow("ffmpeg took too long")

    async def from_console(camera_id: str, *, high_quality: bool) -> bytes:
        return b"original"

    monkeypatch.setattr(ffmpeg, "resize_jpeg", slow)

    async def main() -> None:
        video = make_video()
        monkeypatch.setattr(video._hub, "snapshot", from_console, raising=False)
        assert await video.snapshot(640, 360) == b"original"

    run(main)


def test_a_slow_snapshot_and_the_first_after_a_view_are_noted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(video_module, "SLOW", 0.1)
    wait = 0.0

    async def from_console(camera_id: str, *, high_quality: bool) -> bytes:
        await asyncio.sleep(wait)
        return b"new"

    async def same(image: bytes, width: int, height: int) -> bytes:
        return image

    monkeypatch.setattr(ffmpeg, "resize_jpeg", same)

    async def main() -> None:
        nonlocal wait
        video = make_video()
        monkeypatch.setattr(video._hub, "snapshot", from_console, raising=False)
        await video.snapshot(640, 360)
        assert video.snapshot_after_view is None
        assert "slow snapshot" not in caplog.text

        video.view_ended()
        video.forget_snapshots()
        wait = 0.2
        # The second phone waits for the same picture, so it is new for both.
        await asyncio.gather(video.snapshot(640, 360), video.snapshot(640, 360))
        assert caplog.text.count("slow snapshot") == 2
        assert video.last_snapshot is not None
        assert video.last_snapshot.result == "fresh"
        assert video.snapshot_after_view is not None
        after, first = video.snapshot_after_view
        assert after < 0.1
        assert first.seconds >= 0.2

        await video.snapshot(640, 360)
        assert video.snapshot_after_view == (after, first), "only the first one counts"

        video.forget_snapshots()
        impatient = asyncio.create_task(video.snapshot(640, 360))
        await asyncio.sleep(0.05)
        impatient.cancel()
        await asyncio.gather(impatient, return_exceptions=True)
        assert video.last_snapshot.result == "failed"
        assert "did not wait" in caplog.text
        await video.close()

    run(main)
