"""A HomeKit controller for tests: what an iPhone and a home hub do.

HAP-python has a controller for paired sessions. This adds the pairing with
the setup code, live views and recordings. The SRP code is for tests only.
"""

from __future__ import annotations

# isort: off
# First, because it provides what pyhap imports.
import homekit_cameras  # noqa: F401

# isort: on

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import struct
from typing import Any
from uuid import uuid4

import pyhap.client.controller
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from pyhap import hds, hds_protocol, hksv_recording, tlv
from pyhap.client.controller import HAPClient
from pyhap.client.identity import ClientIdentity
from pyhap.hap_crypto import HAPCrypto, hap_hkdf, pad_tls_nonce
from pyhap.params import get_srp_context


class _RememberingCrypto(HAPCrypto):  # type: ignore[misc]
    """Keeps the session key, which data streams derive their keys from."""

    def __init__(self, shared_key: bytes, client_side: bool = False) -> None:
        super().__init__(shared_key, client_side=client_side)
        self.shared_key = shared_key


pyhap.client.controller.HAPCrypto = _RememberingCrypto

PAIRING_TYPE = b"application/pairing+tlv8"
# How long a recording may take on a computer with a lot of other work.
BUSY_SECONDS = 30.0


class PairingRefused(Exception):
    """The accessory did not accept the setup code."""


def _sha(*parts: bytes) -> bytes:
    return hashlib.sha512(b"".join(parts)).digest()


def _number(data: bytes) -> int:
    return int.from_bytes(data)


def _raw(number: int) -> bytes:
    return number.to_bytes((number.bit_length() + 7) // 8)


async def pair(host: str, port: int, pin: str, *, spoil_proof: bool = False) -> ClientIdentity:
    """Pair with the setup code, like the Home app does.

    With ``spoil_proof`` it sends a wrong proof of the code and goes on after
    the refusal, as only an attacker does.
    """
    client = HAPClient(ClientIdentity.generate())
    client._reader, client._writer = await asyncio.open_connection(host, port)
    reading = asyncio.create_task(client._read_loop())

    async def step(*items: bytes) -> dict[bytes, bytes]:
        frame = await client._request(b"POST", b"/pair-setup", tlv.encode(*items), PAIRING_TYPE)
        answer: dict[bytes, bytes] = tlv.decode(frame.body)
        if b"\x07" in answer:
            raise PairingRefused(answer[b"\x07"].hex())
        return answer

    try:
        group = get_srp_context(3072, hashlib.sha512, 16)
        prime, base = group["N"], group["g"]
        size = 384
        first = await step(b"\x06", b"\x01", b"\x00", b"\x00")
        salt, their_public = first[b"\x02"], first[b"\x03"]
        secret = _number(os.urandom(32))
        public = pow(base, secret, prime)
        public_raw = public.to_bytes(size)
        multiplier = _number(_sha(_raw(prime), _raw(base).rjust(size, b"\0")))
        scramble = _number(_sha(public_raw, their_public.rjust(size, b"\0")))
        private = _number(_sha(salt, _sha(b"Pair-Setup:" + pin.encode())))
        shared = pow(
            _number(their_public) - multiplier * pow(base, private, prime),
            secret + scramble * private,
            prime,
        )
        key = _sha(_raw(shared))
        mixed = bytes(a ^ b for a, b in zip(_sha(_raw(prime)), _sha(_raw(base)), strict=True))
        proof = _sha(mixed, _sha(b"Pair-Setup"), salt, _raw(public), their_public, key)
        if spoil_proof:
            with contextlib.suppress(PairingRefused):
                await step(b"\x06", b"\x03", b"\x03", public_raw, b"\x04", bytes(64))
        else:
            second = await step(b"\x06", b"\x03", b"\x03", public_raw, b"\x04", proof)
            assert second[b"\x04"] == _sha(public_raw, proof, key), "The accessory proof is wrong"

        identity = client.identity
        sealing = ChaCha20Poly1305(
            hap_hkdf(key, b"Pair-Setup-Encrypt-Salt", b"Pair-Setup-Encrypt-Info")
        )
        signing = hap_hkdf(
            key, b"Pair-Setup-Controller-Sign-Salt", b"Pair-Setup-Controller-Sign-Info"
        )
        signature = identity.private_key.sign(
            signing + identity.uuid_bytes + identity.public_key_bytes
        )
        inner = tlv.encode(
            *(b"\x01", identity.uuid_bytes, b"\x03", identity.public_key_bytes),
            *(b"\x0a", signature),
        )
        sealed = sealing.encrypt(pad_tls_nonce(b"PS-Msg05"), inner, b"")
        third = await step(b"\x06", b"\x05", b"\x05", sealed)
        opened = tlv.decode(sealing.decrypt(pad_tls_nonce(b"PS-Msg06"), third[b"\x05"], b""))
        checking = hap_hkdf(
            key, b"Pair-Setup-Accessory-Sign-Salt", b"Pair-Setup-Accessory-Sign-Info"
        )
        ed25519.Ed25519PublicKey.from_public_bytes(opened[b"\x03"]).verify(
            opened[b"\x0a"], checking + opened[b"\x01"] + opened[b"\x03"]
        )
        data = identity.to_dict() | {"accessory_ltpk": opened[b"\x03"].hex()}
        return ClientIdentity.from_dict(data)
    finally:
        reading.cancel()
        client._writer.close()


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


class Accessory:
    """Finds characteristics of one accessory by name."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.aid: int = data["aid"]
        self.services = data["services"]

    def find(self, service: str, characteristic: str, index: int = 0) -> int:
        services = [s for s in self.services if _short(s["type"]) == service]
        for char in services[index]["characteristics"]:
            if _short(char["type"]) == characteristic:
                return int(char["iid"])
        raise KeyError(characteristic)

    def value(self, service: str, characteristic: str) -> Any:
        iid = self.find(service, characteristic)
        for item in self.services:
            for char in item["characteristics"]:
                if char["iid"] == iid:
                    return char.get("value")
        raise KeyError(characteristic)

    def has(self, service: str) -> bool:
        return any(_short(s["type"]) == service for s in self.services)


def _short(uuid: str) -> str:
    return uuid.split("-")[0].lstrip("0").upper()


INFORMATION, NAME = "3E", "23"
MOTION, DETECTED = "85", "22"
DOORBELL, PRESSED = "121", "73"
STREAMING, ENDPOINTS, SELECTED = "110", "118", "117"
STATUS = "120"
RECORDING, ACTIVE, SELECTED_RECORDING = "204", "B0", "209"
RECORDING_AUDIO = "226"
SPEAKER, MUTE = "113", "11A"
LIGHT, ON, BRIGHTNESS = "43", "25", "8"
TRANSPORT, SETUP_TRANSPORT = "129", "131"


class Controller:
    """A paired phone and home hub in one."""

    def __init__(self, identity: ClientIdentity) -> None:
        self.client = HAPClient(identity)
        self._host = ""

    async def connect(self, host: str, port: int) -> None:
        self._host = host
        await self.client.connect(host, port)

    async def close(self) -> None:
        await self.client.close()

    async def accessories(self) -> dict[str, Accessory]:
        """Return the accessories by name."""
        frame = await self.client.get_accessories()
        found = [Accessory(a) for a in json.loads(frame.body)["accessories"]]
        return {a.value(INFORMATION, NAME): a for a in found}

    async def snapshot(self, accessory: Accessory, width: int, height: int) -> tuple[int, bytes]:
        body = {"aid": accessory.aid, "resource-type": "image"}
        body |= {"image-width": width, "image-height": height}
        frame = await self.client._request(b"POST", b"/resource", json.dumps(body).encode())
        return frame.status, bytes(frame.body)

    async def start_live(
        self,
        accessory: Accessory,
        *,
        address: str,
        video_port: int,
        audio_port: int,
        keys: tuple[bytes, bytes] | None = None,
        size: tuple[int, int, int] = (1920, 1080, 30),
        audio_ms: int = 20,
        max_kbps: int = 800,
    ) -> LiveSession:
        """Ask for a live view, sent to these ports."""
        session = uuid4().bytes
        video_key, audio_key = keys or (os.urandom(30), os.urandom(30))
        ports = tlv.encode(
            *(b"\x01", b"\x00", b"\x02", address.encode()),
            *(b"\x03", struct.pack("<H", video_port), b"\x04", struct.pack("<H", audio_port)),
        )

        def srtp(key: bytes) -> bytes:
            data: bytes = tlv.encode(b"\x01", b"\x00", b"\x02", key[:16], b"\x03", key[16:])
            return data

        request = tlv.encode(
            *(b"\x01", session, b"\x03", ports),
            *(b"\x04", srtp(video_key), b"\x05", srtp(audio_key)),
        )
        endpoints = accessory.find(STREAMING, ENDPOINTS)
        await self.client.write_characteristic(accessory.aid, endpoints, _b64(request))
        frame = await self.client.read_characteristic(accessory.aid, endpoints)
        answer = tlv.decode(json.loads(frame.body)["characteristics"][0]["value"], from_base64=True)
        assert answer[b"\x02"] == b"\x00", "The accessory refused the endpoints"
        width, height, fps = size
        video = tlv.encode(
            b"\x01",
            b"\x00",
            b"\x02",
            tlv.encode(b"\x01", b"\x02", b"\x02", b"\x02", b"\x03", b"\x00"),
            b"\x03",
            tlv.encode(
                *(b"\x01", struct.pack("<H", width), b"\x02", struct.pack("<H", height)),
                *(b"\x03", bytes([fps])),
            ),
            b"\x04",
            tlv.encode(
                *(b"\x01", b"\x63", b"\x02", answer[b"\x06"]),
                *(b"\x03", struct.pack("<H", max_kbps), b"\x04", struct.pack("<f", 0.5)),
                *(b"\x05", struct.pack("<H", 1378)),
            ),
        )
        audio = tlv.encode(
            b"\x01",
            b"\x03",
            b"\x02",
            tlv.encode(
                *(b"\x01", b"\x01", b"\x02", b"\x00", b"\x03", b"\x01", b"\x04", bytes([audio_ms]))
            ),
            b"\x03",
            tlv.encode(
                *(b"\x01", b"\x6e", b"\x02", answer[b"\x07"]),
                *(b"\x03", struct.pack("<H", 24), b"\x04", struct.pack("<f", 5.0)),
                *(b"\x06", b"\x0d"),
            ),
            b"\x04",
            b"\x00",
        )
        start = tlv.encode(
            b"\x01", tlv.encode(b"\x01", session, b"\x02", b"\x01"), b"\x02", video, b"\x03", audio
        )
        selected = accessory.find(STREAMING, SELECTED)
        await self.client.write_characteristic(accessory.aid, selected, _b64(start))
        live = LiveSession(self, accessory, session)
        port = tlv.decode(answer[b"\x03"])[b"\x04"]
        live.talk_port, live.talk_key = struct.unpack("<H", port)[0], audio_key
        return live

    async def write(self, accessory: Accessory, service: str, char: str, value: Any) -> None:
        await self.client.write_characteristic(accessory.aid, accessory.find(service, char), value)

    async def enable_recording(
        self, accessory: Accessory, size: tuple[int, int, int], *, audio: bool = True
    ) -> None:
        """Turn on Secure Video with this size, like the hub does."""
        config = hksv_recording.SelectedRecordingConfiguration(
            hksv_recording.SupportedRecordingConfiguration(),
            hksv_recording.VideoCodecConfiguration(
                hksv_recording.VideoCodecType.H264,
                2,
                2,
                2000,
                4000,
                [hksv_recording.VideoAttributes(*size)],
            ),
            hksv_recording.AudioCodecConfiguration(),
        )
        await self.write(accessory, RECORDING, SELECTED_RECORDING, _b64(config.encode()))
        await self.write(accessory, RECORDING, RECORDING_AUDIO, int(audio))
        await self.write(accessory, RECORDING, ACTIVE, 1)

    async def record(
        self, accessory: Accessory, seconds: float, *, fragments: int = 0
    ) -> Recording:
        """Pull a recording for some seconds over a HomeKit data stream.

        A computer that is too busy to convert in time gets up to
        ``BUSY_SECONDS`` for this many fragments.
        """
        salt = os.urandom(32)
        setup = tlv.encode(b"\x01", b"\x00", b"\x02", b"\x00", b"\x03", salt)
        iid = accessory.find(TRANSPORT, SETUP_TRANSPORT)
        frame = await self.client.write_characteristic(accessory.aid, iid, _b64(setup), True)
        value = json.loads(frame.body)["characteristics"][0]["value"]
        answer = tlv.decode(value, from_base64=True)
        port = struct.unpack("<H", tlv.decode(answer[b"\x02"])[b"\x01"])[0]
        crypto = self.client._crypto
        assert crypto is not None
        read_key, write_key = hds.derive_keys(crypto.shared_key, salt, answer[b"\x03"])
        # The accessory's keys, with the directions swapped.
        cipher = hds.HDSCrypto(write_key, read_key)
        reader, writer = await asyncio.open_connection(self._host, port)
        try:
            return await _pull(reader, writer, cipher, seconds, fragments)
        finally:
            writer.close()


class LiveSession:
    def __init__(self, controller: Controller, accessory: Accessory, session: bytes) -> None:
        self._controller = controller
        self._accessory = accessory
        self._session = session
        # Where the accessory takes the voice of the phone, and its key.
        self.talk_port = 0
        self.talk_key = b""

    async def say(self, seconds: float, tone: int = 440) -> None:
        """Talk like a phone. Here the voice is a tone."""
        key = _b64(self.talk_key)
        process = await asyncio.create_subprocess_exec(
            *("ffmpeg", "-hide_banner", "-loglevel", "error", "-re"),
            *("-f", "lavfi", "-i", f"sine=frequency={tone}:sample_rate=24000"),
            *("-t", str(seconds), "-c:a", "libopus", "-b:a", "24k", "-frame_duration", "20"),
            *("-srtp_out_suite", "AES_CM_128_HMAC_SHA1_80", "-srtp_out_params", key),
            *("-f", "rtp", f"srtp://127.0.0.1:{self.talk_port}"),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
        )
        assert await process.wait() == 0

    async def reconfigure(self, size: tuple[int, int, int], max_kbps: int) -> None:
        """Ask for another size and bit rate, with the fields that iOS sends."""
        width, height, fps = size
        video = tlv.encode(
            b"\x03",
            tlv.encode(
                *(b"\x01", struct.pack("<H", width), b"\x02", struct.pack("<H", height)),
                *(b"\x03", bytes([fps])),
            ),
            b"\x04",
            tlv.encode(b"\x03", struct.pack("<H", max_kbps), b"\x04", struct.pack("<f", 0.5)),
        )
        session = tlv.encode(b"\x01", self._session, b"\x02", b"\x04")
        change = tlv.encode(b"\x01", session, b"\x02", video)
        await self._controller.write(self._accessory, STREAMING, SELECTED, _b64(change))

    async def stop(self) -> None:
        stop = tlv.encode(b"\x01", tlv.encode(b"\x01", self._session, b"\x02", b"\x00"))
        await self._controller.write(self._accessory, STREAMING, SELECTED, _b64(stop))


class Recording:
    """The pieces of a recording, and how it ended."""

    def __init__(self) -> None:
        self.parts: list[bytes] = []
        self.kinds: list[str] = []
        self.first_media_after: float | None = None
        self.ended = False
        self.close_reason: int | None = None

    @property
    def data(self) -> bytes:
        return b"".join(self.parts)


async def _pull(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    cipher: hds.HDSCrypto,
    seconds: float,
    fragments: int,
) -> Recording:
    def send(message: hds_protocol.Message) -> None:
        writer.write(cipher.encrypt_frame(message.encode()))

    loop = asyncio.get_running_loop()
    send(hds_protocol.request("control", "hello", {}, 1))
    body = {"streamId": 1, "type": "ipcamera.recording", "target": "controller"}
    send(hds_protocol.request("dataSend", "open", body, 2))
    started = loop.time()
    recording = Recording()
    buffer = bytearray()
    try:
        async with asyncio.timeout(max(seconds, BUSY_SECONDS) if fragments else seconds):
            while data := await reader.read(1 << 16):
                buffer += data
                while (payload := cipher.decrypt_frame(buffer)) is not None:
                    message = hds_protocol.Message.decode(payload)
                    if message.topic == "close":
                        recording.close_reason = message.message["reason"]
                        return recording
                    for packet in message.message.get("packets", []):
                        _add(recording, packet, loop.time() - started)
                    if message.message.get("endOfStream"):
                        recording.ended = True
                        return recording
                enough = 0 < fragments <= recording.kinds.count("mediaFragment")
                if enough and loop.time() - started >= seconds:
                    raise TimeoutError
    except TimeoutError:
        send(hds_protocol.event("dataSend", "close", {"streamId": 1, "reason": 0}))
        await writer.drain()
    return recording


def _add(recording: Recording, packet: dict[str, Any], after: float) -> None:
    about = packet["metadata"]
    if about["dataChunkSequenceNumber"] == 1:
        recording.parts.append(b"")
        recording.kinds.append(about["dataType"])
        if about["dataType"] == "mediaFragment" and recording.first_media_after is None:
            recording.first_media_after = after
    recording.parts[-1] += packet["data"]
