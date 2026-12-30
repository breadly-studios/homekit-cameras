"""The Apple Home side: a bridge with one accessory per camera."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import ipaddress
import json
import logging
import threading
import time
from collections import Counter
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pylibsrtp
from pyhap import camera as hap
from pyhap import tlv
from pyhap.accessory import Bridge
from pyhap.accessory_driver import AccessoryDriver
from pyhap.const import CATEGORY_BRIDGE
from pyhap.hap_handler import HAP_TLV_STATES, HAP_TLV_TAGS
from pyhap.hap_protocol import HAPServerProtocol
from pyhap.hap_server import HAPServer
from pyhap.hds_recording import RecordingPacket
from pyhap.hksv_recording import AudioSampleRate, SelectedRecordingConfiguration

from . import statefile
from .config import Config
from .ffmpeg import FfmpegError, LiveRequest, RecordingRequest, SrtpTarget
from .lights import LightAccessory, Write
from .live import LiveView, Wish
from .registry import Known
from .talk import NotHeard, Receiver, Talk
from .video import PREBUFFER_SECONDS, CameraVideo
from .whereabouts import Whereabouts, network_of

log = logging.getLogger(__name__)

# Apple's own cameras stop at 1080p in this mode.
RESOLUTIONS = [
    [1920, 1080, 30],
    [1280, 960, 30],
    [1280, 720, 30],
    [1024, 768, 30],
    [640, 480, 30],
    [640, 360, 30],
    [480, 360, 30],
    [480, 270, 30],
    [320, 240, 30],
    [320, 240, 15],  # Apple Watch
    [320, 180, 30],
]
LIVE_VIEWS = 4
MAX_PREPARED = 16
PROFILES = {0: "baseline", 1: "main", 2: "high"}
LEVELS = {0: "3.1", 1: "3.2", 2: "4.0"}
SAMPLE_RATES = {
    AudioSampleRate.KHZ_8: 8000,
    AudioSampleRate.KHZ_16: 16000,
    AudioSampleRate.KHZ_24: 24000,
    AudioSampleRate.KHZ_32: 32000,
    AudioSampleRate.KHZ_44_1: 44100,
    AudioSampleRate.KHZ_48: 48000,
}
# A phone reports back every few seconds. Without reports it is gone.
VIEWER_TIMEOUT = 30.0
# End a view after this time if nothing can tell whether the phone is there.
UNWATCHED_LIMIT = 1800.0
# Connections of devices that have not proved to be paired. Someone who types
# the pairing code by hand may need a few minutes.
MAX_STRANGERS = 64
STRANGERS_PER_ADDRESS = 4
# What one connection may send before it is encrypted. Pairing takes three
# requests of less than 1 kB each, and two more for each wrong code.
STRANGER_REQUESTS = 20
STRANGER_BYTES = 65536
STRANGER_STEPS = 300
STRANGER_TIMEOUT = 300.0
# How often and how far apart to try once more when the app ends and the
# pairing could not be stored. Docker waits 10 seconds in all.
LAST_TRIES = (0.0, 1.0, 2.0)
# How long the answer to a removal may take before the removed device is cut off.
FAREWELL = 1.0
_BASE36 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def setup_uri(pin: str, setup_id: str) -> str:
    """Return the text of the pairing QR code for a bridge."""
    over_ip = 2
    payload = CATEGORY_BRIDGE << 31 | over_ip << 27 | int(pin.replace("-", ""))
    code = ""
    while payload:
        payload, digit = divmod(payload, 36)
        code = _BASE36[digit] + code
    return f"X-HM://{code:0>9}{setup_id}"


class ViewerWatch(asyncio.DatagramProtocol):
    """Listens for the phone's reports about a live view (RTCP)."""

    def __init__(self, target: SrtpTarget, on_loss: Callable[[float], None]) -> None:
        self.last_heard = asyncio.get_running_loop().time()
        self._viewer = target.address
        self._ssrc = target.ssrc
        self._on_loss = on_loss
        self._srtp = pylibsrtp.Session(
            pylibsrtp.Policy(
                key=base64.b64decode(target.key),
                ssrc_type=pylibsrtp.Policy.SSRC_ANY_INBOUND,
                srtp_profile=pylibsrtp.Policy.SRTP_PROFILE_AES128_CM_SHA1_80,
            )
        )

    def datagram_received(self, data: bytes, addr: tuple[str | Any, int]) -> None:
        try:
            report = self._srtp.unprotect_rtcp(data)
        except (pylibsrtp.Error, ValueError):
            report = None
        # Anyone on the network can send something here. It counts only from
        # the viewer's address, or with the key when it comes from another.
        if report is None and addr[0] != self._viewer:
            return
        self.last_heard = asyncio.get_running_loop().time()
        if report is None:
            return
        if (loss := reported_loss(report, self._ssrc)) is not None:
            self._on_loss(loss)


def reported_loss(rtcp: bytes, ssrc: int) -> float | None:
    """Return the share of packets that a receiver report (RFC 3550) misses."""
    while len(rtcp) >= 8:
        count, kind, words = rtcp[0] & 0x1F, rtcp[1], int.from_bytes(rtcp[2:4])
        # Sender reports have 20 more bytes in front of the same blocks.
        start = {200: 28, 201: 8}.get(kind, len(rtcp))
        for at in range(start, min(start + count * 24, len(rtcp) - 23), 24):
            if int.from_bytes(rtcp[at : at + 4]) == ssrc:
                return rtcp[at + 4] / 256
        rtcp = rtcp[(words + 1) * 4 :]
    return None


@dataclass
class _Session:
    view: LiveView
    watch: asyncio.Task[None] | None = None


class Recorder:
    """What HAP-python calls to buffer and record (its RecordingProducer)."""

    prebuffer_ms = int(PREBUFFER_SECONDS * 1000)

    def __init__(self, video: CameraVideo) -> None:
        self._video = video

    async def set_armed(self, armed: bool) -> None:
        log.info("%s: recording turned %s", self._video.name, "on" if armed else "off")
        if armed:
            self._video.buffer.start()
        else:
            await self._video.buffer.stop()

    async def record(
        self, selected: SelectedRecordingConfiguration, audio: bool
    ) -> AsyncGenerator[RecordingPacket, None]:
        size = selected.video.attributes[0]
        profile, level = selected.video.profile, selected.video.level
        request = RecordingRequest(
            width=size.width,
            height=size.height,
            fps=size.frame_rate,
            max_kbps=selected.video.bitrate_kbps or 2000,
            profile=PROFILES.get(profile if isinstance(profile, int) else profile[0], "high"),
            level=LEVELS.get(level if isinstance(level, int) else level[0], "4.0"),
            fragment_ms=selected.recording.media_containers[0].fragment_length_ms,
            audio=audio,
            audio_hz=SAMPLE_RATES.get(selected.audio.sample_rate, 32000),
            audio_kbps=selected.audio.max_audio_bitrate_kbps or 64,
        )
        fragments = self._video.record(request)
        try:
            async for fragment in fragments:
                yield RecordingPacket(fragment.data)
        except FfmpegError as err:
            self._video.last_error = f"Recording: {err}"
            log.warning("%s: %s", self._video.name, self._video.last_error)
            raise
        finally:
            await fragments.aclose()
        # The fragments go out before the end is known, so mark it separately.
        yield RecordingPacket(b"", is_last=True)

    async def close(self) -> None:
        await self._video.buffer.stop()


class TurnedOff(Exception):
    """Nobody may see the camera now."""


class CameraAccessory(hap.Camera):  # type: ignore[misc]
    """One camera in Apple Home, in the established (not iOS 27) mode."""

    def __init__(
        self,
        driver: AccessoryDriver,
        known: Known,
        video: CameraVideo,
        address: str,
        whereabouts: Whereabouts,
        *,
        recording: bool,
    ) -> None:
        options: dict[str, Any] = {
            "video": {
                "codec": {
                    "profiles": list(hap.VIDEO_CODEC_PARAM_PROFILE_ID_TYPES.values()),
                    "levels": list(hap.VIDEO_CODEC_PARAM_LEVEL_TYPES.values()),
                },
                "resolutions": RESOLUTIONS,
            },
            "audio": {
                "codecs": [
                    {"type": "OPUS", "samplerate": 24},
                    {"type": "OPUS", "samplerate": 16},
                ]
            },
            "srtp": True,
            "address": address,
            "stream_count": LIVE_VIEWS,
        }
        if recording:
            options["recording"] = {"delegate": Recorder(video)}
        self.video = video
        self._whereabouts = whereabouts
        self._views: dict[Any, _Session] = {}
        # Set once a view has started, or failed to.
        self._starting: dict[Any, asyncio.Event] = {}
        self._talk: Talk | None = None
        super().__init__(options, driver, known.name, aid=known.aid)
        self.set_info_service(
            manufacturer="Ubiquiti",
            model=known.model or "UniFi Protect camera",
            serial_number=known.mac or str(known.aid),
            firmware_revision="1.0",
        )
        self._motion = None if recording else self._add_plain_motion_sensor()
        self._ring: Any = None
        # Where the numbers begin that were kept for a doorbell.
        self._doorbell_place: int | None = None
        # Added last, so the numbers of the other services never move.
        if known.doorbell:
            self.offer_doorbell()

    def _add_plain_motion_sensor(self) -> Any:
        """Add the motion sensor that otherwise comes with the recording services.

        Automations and notifications go by a service's number. So each service
        keeps the number that it has with recording, and the numbers of the
        missing ones stay free.
        """
        self._skip_numbers("CameraOperatingMode", 1)
        sensor = self.add_preload_service("MotionSensor", chars=["StatusActive"])
        sensor.configure_char("StatusActive", value=True)
        self._skip_numbers("CameraRecordingManagement", 1)
        self._skip_numbers("DataStreamTransportManagement", 0)
        return sensor.get_characteristic("MotionDetected")

    def offer_doorbell(self) -> bool:
        """Offer a doorbell button. Return whether it is new.

        It gets the same numbers whether it is known from the start or found
        later, when the speaker may already come after its place.
        """
        if self._ring is not None:
            return False
        numbers = self.iid_manager
        after = numbers.counter
        if self._doorbell_place is not None:
            numbers.counter = self._doorbell_place
        doorbell = self.add_preload_service("Doorbell")
        numbers.counter = max(after, numbers.counter)
        self.set_primary_service(doorbell)
        self._ring = doorbell.get_characteristic("ProgrammableSwitchEvent")
        return True

    def offer_talk(self, talk: Talk) -> None:
        """Let phones talk through this camera.

        HAP-python's own option would put the speaker in the middle, and the
        numbers of all services after it would move. So it comes last, and
        always after the place of a doorbell.
        """
        if self._talk is not None:
            return
        self._talk = talk
        if self._ring is None:
            self._doorbell_place = self.iid_manager.counter
            self._skip_numbers("Doorbell", 0)
        self.add_preload_service("Speaker").configure_char("Mute", value=False)
        self.support_talkback = True

    @property
    def offers_talk(self) -> bool:
        return self._talk is not None

    def create_talkback_receiver(
        self, session_id: Any, srtp_key_and_salt: bytes, is_ipv6: bool, controller_address: str
    ) -> Receiver:
        def hear(payload: bytes) -> None:
            if self._talk is not None:
                self._talk.hear(session_id, payload)

        return Receiver(self.stream_address, controller_address, srtp_key_and_salt, hear)

    def _skip_numbers(self, service: str, optional: int) -> None:
        required = self.driver.loader.get_service(service).characteristics
        self.iid_manager.counter += 1 + len(required) + optional

    def set_motion_detected(self, detected: bool, sensors: Any = None) -> None:
        if self._motion is not None:
            self._motion.set_value(detected)
        else:
            super().set_motion_detected(detected, sensors)

    def ring(self) -> None:
        if self._ring is not None:
            self._ring.set_value(0)

    def recording_configuration_selected(self, configuration: Any) -> None:
        size = configuration.video.attributes[0]
        self.video.set_recording_size(size.width, size.height)

    @property
    def streaming_allowed(self) -> bool:
        """Whether the camera is on in Apple Home, which only one with recording can tell.

        HAP-python refuses and ends live views by this.
        """
        return bool(self.homekit_camera_active and super().streaming_allowed)

    async def async_get_snapshot(self, image_size: dict[str, Any]) -> bytes:
        width = int(image_size.get("image-width", 1280))
        height = int(image_size.get("image-height", 720))
        if self.streaming_allowed:
            image = await self.video.snapshot(width, height)
            # It may have been turned off meanwhile.
            if self.streaming_allowed:
                return image
        raise TurnedOff("The camera is turned off in Apple Home")

    def set_endpoints(self, value: str, stream_idx: int | None = None) -> str:
        """Prepare a view, and drop the oldest ones that never started."""
        waiting = [k for k in self.sessions if k not in self._views and k not in self._starting]
        for session_id in waiting[: max(0, len(waiting) + 1 - MAX_PREPARED)]:
            self._close_talkback(self.sessions.pop(session_id))
        return str(super().set_endpoints(value, stream_idx))

    async def start_stream(self, session_info: dict[str, Any], config: dict[str, Any]) -> bool:
        session_id = session_info["id"]
        if session_id in self._views or session_id in self._starting:
            # A second ffmpeg would run on without an owner.
            return True
        if len(self._views.keys() | self._starting.keys()) >= LIVE_VIEWS:
            log.warning("%s: no live view: %d are open", self.display_name, LIVE_VIEWS)
            return False
        started = self._starting[session_id] = asyncio.Event()
        if isinstance(receiver := session_info.get("audio_backchannel"), Receiver):
            receiver.own_ssrc = config.get("a_ssrc")
        try:
            return await self._start_view(session_id, config)
        finally:
            if not session_info.get("audio_backchannel"):
                # HAP-python starts it next. This view was prepared without one.
                session_info["audio_backchannel"] = NotHeard()
            del self._starting[session_id]
            started.set()

    async def _start_view(self, session_id: Any, config: dict[str, Any]) -> bool:
        try:
            request = live_request(config)
            check_target(request.video.address, self.stream_address)
            careful = request.not_at_home or self._whereabouts.not_at_home(request.video.address)
            log.info(
                "%s: live view for %s: %d kbit/s, sound packets of %d ms; %s",
                *(self.display_name, request.video.address, request.max_kbps),
                *(request.audio_frame_ms, careful or "at home"),
            )
            view = await self.video.live(
                Wish(request, careful), lambda reason: self._view_ended(session_id, reason)
            )
        except (FfmpegError, KeyError, ValueError) as err:
            log.warning("%s: no live view: %s", self.display_name, err)
            self.video.last_error = f"Live view: {err}"
            return False
        session = self._views[session_id] = _Session(view)
        session.watch = asyncio.create_task(self._watch_viewer(session_id, request.video, view))
        self.video.live_views = len(self._views)
        return True

    async def reconfigure_stream(
        self, session_info: dict[str, Any], config: dict[str, Any]
    ) -> bool:
        """Follow the phone to another size or bit rate."""
        if (starting := self._starting.get(session_info["id"])) is not None:
            await starting.wait()
        if (session := self._views.get(session_info["id"])) is None:
            return False
        old = session.view.request
        log.info("%s: the phone asks for %s", self.display_name, _short(config))
        session.view.ask(
            width=_within(config.get("width", old.width), 16, RESOLUTIONS[0][0]),
            height=_within(config.get("height", old.height), 16, RESOLUTIONS[0][1]),
            fps=_within(config.get("fps", old.fps), 1, RESOLUTIONS[0][2]),
            max_kbps=config.get("v_max_bitrate") or old.max_kbps,
        )
        return True

    async def stop_stream(self, session_info: dict[str, Any]) -> None:
        # HAP-python does not wait for a start before it passes on a stop.
        if (starting := self._starting.get(session_info["id"])) is not None:
            await starting.wait()
        session = self._views.pop(session_info["id"], None)
        self.video.live_views = len(self._views)
        if session is not None:
            if session.watch is not None and session.watch is not asyncio.current_task():
                session.watch.cancel()
            self.video.view_ended()
            await session.view.stop()

    def _view_ended(self, session_id: Any, reason: str) -> None:
        log.warning("%s: live view ended: %s", self.display_name, reason)
        self.video.last_error = f"Live view: {reason}"
        self.driver.add_job(self._drop_view, session_id)

    async def _drop_view(self, session_id: Any) -> None:
        """End a view that the phone did not end itself."""
        info = self.sessions.pop(session_id, None)
        await self.stop_stream({"id": session_id})
        if info is not None:
            self._close_talkback(info)
            self.set_streaming_available(info["stream_idx"])

    async def cut_off(self) -> None:
        """End all live views and recordings, as one may be of a removed device.

        Neither belongs to a connection of the control channel, so nothing tells
        whose they are. The others open theirs again.
        """
        if self._hds_listener is not None:
            self._hds_listener._pending.clear()
        for connection in list(self._hds_connections):
            connection.close()
        for session_id in {*self._starting, *self._views}:
            await self._drop_view(session_id)

    async def stop(self) -> None:
        await super().stop()
        for session_id in {*self._starting, *self._views}:
            await self.stop_stream({"id": session_id})
        for info in self.sessions.values():
            self._close_talkback(info)
        if self._talk is not None:
            await self._talk.stop()

    async def _watch_viewer(self, session_id: Any, target: SrtpTarget, view: LiveView) -> None:
        # HAP-python tells the phone to send its reports to this port.
        loop = asyncio.get_running_loop()
        try:
            transport, watch = await loop.create_datagram_endpoint(
                lambda: ViewerWatch(target, view.report),
                local_addr=(self.stream_address, target.port),
            )
        except OSError as err:
            log.warning(
                "%s: cannot tell when the viewer leaves (%s), ending the live view in %d minutes",
                *(self.display_name, err, UNWATCHED_LIMIT // 60),
            )
            await asyncio.sleep(UNWATCHED_LIMIT)
            await self._drop_view(session_id)
            return
        try:
            while loop.time() - watch.last_heard < VIEWER_TIMEOUT:
                await asyncio.sleep(1)
        finally:
            transport.close()
        log.info("%s: the viewer is gone, ending the live view", self.display_name)
        await self._drop_view(session_id)


def check_target(address: str, own: str) -> None:
    """Raise if a phone cannot have this address.

    One in this computer itself is only possible while the bridge is there too.
    """
    ip = ipaddress.ip_address(address)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    inside = ip.is_loopback and not ipaddress.ip_address(own).is_loopback
    if inside or ip.is_multicast or ip.is_unspecified:
        raise ValueError(f"{address} cannot be the address of a phone")


def live_request(config: dict[str, Any]) -> LiveRequest:
    """Translate HAP-python's stream configuration."""
    address = str(ipaddress.ip_address(config["address"]))
    audio = None
    if "a_ssrc" in config:
        audio = SrtpTarget(
            address,
            config["a_port"],
            config["a_srtp_key"],
            config["a_ssrc"],
            _byte(config["a_payload_type"]),
        )
    return LiveRequest(
        width=_within(config["width"], 16, RESOLUTIONS[0][0]),
        height=_within(config["height"], 16, RESOLUTIONS[0][1]),
        fps=_within(config["fps"], 1, RESOLUTIONS[0][2]),
        max_kbps=config.get("v_max_bitrate") or 2000,
        profile=PROFILES.get(_byte(config["v_profile_id"]), "high"),
        level=LEVELS.get(_byte(config["v_level"]), "4.0"),
        packet_size=min(_byte(config.get("v_max_mtu", 1316)), 1378),
        video=SrtpTarget(
            address,
            config["v_port"],
            config["v_srtp_key"],
            config["v_ssrc"],
            _byte(config["v_payload_type"]),
        ),
        audio=audio,
        audio_khz=config.get("a_sample_rate", 16),
        audio_kbps=config.get("a_max_bitrate", 24),
        audio_frame_ms=config.get("a_packet_time", 20),
    )


def _short(config: dict[str, Any]) -> str:
    size = f"{config.get('width', '?')}x{config.get('height', '?')} at {config.get('fps', '?')} fps"
    return f"{size} and {config.get('v_max_bitrate', '?')} kbit/s"


def _within(value: int, low: int, high: int) -> int:
    return max(low, min(value, high))


def _byte(value: bytes | int) -> int:
    return value if isinstance(value, int) else int.from_bytes(value, "little")


def _check_state(text: str) -> bool:
    """Raise if this is not the state that HAP-python stores."""
    state = json.loads(text)
    for key in ("mac", "private_key", "public_key", "paired_clients"):
        state[key]
    return True


class Connections(dict[Any, Any]):
    """The open connections of HAP-python, with a limit for strangers.

    Anyone on the network can connect. Only a paired phone gets further, and
    HAP-python waits 90 hours for the others.
    """

    def __setitem__(self, handle: Any, connection: Any) -> None:
        super().__setitem__(handle, connection)
        strangers = [c for c in self.values() if c.hap_crypto is None]
        same = [c for c in strangers if c.peername[0] == connection.peername[0]]
        if len(same) > STRANGERS_PER_ADDRESS:
            strangers = same
        elif len(strangers) <= MAX_STRANGERS:
            return
        # First those that never asked for anything a phone would ask for. One
        # that has given the right code only goes when there is no other. The
        # newest stays: it had no time to ask yet.
        strangers = [c for c in strangers if c is not connection]
        strangers = (
            [c for c in strangers if c.is_silent]
            or [c for c in strangers if not c.knows_code]
            or strangers
        )
        # Whoever has the most loses its oldest, so that one device which
        # opens many cannot push out a phone that is just connecting.
        count = Counter(c.peername[0] for c in strangers)
        address = max(count, key=lambda a: count[a])
        next(c for c in strangers if c.peername[0] == address).cut()

    def close_silent(self) -> None:
        oldest = time.time() - STRANGER_TIMEOUT
        for connection in list(self.values()):
            if connection.hap_crypto is None and connection.last_activity < oldest:
                connection.cut()


class Connection(HAPServerProtocol):  # type: ignore[misc]
    """A connection with limits until it is encrypted, which only a paired phone gets to."""

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self._received = 0
        self._requests = 0
        self._steps = 0
        self._farewell: asyncio.TimerHandle | None = None
        # Whether it has yet to begin to pair or to prove that it is paired,
        # and whether it has given the right pairing code.
        self.is_silent = True
        self.knows_code = False

    def cut(self) -> None:
        """Close without waiting for the other side to take what is left."""
        self.close()
        if self.transport is not None:
            self.transport.abort()

    def close(self) -> None:
        super().close()
        transport = self.transport
        waiting = transport is not None and transport.get_write_buffer_size()
        if transport is not None and waiting and self._farewell is None:
            self._farewell = self.loop.call_later(FAREWELL, transport.abort)

    def connection_lost(self, exc: BaseException | None) -> None:
        super().connection_lost(exc)
        if self._farewell is not None:
            self._farewell.cancel()

    def data_received(self, data: bytes) -> None:
        if self.hap_crypto is None:
            self._received += len(data)
            if self._received > STRANGER_BYTES:
                self._refuse()
                return
        super().data_received(data)

    def _process_one_event(self) -> bool:
        # Counted here, because one piece of data can hold many requests.
        if self.hap_crypto is None:
            self._steps += 1
            too_many = self._requests >= STRANGER_REQUESTS and self.request is not None
            if too_many or self._steps > STRANGER_STEPS:
                self._refuse()
                return False
        return bool(super()._process_one_event())

    def _process_response(self, response: Any) -> None:
        self._requests += 1
        if self.hap_crypto is None:
            self._note_progress(response)
        super()._process_response(response)

    def _note_progress(self, response: Any) -> None:
        if response.status_code != 200 or self.handler.path not in ("/pair-setup", "/pair-verify"):
            return
        with contextlib.suppress(IndexError, KeyError, ValueError):
            answer = tlv.decode(response.body)
            if HAP_TLV_TAGS.ERROR_CODE not in answer:
                self.is_silent = False
                if self.handler.path == "/pair-setup":
                    self.knows_code = answer[HAP_TLV_TAGS.SEQUENCE_NUM] >= HAP_TLV_STATES.M4

    def _refuse(self) -> None:
        log.info("%s sent too much without being paired, closing", self.peername)
        self.cut()


class Server(HAPServer):  # type: ignore[misc]
    """HAP-python's server with our connections."""

    async def async_start(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.server = await loop.create_server(
            lambda: Connection(loop, self.connections, self.accessory_handler), *self._addr_port
        )
        self.async_cleanup_connections()


class Driver(AccessoryDriver):  # type: ignore[misc]
    """Says how far a phone gets with pairing, and stores the pairing safely."""

    def __init__(self, **options: Any) -> None:
        super().__init__(**options)
        self.http_server: Any = Server((self._listen_address, self.state.port), self)
        self.http_server.connections = Connections()
        self._persisting = threading.Lock()
        self.unsaved = False

    def persist(self) -> None:
        """Write the state so that neither a crash nor a power cut loses it.

        HAP-python calls this from several threads. It does not wait for the
        disk itself and keeps no copy.
        """
        with self._persisting:
            text = io.StringIO()
            self.encoder.persist(text, self.state)
            try:
                statefile.write(Path(self.persist_file), text.getvalue())
                if self.unsaved:
                    log.info("The pairing is stored again")
                self.unsaved = False
            except OSError as err:
                if not self.unsaved:
                    log.error("Cannot store the pairing, a restart would lose changes: %s", err)
                self.unsaved = True

    def keep_copy(self) -> None:
        with self._persisting:
            statefile.keep_copy(Path(self.persist_file), _check_state)

    def config_changed(self) -> None:
        """Tell Apple Home about new accessories, without waiting for the disk."""
        self.state.increment_config_version()
        self.async_persist()
        self.update_advertisement()

    def setup_srp_verifier(self) -> None:
        log.info("Pairing: a phone started")
        super().setup_srp_verifier()

    def register_failed_pairing_attempt(self) -> None:
        log.warning("Pairing: the phone sent a wrong code")
        super().register_failed_pairing_attempt()

    def pair(self, *args: Any) -> bool:
        done = bool(super().pair(*args))
        log.info("Pairing: %s", "done" if done else "refused")
        return done

    def unpair(self, client_uuid: Any) -> None:
        super().unpair(client_uuid)
        # HAP-python leaves the open connections of a removed phone alone. It
        # may have removed itself, so its answer goes out first.
        self.loop.call_later(FAREWELL, self._cut_off_removed)

    def _cut_off_removed(self) -> None:
        for connection in list(self.http_server.connections.values()):
            client = connection.handler.client_uuid
            if client is not None and client not in self.state.paired_clients:
                connection.close()
        for accessory in getattr(self.accessory, "accessories", {}).values():
            if isinstance(accessory, CameraAccessory):
                self.add_job(accessory.cut_off)


class QuietBridge(Bridge):  # type: ignore[misc]
    """A bridge that shows the pairing code on the status page only."""

    def setup_message(self) -> None:
        log.info("Not paired yet. The pairing code is on the status page")


class HomeKit:
    """The bridge, its network service and its stored pairing."""

    def __init__(self, config: Config, path: Path) -> None:
        self._recording = config.recording
        self.is_new = statefile.read(path, _check_state) is None
        self._driver = Driver(
            loop=asyncio.get_running_loop(),
            address=config.homekit_address,
            port=config.homekit_port,
            persist_file=str(path),
            advertise=config.advertise,
        )
        self._bridge = QuietBridge(self._driver, config.homekit_name)
        self._bridge.set_info_service(
            manufacturer="homelab", model="homekit-cameras", serial_number="1"
        )
        address = str(self._driver.state.address)
        nearby = network_of(address)
        self._whereabouts = Whereabouts(config.home_hubs, config.home_networks or (nearby,))
        self.accessories: dict[str, CameraAccessory] = {}
        self.lights: dict[str, LightAccessory] = {}
        self._started = False

    def keep_copy(self) -> None:
        """Keep a good copy of a pairing from an older version, which had none."""
        self._driver.keep_copy()

    @property
    def paired(self) -> bool:
        return bool(self._driver.state.paired)

    @property
    def unsaved(self) -> bool:
        """Whether the last change of the pairing is not on the disk yet."""
        return bool(self._driver.unsaved)

    @property
    def pin(self) -> str:
        return str(self._driver.state.pincode.decode())

    @property
    def uri(self) -> str:
        return setup_uri(self.pin, self._driver.state.setup_id)

    @property
    def host(self) -> str:
        return str(self._driver.state.address)

    @property
    def address(self) -> str:
        return f"{self._driver.state.address}:{self._driver.state.port}"

    @property
    def home_hubs(self) -> int:
        """How many devices are known that can be a home hub."""
        return len(self._whereabouts.hubs)

    async def add(self, camera_id: str, known: Known, video: CameraVideo) -> None:
        """Offer a camera."""
        accessory = CameraAccessory(
            self._driver,
            known,
            video,
            self._driver.state.address,
            self._whereabouts,
            recording=self._recording,
        )
        self._bridge.add_accessory(accessory)
        self.accessories[camera_id] = accessory
        if self._started:
            accessory.restore_accessory_state()
            self._use_stored_selection(accessory)
            self._driver.add_job(accessory.run)
            self._driver.config_changed()

    async def remove(self, camera_id: str) -> None:
        accessory = self.accessories.pop(camera_id, None)
        if accessory is not None:
            del self._bridge.accessories[accessory.aid]
            await accessory.stop()
            self._driver.config_changed()

    def offer_doorbell(self, camera_id: str) -> None:
        """Offer the button of a camera that is offered already."""
        if self.accessories[camera_id].offer_doorbell() and self._started:
            self._driver.config_changed()

    def offer_talk(self, camera_id: str, talk: Talk) -> None:
        """Let phones talk through a camera that is offered already."""
        self.accessories[camera_id].offer_talk(talk)
        if self._started:
            self._driver.config_changed()

    def add_light(self, light_id: str, known: Known, write: Write) -> None:
        """Offer a light."""
        light = self.lights[light_id] = LightAccessory(self._driver, known, write)
        self._bridge.add_accessory(light)
        if self._started:
            self._driver.config_changed()

    def remove_light(self, light_id: str) -> None:
        if (light := self.lights.pop(light_id, None)) is not None:
            del self._bridge.accessories[light.aid]
            self._driver.config_changed()

    async def start(self) -> None:
        self._driver.add_accessory(self._bridge)
        for accessory in self.accessories.values():
            self._use_stored_selection(accessory)
        await self._driver.async_start()
        if self._driver.advertiser is not None:
            self._whereabouts.watch(self._driver.advertiser)
        self._started = True
        self._tidy = asyncio.create_task(self._keep_tidy())
        log.info("HomeKit listens on %s", self.address)

    @staticmethod
    def _use_stored_selection(accessory: CameraAccessory) -> None:
        if (selected := accessory.selected_recording_configuration) is not None:
            accessory.recording_configuration_selected(selected)

    async def _keep_tidy(self) -> None:
        while True:
            await asyncio.sleep(10)
            self._driver.http_server.connections.close_silent()
            if self._driver.unsaved:
                self._driver.async_persist()

    async def stop(self) -> None:
        await self._whereabouts.close()
        if self._started:
            self._tidy.cancel()
            with contextlib.suppress(OSError):
                await self._driver.async_stop()
            for wait in LAST_TRIES:
                if self._driver.unsaved:
                    await asyncio.sleep(wait)
                    await asyncio.to_thread(self._driver.persist)
            if self._driver.unsaved:
                log.error("The last change of the pairing is lost, look at Apple Home")
