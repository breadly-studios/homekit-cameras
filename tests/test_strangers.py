"""What a device on the network gets that is not paired, or no longer is."""

from __future__ import annotations

# isort: off
from controller import Controller, PairingRefused, pair

# isort: on

import asyncio
import base64
import contextlib
import os
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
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
            with pytest.raises(PairingRefused):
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
            await until(lambda: streams_known(app), 60)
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


def test_what_a_stranger_may_send(tmp_path: Path) -> None:
    async def main() -> None:
        fake = FakeProtect(tmp_path)
        config = make_config(fake, tmp_path)
        bridge = homekit.HomeKit(config, tmp_path / "homekit.state")
        await bridge.start()
        connections = bridge._driver.http_server.connections

        async def answers(data: bytes) -> int:
            """Send it at once and return how many answers come before the end."""
            reader, writer = await asyncio.open_connection(APP, config.homekit_port)
            writer.write(data)
            received = b""
            with contextlib.suppress(ConnectionError):
                while part := await asyncio.wait_for(reader.read(65536), 5):
                    received += part
            writer.close()
            return received.count(b"HTTP/1.1 ")

        ask = b"GET /accessories HTTP/1.1\r\nHost: x\r\n\r\n"
        assert await answers(ask * 100) <= homekit.STRANGER_REQUESTS
        head = b"POST /pair-setup HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
        assert await answers(head + b"1\r\nx\r\n" * homekit.STRANGER_STEPS) == 0
        head = b"POST /pair-setup HTTP/1.1\r\nHost: x\r\nContent-Length: 90000\r\n\r\n"
        assert await answers(head + bytes(homekit.STRANGER_BYTES)) == 0
        await until(lambda: not connections, 5)

        # As many as fit are answered, and the connection stays.
        reader, writer = await asyncio.open_connection(APP, config.homekit_port)
        for _ in range(homekit.STRANGER_REQUESTS):
            writer.write(ask)
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            assert b" 401 " in head
            size = next(x for x in head.lower().split(b"\r\n") if x.startswith(b"content-length:"))
            await reader.readexactly(int(size.split(b":")[1]))
        assert len(connections) == 1
        writer.close()
        await until(lambda: not connections, 5)

        opened = [await asyncio.open_connection(APP, config.homekit_port) for _ in range(20)]
        await until(lambda: len(connections) == homekit.STRANGERS_PER_ADDRESS, 5)
        for _, writer in opened:
            writer.close()
        # A phone that types a wrong code a few times still gets in.
        for _ in range(3):
            with pytest.raises(PairingRefused):
                await pair(APP, config.homekit_port, bridge.pin, spoil_proof=True)
        await pair(APP, config.homekit_port, bridge.pin)
        assert bridge.paired
        await bridge.stop()

    asyncio.run(asyncio.wait_for(main(), 60))


def test_the_end_of_a_connection_leaves_no_timer() -> None:
    async def main() -> None:
        loop = asyncio.get_running_loop()
        problems: list[Any] = []
        loop.set_exception_handler(lambda _, context: problems.append(context))
        made: list[homekit.Connection] = []

        def connection() -> homekit.Connection:
            made.append(homekit.Connection(loop, homekit.Connections(), MagicMock()))
            return made[-1]

        server = await loop.create_server(connection, APP, 0)
        reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
        await until(lambda: made and made[0].transport is not None)
        transport: Any = made[0].transport
        data = bytes(20_000_000)
        transport.write(data)
        assert transport.get_write_buffer_size()
        made[0].close()
        assert await reader.read(-1) == data, "what was waiting still arrives"
        await asyncio.sleep(1.2)
        assert not problems
        writer.close()
        server.close()

    asyncio.run(main())


def test_a_paired_phone_has_no_such_limits(tmp_path: Path, media_folder: Path) -> None:
    async def main() -> None:
        fake = FakeProtect(media_folder)
        await fake.start()
        async with running(fake, make_config(fake, tmp_path)) as app:
            await until(lambda: app.app._healthy())
            phone = await pair_and_connect(app)
            for _ in range(homekit.STRANGER_STEPS):
                assert await phone.accessories()
            connection = next(iter(app.app._homekit._driver.http_server.connections.values()))
            assert connection._requests > homekit.STRANGER_REQUESTS
            await phone.close()
        await fake.stop()

    asyncio.run(asyncio.wait_for(main(), 60))
