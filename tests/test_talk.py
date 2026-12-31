"""Two-way talk: from the phone's encrypted packets to the camera's speaker."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import struct
import subprocess
from collections.abc import Iterator
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from typing import Any
from uuid import uuid4

import controller as home
import pylibsrtp
import pytest
from conftest import free_port, make_config, run, running, until
from fake_protect import FakeProtect
from test_end_to_end import fetch, pair_and_connect, streams_known, watch
from test_recovery import NoVideo, setup_request

from homekit_cameras import homekit
from homekit_cameras import talk as talk_module
from homekit_cameras.ffmpeg import FfmpegError
from homekit_cameras.protect import ProtectBusyError, ProtectError, TalkSession
from homekit_cameras.registry import Known
from homekit_cameras.talk import OggOpus, Receiver, Talk, TalkTarget, opus_samples

VOICE = bytes([0x78]) + bytes(60)  # One frame of 20 ms.
SILENCE = bytes([0x78, 0xFF, 0xFE])
SESSION = TalkSession("rtp://192.0.2.5:7004", "opus", 24000)


@pytest.mark.parametrize(
    ("packet", "milliseconds"),
    [
        (bytes([0x78, 1]), 20),
        (bytes([0x08, 1]), 20),
        (bytes([0x18, 1]), 60),
        (bytes([0x79, 1]), 40),
        (bytes([0x7B, 3, 1]), 60),
        (bytes([0x80, 1]), 2.5),
        (b"", 0),
        (bytes([0x7B]), 0),
        (bytes([0x1B, 63]), 0),
    ],
)
def test_length_of_opus_packets(packet: bytes, milliseconds: float) -> None:
    assert opus_samples(packet) == milliseconds * 48


def test_ogg_is_what_ffmpeg_reads(tmp_path: Path) -> None:
    ogg = OggOpus()
    # Lengths around 255 need another byte in the page.
    packets = [bytes([0x78]) + os.urandom(n) for n in (10, 253, 254, 255, 600)] * 10
    file = tmp_path / "voice.ogg"
    file.write_bytes(ogg.head() + b"".join(ogg.packet(p) for p in packets))
    show = ["ffprobe", "-v", "error", "-show_entries", "packet=size", "-of", "csv=p=0", str(file)]
    result = subprocess.run(show, capture_output=True, text=True, check=True)
    assert [int(line.strip(",")) for line in result.stdout.split()] == [len(p) for p in packets]
    assert not result.stderr


@pytest.mark.parametrize(
    ("url", "codec", "rate", "expected"),
    [
        ("rtp://192.0.2.5:7004", "opus", 24000, "rtp://192.0.2.5:7004"),
        ("rtp://192.0.2.5:7004?a=b", "OPUS", 48000, "rtp://192.0.2.5:7004"),
        ("udp://[2001:db8::5]:7004", "aac", 16000, "udp://[2001:db8::5]:7004"),
        ("192.0.2.5:7004", "aac", 16000, None),
        ("rtp://192.0.2.5", "opus", 24000, None),
        ("rtp://a|b:7004", "opus", 24000, None),
        ("rtp://192.0.2.5:99999", "opus", 24000, None),
        ("rtp://192.0.2.5:7004", "mp3", 24000, None),
        ("rtp://192.0.2.5:7004", "opus", 0, None),
    ],
)
def test_only_sensible_targets(url: str, codec: str, rate: int, expected: str | None) -> None:
    session = TalkSession(url, codec, rate)
    if expected is None:
        with pytest.raises(ProtectError):
            TalkTarget.from_session(session)
    else:
        assert TalkTarget.from_session(session).url == expected


def rtp(sequence: int, payload: bytes, kind: int = 110, source: int = 7) -> bytes:
    head = (0x80, kind, sequence % 65536, sequence * 960, source)
    return struct.pack("!BBHII", *head) + payload


def test_receiver_takes_only_the_voice_of_its_phone(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG", "homekit_cameras.talk")
    key = os.urandom(30)

    def sender(with_key: bytes) -> pylibsrtp.Session:
        kind = pylibsrtp.Policy.SSRC_ANY_OUTBOUND
        return pylibsrtp.Session(pylibsrtp.Policy(key=with_key, ssrc_type=kind, srtp_profile=1))

    sealed = sender(key).protect

    async def main() -> None:
        heard: list[bytes] = []
        receiver = Receiver("127.0.0.1", "127.0.0.1", key, heard.append)
        receiver.own_ssrc = 77
        stranger = Receiver("127.0.0.1", "192.0.2.7", key, heard.append)
        for one in (receiver, stranger):
            one.start({})
            one.start({})
        voice = [bytes([0x78, n]) + bytes(20) for n in range(5)]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as phone:
            for packet in (
                sealed(rtp(65534, voice[0])),
                b"",
                os.urandom(80),
                sender(os.urandom(30)).protect(rtp(65535, voice[4])),
                *[sealed(rtp(65535, voice[4], source=77))] * 2,  # The sound of the camera.
                sealed(rtp(65535, voice[1])),
                sealed(rtp(1, voice[2])),
                sealed(rtp(0, voice[4])),  # Too late.
                sealed(rtp(2, b"")),
                sealed(rtp(3, voice[3])),
            ):
                phone.sendto(packet, ("127.0.0.1", stranger.local_port))
                phone.sendto(packet, ("127.0.0.1", receiver.local_port))
                await asyncio.sleep(0.01)
            await until(lambda: len(heard) >= 4)
            assert heard == voice[:4]
            assert caplog.text.count("the camera's own stream") == 1
            receiver.stop()
            receiver.stop()
            stranger.stop()

    run(main, 20)


class FakePipe:
    def __init__(self) -> None:
        self.packets = 0
        self.broken = False

    def write(self, data: bytes) -> None:
        self.packets += 1

    async def drain(self) -> None:
        if self.broken:
            raise BrokenPipeError


class FakeProcess:
    started: list[FakeProcess] = []  # noqa: RUF012

    def __init__(self, command: list[str]) -> None:
        self.command = command
        self.stdin = FakePipe()
        self.ended = self.stopped = False
        self.last_words = "secret address"

    @classmethod
    async def start(cls, command: list[str], label: str, **options: Any) -> FakeProcess:
        cls.started.append(cls(command))
        return cls.started[-1]

    async def stop(self) -> None:
        self.stopped = True


@pytest.fixture
def processes(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[FakeProcess]]:
    """Short times and no real ffmpeg."""
    for name, value in (("HOLD", 0.2), ("PAUSE", 0.1), ("QUIET", 0.4), ("RETRY", 0.3)):
        monkeypatch.setattr(talk_module, name, value)
    monkeypatch.setattr(talk_module, "Process", FakeProcess)
    FakeProcess.started.clear()
    yield FakeProcess.started


class Console:
    def __init__(self, *answers: TalkSession | Exception) -> None:
        self.answers = list(answers)
        self.asked = 0

    async def __call__(self) -> TalkSession:
        self.asked += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


async def say(talk: Talk, who: str, seconds: float, payload: bytes = VOICE) -> None:
    for _ in range(round(seconds / 0.02)):
        talk.hear(who, payload)
        await asyncio.sleep(0.02)


def test_one_phone_talks_at_a_time(processes: list[FakeProcess]) -> None:
    async def main() -> None:
        console = Console(SESSION)
        talk = Talk(lambda: "Yard", console)
        await say(talk, "a", 0.2, SILENCE)
        assert (console.asked, talk.talking) == (0, False)
        await say(talk, "a", 0.2)
        assert talk.talking
        (first,) = processes
        await say(talk, "b", 0.06)
        packets = first.stdin.packets
        assert 8 <= packets <= 12
        # Silent packets neither hold the speaker nor start a talk.
        await say(talk, "a", 0.3, SILENCE)
        await say(talk, "b", 0.1)
        assert first.stdin.packets > packets
        await until(lambda: not talk.talking, 3)
        assert console.asked == 1
        assert all(p.stopped for p in processes)
        await talk.stop()

    run(main, 20)


def test_a_pause_starts_a_new_stream_in_the_same_talk(processes: list[FakeProcess]) -> None:
    async def main() -> None:
        console = Console(SESSION)
        talk = Talk(lambda: "Yard", console)
        await say(talk, "a", 0.1)
        await asyncio.sleep(0.2)
        assert talk.talking
        assert processes[0].stopped
        await say(talk, "a", 0.1)
        assert len(processes) == 2
        assert console.asked == 1
        await talk.stop()
        assert not talk.talking
        assert processes[1].stopped

    run(main, 20)


def test_a_busy_speaker(processes: list[FakeProcess], caplog: pytest.LogCaptureFixture) -> None:
    async def main() -> None:
        busy = ProtectBusyError("busy")
        console = Console(busy, SESSION, busy)
        talk = Talk(lambda: "Yard", console)
        await say(talk, "a", 0.2)
        assert (console.asked, talk.talking, talk.last_error) == (1, False, "Talk: busy")
        await asyncio.sleep(0.2)
        await say(talk, "a", 0.1)
        assert talk.talking
        await until(lambda: not talk.talking, 3)
        assert talk.last_error is None
        # The console still holds our own last session, so it is used again.
        await say(talk, "a", 0.1)
        assert talk.talking
        assert processes[-1].command[-1] == SESSION.url
        # When ffmpeg cannot go on, only the talk ends, and nobody sees addresses.
        processes[-1].stdin.broken = True
        await say(talk, "a", 0.1)
        assert not talk.talking
        assert talk.last_error == "Talk: ffmpeg could not send the sound to the camera"

    caplog.set_level(logging.INFO)
    run(main, 20)
    assert "secret" not in caplog.text


def test_a_talk_whose_sound_failed_can_go_on(processes: list[FakeProcess]) -> None:
    async def main() -> None:
        console = Console(SESSION, ProtectBusyError("busy"))
        talk = Talk(lambda: "Yard", console)
        talk.hear("a", VOICE)
        await until(lambda: processes, 3)
        processes[0].stdin.broken = True
        await say(talk, "a", 0.1)
        assert not talk.talking
        # The console still holds the talk that we asked for.
        await asyncio.sleep(0.3)
        await say(talk, "a", 0.1)
        assert talk.talking
        assert console.asked == 2
        await talk.stop()

    run(main, 20)


def test_unexpected_trouble_ends_only_the_talk(processes: list[FakeProcess]) -> None:
    async def main() -> None:
        for trouble in (KeyError("x"), FfmpegError("no ffmpeg"), OSError("no")):
            talk = Talk(lambda: "Yard", Console(trouble))
            await say(talk, "a", 0.1)
            assert not talk.talking
            assert talk.last_error is not None

    run(main, 20)


async def nothing(self: Any) -> None:
    pass


def test_numbers_of_the_services_never_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Automations hang on them, so talking must not shift any."""

    async def numbers(
        *, recording: bool, doorbell: bool, talk: bool
    ) -> dict[tuple[str, int, str], int]:
        config = replace(make_config(FakeProtect(tmp_path), tmp_path), cert_fingerprint=None)
        config = replace(config, recording=recording)
        monkeypatch.setattr(homekit.Recorder, "close", nothing)
        bridge = homekit.HomeKit(config, tmp_path / "homekit.state")
        await bridge.add("a", Known(10, "Yard", "G5", "AA", doorbell), NoVideo())  # type: ignore[arg-type]
        camera = bridge.accessories["a"]
        if talk:
            bridge.offer_talk("a", Talk(lambda: "Yard", Console(SESSION)))
        found = {}
        for number, service in enumerate(camera.services):
            same = [s for s in camera.services[:number] if s.type_id == service.type_id]
            for part in (service, *service.characteristics):
                key = (service.display_name, len(same), part.display_name)
                found[key] = camera.iid_manager.get_iid(part)
        await camera.stop()
        return found

    async def main() -> None:
        everything = await numbers(recording=True, doorbell=True, talk=True)
        assert len(set(everything.values())) == len(everything)
        for recording in (True, False):
            for doorbell in (True, False):
                without = await numbers(recording=recording, doorbell=doorbell, talk=False)
                with_talk = await numbers(recording=recording, doorbell=doorbell, talk=True)
                assert without.items() < with_talk.items()
                assert with_talk.items() <= everything.items()
                assert {k[0] for k in with_talk.keys() - without.keys()} == {"Speaker"}

    run(main, 20)


def test_prepared_views_keep_no_sockets(tmp_path: Path) -> None:
    async def main() -> None:
        config = replace(make_config(FakeProtect(tmp_path), tmp_path), cert_fingerprint=None)
        bridge = homekit.HomeKit(config, tmp_path / "homekit.state")
        await bridge.add("a", Known(10, "Yard", "G5", "AA", False), NoVideo())  # type: ignore[arg-type]
        camera = bridge.accessories["a"]
        before = uuid4()
        camera.set_endpoints(setup_request(before))
        bridge.offer_talk("a", Talk(lambda: "Yard", Console(SESSION)))
        folder = Path("/proc/self/fd")
        opened = len(list(folder.iterdir()))
        for _ in range(50):
            camera.set_endpoints(setup_request(uuid4()))
        assert len(list(folder.iterdir())) - opened <= homekit.MAX_PREPARED
        await camera.stop()
        assert len(list(folder.iterdir())) == opened

    run(main, 20)


class Speaker(asyncio.DatagramProtocol):
    """The camera's end: keeps what arrives, with the times."""

    def __init__(self) -> None:
        self.packets: list[tuple[float, bytes]] = []

    def datagram_received(self, data: bytes, addr: Any) -> None:
        if not 192 <= data[1] < 224:
            self.packets.append((asyncio.get_running_loop().time(), data))


def tone_of(sound: bytes, kind: str) -> float:
    """Return the pitch of the middle of a recording in Hz."""
    command = ["ffmpeg", "-v", "error", "-f", kind, "-i", "pipe:0", "-ac", "1", "-ar", "8000"]
    raw = subprocess.run([*command, "-f", "s16le", "-"], input=sound, capture_output=True).stdout
    samples = [s for (s,) in struct.iter_unpack("<h", raw)][4000:12000]
    crossings = sum(a < 0 <= b for a, b in pairwise(samples))
    return crossings / (len(samples) / 8000)


@pytest.mark.integration
@pytest.mark.parametrize("codec", ["opus", "aac"])
def test_talking_through_a_doorbell(media_folder: Path, tmp_path: Path, codec: str) -> None:
    async def main() -> None:
        fake = FakeProtect(media_folder)
        await fake.start()
        loop = asyncio.get_running_loop()
        port = free_port(socket.SOCK_DGRAM)
        transport, speaker = await loop.create_datagram_endpoint(
            Speaker, local_addr=("127.0.0.1", port)
        )
        fake.talk |= {"url": f"rtp://127.0.0.1:{port}", "codec": codec, "samplingRate": 16000}
        if codec == "opus":
            fake.talk["samplingRate"] = 24000
        config = replace(make_config(fake, tmp_path), talk=True)
        page = f"http://127.0.0.1:{config.status_port}/status.json"
        async with running(fake, config) as app:
            await until(lambda: streams_known(app), 40)
            phone = await pair_and_connect(app)
            cameras = await phone.accessories()
            door = cameras["Test Door"]
            assert door.has(home.SPEAKER)
            assert not cameras["Test Drive"].has(home.SPEAKER)
            ports = free_port(), free_port()
            keys = os.urandom(30), os.urandom(30)
            watching = asyncio.create_task(watch(tmp_path, *ports, keys, 7))
            await asyncio.sleep(1)
            live = await phone.start_live(
                door, address="127.0.0.1", video_port=ports[0], audio_port=ports[1], keys=keys
            )
            assert '"talk": "Ready"' in await fetch(page)
            talking = asyncio.create_task(live.say(4))
            started = loop.time()
            await until(lambda: speaker.packets, 5)
            assert '"talk": "Talking"' in await fetch(page)
            await talking
            print(f"first sound after {speaker.packets[0][0] - started:.2f} s")

            # The view goes on as before, with its picture and its sound.
            frames = await watching
            assert frames["fps"] == 30, frames
            assert frames["video"] >= 100, frames
            assert frames["audio"] >= 200, frames

            if codec == "opus":
                ogg = OggOpus()
                voice = [data[12:] for _, data in speaker.packets]
                sound = ogg.head() + b"".join(ogg.packet(p) for p in voice)
                assert pytest.approx(tone_of(sound, "ogg"), abs=10) == 440
            else:
                sound = b"".join(data for _, data in speaker.packets)
                assert pytest.approx(tone_of(sound, "aac"), abs=10) == 440
            asked = [t for m, t in fake.requests if t.endswith("/talkback-session")]
            assert len(asked) == 1

            await live.stop()
            await phone.close()
        transport.close()
        await fake.stop()

    run(main, 90)
