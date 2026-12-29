"""ffmpeg and ffprobe: command lines and processes."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import re
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar

from .streams import Choice, StreamInfo

log = logging.getLogger(__name__)

STOP_TIMEOUT = 3.0
PROBE_TIMEOUT = 30.0
# Long enough to see two keyframes that are five seconds apart.
KEYFRAME_SECONDS = 11
# The highest bit rates of the H.264 levels that HomeKit knows.
LEVEL_KBPS = {"3.1": 14000, "3.2": 20000, "4.0": 20000}
# A phone asks for long audio packets when it is not on the local network.
REMOTE_AUDIO_FRAME_MS = 60
WATCH_WIDTH = 640
# Encryption makes each packet this much longer.
SRTP_TAG = 10
# Longer ones can get lost in mobile networks and VPNs, though Apple Home allows
# 1378. Homebridge's UniFi plugin and Scrypted use the same size.
MAX_RTP_PACKET = 1200 - SRTP_TAG
AUDIO_PACKET = 188 * 6
# What ffmpeg's timing reports take for the beginning of its clock, in
# microseconds since 1970. It is fixed so that the Pacer can count back to it;
# by itself ffmpeg would take another moment for each output.
CLOCK_START = 10**15
# x264 presets for the first conversion, the second and all others: one that
# keeps up is worth more than one with a slightly better picture.
PRESETS = ("veryfast", "superfast", "ultrafast")
# With few bits the better picture matters more, and it is usually a small one.
CAREFUL_PRESETS = ("faster", "veryfast", "superfast")
_STREAM_URL = re.compile(r"(rtsps?://[^/\s'\"]+)/[^\s'\"]*")
# The speaker of a camera. The lookbehind leaves srtp:// alone.
_TALK_URL = re.compile(r"(?<![a-z])(rtp|udp)://[^\s'\"]+")
_PROGRESS = re.compile(
    r"(frame|fps|stream_\d+_\d+_\w+|bitrate|total_size|out_time\w*|dup_frames|drop_frames"
    r"|speed|progress)=\s*(\S*)$"
)

QUIET = ("-hide_banner", "-nostdin", "-loglevel", "warning")
# Give up on a silent console after ten seconds (the value is in microseconds).
# Apple Home waits 9 s for a snapshot, and the console may take 5 of them.
RESIZE_TIMEOUT = 3.0
RTSP_INPUT = ("-rtsp_transport", "tcp", "-timeout", "10000000")
# The console says what a stream is, so start without studying it first. That
# would take seconds, and the first keyframe would be lost meanwhile.
FAST_START = (
    *("-flags", "low_delay"),
    *("-analyzeduration", "0", "-probesize", "32"),
)
# Throws away what ffmpeg reads before it starts. A camera is in the middle of
# something then, but a WarmStream begins with the keyframe.
NO_BUFFER = ("-fflags", "nobuffer")
_FAST_START_WARNING = "not enough frames to estimate rate"

MP4_OUTPUT = (
    *("-movflags", "frag_keyframe+empty_moov+default_base_moof"),
    *("-flush_packets", "1", "-f", "mp4", "pipe:1"),
)


class FfmpegError(Exception):
    """ffmpeg or ffprobe failed."""


class FfmpegSlow(FfmpegError):
    """ffmpeg or ffprobe did not end in time."""


def redact(text: str) -> str:
    """Hide stream tokens and the addresses of cameras."""
    return _TALK_URL.sub(r"\1://<hidden>", _STREAM_URL.sub(r"\1/<hidden>", text))


@dataclass(frozen=True)
class SrtpTarget:
    """Where one half of a live view goes. ``key`` is base64 of key and salt."""

    address: str
    port: int
    key: str
    ssrc: int
    payload_type: int

    @property
    def signed_ssrc(self) -> int:
        """The SSRC as ffmpeg reads it."""
        return self.ssrc - (1 << 32) if self.ssrc >= 1 << 31 else self.ssrc


@dataclass(frozen=True)
class LiveRequest:
    """A live view as Apple Home asked for it.

    With ``best`` the picture may take up to ``max_kbps`` as it needs them.
    """

    width: int
    height: int
    fps: int
    max_kbps: int
    profile: str
    level: str
    packet_size: int
    video: SrtpTarget
    audio: SrtpTarget | None = None
    audio_khz: int = 16
    audio_kbps: int = 24
    audio_frame_ms: int = 20
    best: bool = False

    @property
    def not_at_home(self) -> str:
        """Return a sign of a view from away or on a watch, or nothing.

        Homebridge's UniFi plugin and Scrypted go by the same signs. A phone on
        another Wi-Fi network shows none of them.
        """
        if self.audio is None or self.audio_frame_ms >= REMOTE_AUDIO_FRAME_MS:
            return "sound as from away"
        return "the size of a watch" if self.width < WATCH_WIDTH else ""


@dataclass(frozen=True)
class RecordingRequest:
    """A recording as the home hub asked for it."""

    width: int
    height: int
    fps: int
    max_kbps: int
    profile: str
    level: str
    fragment_ms: int = 4000
    audio: bool = True
    audio_hz: int = 32000
    audio_kbps: int = 64
    best: bool = False


def _encode_video(
    request: LiveRequest | RecordingRequest,
    info: StreamInfo,
    keyframe_s: float,
    buffer_s: float,
    *first: str,
) -> list[str]:
    r = request
    presets = CAREFUL_PRESETS if isinstance(r, LiveRequest) and not r.best else PRESETS
    preset = presets[min(len(Process.converting), len(presets) - 1)]
    # Never enlarge the picture and never invent frames.
    filters = [
        f"scale=w='min({r.width},iw)':h='min({r.height},ih)'"
        ":force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos"
    ]
    if info.fps > r.fps * 1.05:
        filters.insert(0, f"fps={r.fps}")
    filters[:0] = first
    fps = min(r.fps, info.fps or r.fps)
    kbps = min(r.max_kbps, LEVEL_KBPS.get(r.level, r.max_kbps))
    rate = ["-crf", "18"] if r.best else ["-b:v", f"{kbps}k"]
    return [
        *("-progress", "pipe:2", "-stats_period", "1"),
        *("-c:v", "libx264", "-preset", preset, "-pix_fmt", "yuv420p"),
        *("-profile:v", r.profile, "-level:v", r.level, "-bf", "0", "-sc_threshold", "0"),
        # Keep every frame at its own time, also when a camera is not regular.
        *("-vf", ",".join(filters), "-fps_mode", "vfr", "-enc_time_base", "1:90000"),
        # The times decide about keyframes; the count is only a safety net.
        *("-force_key_frames", f"expr:gte(t,n_forced*{keyframe_s:g})"),
        *("-g", str(max(1, round(fps * keyframe_s * 2)))),
        *(*rate, "-maxrate", f"{kbps}k", "-bufsize", f"{round(kbps * buffer_s)}k"),
    ]


def live_command(
    url: str,
    choice: Choice,
    request: LiveRequest,
    video_url: str,
    audio_url: str,
    *,
    warm: bool = False,
) -> list[str]:
    """Return the command that reads a camera for a phone.

    Video and sound go unencrypted to the local sockets of a ``Pacer``. With
    ``warm`` the URL is that of a ``WarmStream``.
    """
    begin = FAST_START if warm else (*NO_BUFFER, *FAST_START)
    command = ["ffmpeg", *QUIET, *begin, *RTSP_INPUT, "-i", url]
    command += ["-map", "0:v:0", "-an"]
    if choice.copy:
        # A phone gets no SDP, so it needs the decoder's setup data (SPS and
        # PPS) in the stream itself, with every keyframe.
        command += ["-c:v", "copy", "-bsf:v", "dump_extra=freq=keyframe"]
    else:
        # A small buffer keeps keyframes short on a wireless network.
        # HomeKit counts its bit rate as the average of one second.
        buffer_s = 0.25 if request.best else 1
        # Without its keyframe a picture is mostly grey, so wait for one.
        whole = ["select='st(0,ld(0)+key)'"]
        if warm:
            # The pictures since the keyframe have almost the same time. Show the
            # keyframe at once and go on with the first live picture.
            whole.append("select='isnan(prev_selected_t)+gte(t-prev_selected_t,0.01)'")
        command += _encode_video(request, choice.info, 2, buffer_s, *whole)
        command += ["-tune", "zerolatency"]
    command += _rtp(request.video, min(request.packet_size - SRTP_TAG, MAX_RTP_PACKET), video_url)
    if request.audio is not None and choice.info.has_audio:
        command += [
            *("-map", "0:a:0", "-vn", "-c:a", "libopus", "-application", "lowdelay"),
            *("-ac", "1", "-ar", f"{request.audio_khz}000", "-b:a", f"{request.audio_kbps}k"),
            *("-frame_duration", str(request.audio_frame_ms)),
            *_rtp(request.audio, AUDIO_PACKET, audio_url),
        ]
    return command


def _rtp(target: SrtpTarget, packet_size: int, url: str) -> list[str]:
    return [
        *("-payload_type", str(target.payload_type), "-ssrc", str(target.signed_ssrc)),
        *("-start_time_realtime", str(CLOCK_START)),
        *("-f", "rtp", "-packetsize", str(packet_size), "-type", "datagram", url),
    ]


def talk_command(url: str, codec: str, sample_rate: int) -> list[str]:
    """Return the command that sends a voice from its standard input to a camera."""
    encode = {
        "opus": ["libopus", "-application", "voip", "-frame_duration", "20", "-b:a", "32k"],
        "aac": ["aac", "-b:a", "48k"],
    }[codec]
    return [
        *("ffmpeg", *QUIET, *NO_BUFFER, *FAST_START, "-f", "ogg", "-i", "pipe:0"),
        *("-map", "0:a:0", "-ac", "1", "-ar", str(sample_rate), "-c:a", *encode),
        *("-flush_packets", "1", "-f", "rtp" if codec == "opus" else "adts", url),
    ]


def buffer_command(url: str, info: StreamInfo) -> list[str]:
    """Return the command that keeps the last seconds of a camera as MP4."""
    command = ["ffmpeg", *QUIET, *RTSP_INPUT, "-i", url, "-map", "0:v:0", "-c:v", "copy"]
    if info.codec == "hevc":
        command += ["-tag:v", "hvc1"]
    if info.has_audio:
        command += ["-map", "0:a:0", "-c:a", "aac", "-b:a", "96k"]
    return [*command, *MP4_OUTPUT]


def recording_command(choice: Choice, request: RecordingRequest) -> list[str]:
    """Return the command that turns buffered MP4 into what the hub wants."""
    r = request
    command = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-f", "mp4", "-i", "pipe:0"]
    command += ["-map", "0:v:0"]
    if choice.copy:
        command += ["-c:v", "copy"]
    else:
        command += _encode_video(r, choice.info, r.fragment_ms / 1000, 2)
    if r.audio and choice.info.has_audio:
        command += ["-map", "0:a:0", "-c:a", "aac", "-ac", "1"]
        command += ["-ar", str(r.audio_hz), "-b:a", f"{r.audio_kbps}k"]
    return [*command, *MP4_OUTPUT]


class Process:
    """A running ffmpeg. Its warnings go to the log, without secrets."""

    # The conversions that are running now, for all cameras.
    converting: ClassVar[set[Process]] = set()

    def __init__(self, process: asyncio.subprocess.Process, label: str) -> None:
        self._process = process
        self._label = label
        self._tail: deque[str] = deque(maxlen=5)
        # Wall clock minus stream clock, now at its lowest.
        self._ahead = float("inf")
        self.worst_lag = 0.0
        self._log_task = asyncio.create_task(self._read_log())

    @classmethod
    async def start(
        cls, command: Sequence[str], label: str, *, stdin: bool = False, stdout: bool = False
    ) -> Process:
        log.debug("%s: %s", label, redact(" ".join(command)))
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE if stdin else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE if stdout else asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as err:
            raise FfmpegError(f"Cannot start {command[0]}: {err}") from err
        started = cls(process, label)
        if "libx264" in command:
            cls.converting.add(started)
        return started

    @property
    def stdin(self) -> asyncio.StreamWriter:
        assert self._process.stdin is not None  # noqa: S101
        return self._process.stdin

    @property
    def stdout(self) -> asyncio.StreamReader:
        assert self._process.stdout is not None  # noqa: S101
        return self._process.stdout

    @property
    def last_words(self) -> str:
        return " / ".join(self._tail)

    async def _read_log(self) -> None:
        assert self._process.stderr is not None  # noqa: S101
        # ffmpeg may write lines without end, so read blocks and not lines.
        rest = ""
        while data := await self._process.stderr.read(4096):
            *lines, rest = (rest + data.decode(errors="replace")).splitlines(keepends=True)
            if len(rest) > 4096 or rest.endswith("\n"):
                lines.append(rest)
                rest = ""
            for line in lines:
                self._note(line)
        self._note(rest)

    def _note(self, line: str) -> None:
        if progress := _PROGRESS.match(line.strip()):
            if progress[1] == "out_time_us" and progress[2].isdecimal():
                self._measure(int(progress[2]) / 1e6)
        elif (text := redact(line.strip())) and _FAST_START_WARNING not in text:
            self._tail.append(text)
            log.debug("%s: %s", self._label, text)

    def _measure(self, position: float) -> None:
        """Note how far the output has fallen behind real time."""
        offset = asyncio.get_running_loop().time() - position
        self._ahead = min(self._ahead, offset)
        self.worst_lag = max(self.worst_lag, offset - self._ahead)

    @property
    def ended(self) -> bool:
        return self._process.returncode is not None

    async def wait(self) -> int:
        code = await self._process.wait()
        self.converting.discard(self)
        await self._log_task
        return code

    async def stop(self) -> None:
        """Ask ffmpeg to end, and kill it if it does not."""
        if self._process.stdin is not None:
            self._process.stdin.close()
        # asyncio reports the end only after all output was read.
        discard = asyncio.create_task(self._discard_output())
        try:
            if self._process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    self._process.terminate()
            try:
                async with asyncio.timeout(STOP_TIMEOUT):
                    await self._process.wait()
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    self._process.kill()
                await self._process.wait()
        finally:
            self.converting.discard(self)
            discard.cancel()
            self._log_task.cancel()
            await asyncio.gather(discard, self._log_task, return_exceptions=True)

    async def _discard_output(self) -> None:
        if self._process.stdout is not None:
            while await self._process.stdout.read(1 << 16):
                pass


async def _run(command: Sequence[str], label: str, limit: float, data: bytes = b"") -> bytes:
    process = await Process.start(command, label, stdin=bool(data), stdout=True)

    async def feed() -> None:
        if data:
            with contextlib.suppress(OSError):
                process.stdin.write(data)
                await process.stdin.drain()
            process.stdin.close()

    try:
        async with asyncio.timeout(limit):
            _, output = await asyncio.gather(feed(), process.stdout.read())
            code = await process.wait()
    except TimeoutError as err:
        raise FfmpegSlow(f"{command[0]} took too long") from err
    finally:
        await process.stop()
    if code != 0:
        raise FfmpegError(process.last_words or f"{command[0]} ended with code {code}")
    return output


async def probe(url: str) -> StreamInfo:
    """Find out what a stream contains; this takes a second or two."""
    command = [
        *("ffprobe", "-hide_banner", "-loglevel", "error", *RTSP_INPUT),
        *("-show_streams", "-of", "json", "-i", url),
    ]
    output = await _run(command, "probe", PROBE_TIMEOUT)
    try:
        return StreamInfo.from_ffprobe(json.loads(output))
    except ValueError as err:
        raise FfmpegError(str(err)) from err


async def keyframe_interval(url: str) -> float | None:
    """Watch a stream and return the longest time between two keyframes.

    The result is infinite if fewer than two came within ``KEYFRAME_SECONDS``
    and ``None`` if the stream broke off too early to tell.
    """
    command = [
        *("ffprobe", "-hide_banner", "-loglevel", "error", *RTSP_INPUT),
        *("-select_streams", "v:0", "-read_intervals", f"%+{KEYFRAME_SECONDS}"),
        *("-show_entries", "packet=pts_time,flags", "-of", "json", "-i", url),
    ]
    output = await _run(command, "keyframes", PROBE_TIMEOUT)
    try:
        packets = json.loads(output).get("packets", [])
    except ValueError as err:
        raise FfmpegError(str(err)) from err
    timed = [(float(p["pts_time"]), "K" in p["flags"]) for p in packets if "pts_time" in p]
    if not timed or max(timed)[0] - min(timed)[0] < 0.7 * KEYFRAME_SECONDS:
        return None
    keys = [when for when, key in timed if key]
    return max((b - a for a, b in itertools.pairwise(keys)), default=float("inf"))


async def resize_jpeg(image: bytes, width: int, height: int) -> bytes:
    """Scale a JPEG down to fit; a smaller image stays as it is."""
    scale = f"scale=w='min({width},iw)':h='min({height},ih)':force_original_aspect_ratio=decrease"
    command = [
        *("ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "mjpeg", "-i", "pipe:0"),
        *("-vf", scale, "-frames:v", "1", "-q:v", "4", "-f", "mjpeg", "pipe:1"),
    ]
    return await _run(command, "snapshot", RESIZE_TIMEOUT, image)
