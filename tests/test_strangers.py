"""What a device on the network gets that is not paired, or no longer is."""

from __future__ import annotations

# isort: off
from controller import Controller, PairingRefused, pair

# isort: on

import asyncio
import base64
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

import pylibsrtp
import pytest
from conftest import free_port, make_config, running, until
from fake_protect import FakeProtect
from pyhap import tlv
from test_end_to_end import pair_and_connect, streams_known

from homekit_cameras import homekit, status
from homekit_cameras.ffmpeg import SrtpTarget

APP = "127.0.0.1"


def test_a_wrong_code_ends_the_pairing(tmp_path: Path, media_folder: Path) -> None:
    """Otherwise the last step tells whether a guess is right, and no limit counts it."""

    async def main() -> None:
        fake = FakeProtect(media_folder)
        await fake.start()
        async with running(fake, make_config(fake, tmp_path)) as app:
            await until(lambda: app.app._healthy())
            bridge, port = app.app._homekit, app.config.homekit_port
            # HAP-python answers an error 500 without any TLV.
            with pytest.raises((PairingRefused, ValueError)):
                await pair(APP, port, bridge.pin, spoil_proof=True)
            assert not bridge.paired
            await pair(APP, port, bridge.pin)
            assert bridge.paired
        await fake.stop()

    asyncio.run(asyncio.wait_for(main(), 120))


def test_a_removed_phone_is_cut_off(tmp_path: Path, media_folder: Path) -> None:
    async def main() -> None:
        fake = FakeProtect(media_folder)
        await fake.start()
        async with running(fake, make_config(fake, tmp_path, recording=True)) as app:
            await until(lambda: app.app._healthy())
            owner = await pair_and_connect(app)
            bridge = app.app._homekit
            driver: Any = bridge._driver
            data = type(owner.client.identity).generate().to_dict()
            data["uuid"] = str(uuid4())
            data["accessory_ltpk"] = owner.client.identity.to_dict()["accessory_ltpk"]
            guest_identity = type(owner.client.identity).from_dict(data)
            await _pairings(
                owner,
                *(b"\x06", b"\x01", b"\x00", b"\x03", b"\x01", guest_identity.uuid_bytes),
                *(b"\x03", guest_identity.public_key_bytes, b"\x0b", b"\x00"),
            )
            guest = Controller(guest_identity)
            await guest.connect(APP, app.config.homekit_port)
            yard = (await guest.accessories())["Test Yard"]
            await until(lambda: streams_known(app), 60)
            await guest.enable_recording(yard, (1280, 720, 30))
            recording = asyncio.create_task(guest.record(yard, 40))
            camera: Any = next(a for a in bridge.accessories.values() if a.aid == yard.aid)
            await until(lambda: camera._hds_connections)
            await guest.start_live(
                yard, address=APP, video_port=free_port(), audio_port=free_port()
            )
            await until(lambda: camera.video.live_views == 1)

            await _pairings(
                owner,
                *(b"\x06", b"\x01", b"\x00", b"\x04", b"\x01", guest_identity.uuid_bytes),
            )
            await until(lambda: len(driver.http_server.connections) == 1, 5)
            # Its view would run on for as long as it sends reports.
            await until(lambda: camera.video.live_views == 0, 5)
            await until(lambda: not camera._hds_connections, 5)
            await asyncio.gather(recording, return_exceptions=True)
            assert await owner.accessories(), "the other phone stays"
            await owner.close()
        await fake.stop()

    asyncio.run(asyncio.wait_for(main(), 120))


async def _pairings(phone: Controller, *items: bytes) -> None:
    frame = await phone.client._request(
        b"POST", b"/pairings", tlv.encode(*items), b"application/pairing+tlv8"
    )
    assert b"\x07" not in tlv.decode(frame.body)


def test_only_the_viewer_keeps_a_live_view() -> None:
    async def main() -> None:
        key = os.urandom(30)
        target = SrtpTarget("192.0.2.7", 5000, base64.b64encode(key).decode(), 7, 99)
        watch = homekit.ViewerWatch(target, lambda loss: None)
        phone = pylibsrtp.Session(
            pylibsrtp.Policy(
                key=key,
                ssrc_type=pylibsrtp.Policy.SSRC_ANY_OUTBOUND,
                srtp_profile=pylibsrtp.Policy.SRTP_PROFILE_AES128_CM_SHA1_80,
            )
        )
        report = b"\x80\xc9\x00\x01\x00\x00\x00\x01"

        def heard(data: bytes, host: str) -> bool:
            watch.last_heard = 0.0
            watch.datagram_received(data, (host, 4000))
            return watch.last_heard > 0

        assert not heard(b"junk", "192.0.2.66")
        assert not heard(report, "192.0.2.66")
        # A phone whose reports cannot be read is still there.
        assert heard(report, "192.0.2.7")
        # One that reports from another address has the key.
        assert heard(phone.protect_rtcp(report), "192.0.2.8")

    asyncio.run(main())


def test_one_device_cannot_block_the_status_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(status, "MAX_CONNECTIONS", 5)

    async def main() -> None:
        server = status.StatusServer(lambda: pytest.fail("not asked for"), lambda: True)
        port = await server.start("127.0.0.1", 0)
        greedy = [
            await asyncio.open_connection(APP, port, local_addr=("127.0.0.66", 0))
            for _ in range(10)
        ]
        reader, writer = await asyncio.open_connection(APP, port)
        writer.write(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n")
        answer = await asyncio.wait_for(reader.read(), 5)
        assert answer.endswith(b"ok\n")
        for _, other in [*greedy, (reader, writer)]:
            other.close()
        await server.close()

    asyncio.run(main())
