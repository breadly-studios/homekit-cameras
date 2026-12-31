"""Two-way talk: carries the voice from a phone to the speaker of a camera.

A phone sends its voice as Opus during a live view. It goes through an ffmpeg
of its own to the address that the console names, so whatever happens here, the
picture and the sound of the live view go on.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import re
import socket
import struct
from collections import deque
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass
from urllib.parse import urlsplit

import pylibsrtp
from pyhap.camera_talkback import is_allowed_sender, parse_rtp_packet

from .ffmpeg import FfmpegError, Process, talk_command
from .protect import ProtectBusyError, ProtectError, TalkSession

log = logging.getLogger(__name__)

OPUS_CLOCK = 48000
# Opus says "still silent" in packets of a few bytes. They neither start a talk
# nor keep the speaker of the camera busy.
SILENT_BYTES = 8
# Another phone may talk once the first one was quiet for this long.
HOLD = 2.0
# A pause without packets. The clock of the sound stands still in it, so what
# comes next goes out as a new stream.
PAUSE = 1.0
# Leave the camera's speaker to others after this much quiet.
QUIET = 10.0
# The API cannot end a session. When the console calls our own last one still
# busy, it can be used again.
REUSE = 60.0
RETRY = 5.0
WRITE_TIMEOUT = 5.0
# While the camera gets ready only the latest packets wait. More of them would
# delay everything that is said after them.
MAX_WAITING = 10
# The port for data that nobody wants (RFC 863).
DISCARD_PORT = 9
_RTCP_TYPES = range(192, 224)
_SEQUENCES = 1 << 16
_HOST = re.compile(r"[A-Za-z0-9.-]+")


@dataclass(frozen=True)
class TalkTarget:
    """Where the camera takes sound, and how."""

    url: str
    codec: str
    sample_rate: int

    @classmethod
    def from_session(cls, session: TalkSession) -> TalkTarget:
        """Check what the console says, because it becomes part of a command."""
        try:
            url = urlsplit(session.url)
            host, port = url.hostname or "", url.port or 0
        except ValueError:
            host, port = "", 0
        with contextlib.suppress(ValueError):
            if ipaddress.ip_address(host).version == 6:
                host = f"[{host}]"
        if not port or not (host.startswith("[") or _HOST.fullmatch(host)):
            raise ProtectError("The console named no usable address for talking")
        codec = session.codec.casefold()
        if codec not in ("opus", "aac"):
            raise ProtectError(f"The camera wants sound as {session.codec!r}, which is not known")
        if not 8000 <= session.sampling_rate <= 48000:
            raise ProtectError(f"The camera wants an odd sampling rate: {session.sampling_rate}")
        # The API describes no way to encrypt this last step.
        scheme = "rtp" if codec == "opus" else "udp"
        return cls(f"{scheme}://{host}:{port}", codec, session.sampling_rate)


def opus_samples(packet: bytes) -> int:
    """Return how long an Opus packet plays (RFC 6716, 3.1), in 1/48000 s; 0 if damaged."""
    if not packet:
        return 0
    config, code = packet[0] >> 3, packet[0] & 3
    if config < 12:
        frame = (480, 960, 1920, 2880)[config % 4]
    elif config < 16:
        frame = (480, 960)[config % 2]
    else:
        frame = (120, 240, 480, 960)[config % 4]
    frames = (1, 2, 2, packet[1] & 0x3F if len(packet) > 1 else 0)[code]
    samples = frame * frames
    return samples if samples <= 5760 else 0


def _crc_table() -> tuple[int, ...]:
    table = []
    for value in range(256):
        crc = value << 24
        for _ in range(8):
            crc = (crc << 1) ^ (0x04C11DB7 if crc & 0x80000000 else 0)
        table.append(crc & 0xFFFFFFFF)
    return tuple(table)


_CRC = _crc_table()


class OggOpus:
    """Wraps Opus packets so that ffmpeg can read them from a pipe (RFC 7845)."""

    def __init__(self) -> None:
        self._pages = 0
        self._samples = 0

    def head(self) -> bytes:
        about = b"OpusHead" + struct.pack("<BBHIhB", 1, 1, 0, OPUS_CLOCK, 0, 0)
        name = b"homekit-cameras"
        tags = b"OpusTags" + struct.pack("<I", len(name)) + name + struct.pack("<I", 0)
        return self._page(about, first=True) + self._page(tags)

    def packet(self, data: bytes) -> bytes:
        self._samples += opus_samples(data)
        return self._page(data)

    def _page(self, data: bytes, *, first: bool = False) -> bytes:
        lengths = bytes([255] * (len(data) // 255) + [len(data) % 255])
        start = struct.pack(
            "<4sBBqII", b"OggS", 0, 2 if first else 0, self._samples, 1, self._pages
        )
        self._pages += 1
        rest = bytes([len(lengths)]) + lengths + data
        crc = 0
        for byte in start + b"\0\0\0\0" + rest:
            crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC[(crc >> 24) ^ byte]
        return start + struct.pack("<I", crc) + rest


class Receiver:
    """Takes the voice of one phone and decrypts it.

    HAP-python's own receiver has a thread that takes up to half a second to
    end, and all live views would stand still meanwhile.
    """

    def __init__(
        self, address: str, sender: str | None, key: bytes, on_payload: Callable[[bytes], None]
    ) -> None:
        self._sender = sender
        self._on_payload = on_payload
        # The number of the sound that goes to the phone, with the same key.
        self.own_ssrc: int | None = None
        # Whether the log has said that such sound came back.
        self._told = False
        self._last: int | None = None
        self._reading = False
        self._socket: socket.socket | None = None
        self.local_port = DISCARD_PORT
        sock = None
        try:
            self._srtp = pylibsrtp.Session(
                pylibsrtp.Policy(
                    key=key,
                    ssrc_type=pylibsrtp.Policy.SSRC_ANY_INBOUND,
                    srtp_profile=pylibsrtp.Policy.SRTP_PROFILE_AES128_CM_SHA1_80,
                )
            )
            family = socket.AF_INET6 if ":" in address else socket.AF_INET
            sock = socket.socket(family, socket.SOCK_DGRAM)
            sock.setblocking(False)
            sock.bind((address, 0))
        except (OSError, ValueError, pylibsrtp.Error) as err:
            # A live view without talking is better than none.
            log.warning("No talking in this live view: %s", err)
            if sock is not None:
                sock.close()
            return
        self._socket = sock
        self.local_port = int(sock.getsockname()[1])

    def start(self, audio_config: dict[str, object]) -> None:
        """Listen from now on. HAP-python calls this when the view has started."""
        if self._socket is not None and not self._reading:
            asyncio.get_running_loop().add_reader(self._socket, self._read)
            self._reading = True

    def stop(self) -> None:
        sock, self._socket = self._socket, None
        if sock is not None:
            if self._reading:
                asyncio.get_running_loop().remove_reader(sock)
            sock.close()

    def _read(self) -> None:
        # Not all at once, so that nobody can keep the live views waiting.
        for _ in range(MAX_WAITING):
            if self._socket is None:
                return
            try:
                data, sender = self._socket.recvfrom(2048)
            except OSError:
                return
            if len(data) < 12 or data[1] in _RTCP_TYPES:
                continue
            if not is_allowed_sender(sender[:2], self._sender):
                continue
            if int.from_bytes(data[8:12]) == self.own_ssrc:
                # Our own sound that somebody sent back.
                if not self._told:
                    self._told = True
                    log.debug("Talking: dropped sound with the number of the camera's own stream")
                continue
            try:
                packet = parse_rtp_packet(self._srtp.unprotect(data))
            except (ValueError, IndexError, struct.error, pylibsrtp.Error):
                continue
            if self._last is not None:
                ahead = (packet.sequence_number - self._last) % _SEQUENCES
                if not 0 < ahead < _SEQUENCES // 2:
                    # It is too late for this one.
                    continue
            self._last = packet.sequence_number
            if opus_samples(packet.payload):
                self._on_payload(packet.payload)


class NotHeard:
    """Stands in for a receiver in a view that began before talking was offered."""

    local_port = DISCARD_PORT

    def start(self, audio_config: dict[str, object]) -> None:
        pass

    def stop(self) -> None:
        pass


class Talk:
    """The speaker of one camera. One phone at a time can talk through it."""

    def __init__(
        self, label: Callable[[], str], open_session: Callable[[], Awaitable[TalkSession]]
    ) -> None:
        self._label = label
        self._open_session = open_session
        self._who: Hashable = None
        # When the one who talks last said something.
        self._heard = float("-inf")
        self._not_before = float("-inf")
        self._waiting: deque[bytes] = deque(maxlen=MAX_WAITING)
        self._arrived = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._last_target: tuple[TalkTarget, float] | None = None
        self.last_error: str | None = None

    @property
    def talking(self) -> bool:
        return self._task is not None

    def hear(self, who: Hashable, payload: bytes) -> None:
        """Take a packet of the voice of a phone, named by its live view."""
        now = asyncio.get_running_loop().time()
        says_something = len(payload) > SILENT_BYTES
        if who != self._who:
            if not says_something or now - self._heard < HOLD:
                return
            self._who = who
        if says_something:
            self._heard = now
        if self._task is None:
            if not says_something or now < self._not_before:
                return
            self._task = asyncio.create_task(self._run())
        self._waiting.append(payload)
        self._arrived.set()

    async def stop(self) -> None:
        if (task := self._task) is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            target = await self._open()
            log.info("%s: someone talks through the camera", self._label())
            while await self._something(QUIET):
                await self._speak(target)
                self._last_target = target, loop.time()
            self.last_error = None
            log.info("%s: the talk is over", self._label())
        except (ProtectError, FfmpegError, OSError, TimeoutError) as err:
            self._failed(str(err) or "The sound could not be sent in time")
        except Exception:
            log.exception("%s: talking failed", self._label())
            self._failed("Unexpected, see the log")
        finally:
            self._task = None
            self._waiting.clear()
            self._arrived.clear()

    def _failed(self, reason: str) -> None:
        self._not_before = asyncio.get_running_loop().time() + RETRY
        self.last_error = f"Talk: {reason}"
        log.warning("%s: %s", self._label(), self.last_error)

    async def _open(self) -> TalkTarget:
        try:
            target = TalkTarget.from_session(await self._open_session())
        except ProtectBusyError:
            if self._last_target is not None:
                target, used = self._last_target
                if asyncio.get_running_loop().time() - used < REUSE:
                    return target
            raise
        # Also when the sound then fails: the console may keep this talk open.
        self._last_target = target, asyncio.get_running_loop().time()
        return target

    async def _something(self, patience: float) -> bool:
        """Wait for packets. False once nobody has said anything for a while."""
        if asyncio.get_running_loop().time() - self._heard > QUIET:
            return False
        try:
            async with asyncio.timeout(patience):
                await self._arrived.wait()
        except TimeoutError:
            return False
        return True

    async def _speak(self, target: TalkTarget) -> None:
        """Send what comes until the next pause."""
        ogg = OggOpus()
        command = talk_command(target.url, target.codec, target.sample_rate)
        process = await Process.start(command, f"{self._label()} talk", stdin=True)
        try:
            process.stdin.write(ogg.head())
            while await self._something(PAUSE):
                self._arrived.clear()
                while self._waiting:
                    process.stdin.write(ogg.packet(self._waiting.popleft()))
                async with asyncio.timeout(WRITE_TIMEOUT):
                    await process.stdin.drain()
                if process.ended:
                    raise ConnectionError
        except ConnectionError as err:
            # Its words have the address of the camera, so they are not for the page.
            log.debug("ffmpeg for talking ended: %s", process.last_words)
            raise FfmpegError("ffmpeg could not send the sound to the camera") from err
        finally:
            await process.stop()
