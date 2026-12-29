"""Where a view goes, and how it changes while it runs."""

from __future__ import annotations

import asyncio
import base64
import socket
import struct
from collections.abc import Callable
from typing import cast

import pytest
from conftest import run, until
from zeroconf import ServiceStateChange
from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf

from homekit_cameras import live as live_module
from homekit_cameras.ffmpeg import FfmpegError, LiveRequest, Process, SrtpTarget
from homekit_cameras.live import LiveView, Wish
from homekit_cameras.pacer import Feed
from homekit_cameras.whereabouts import AIRPLAY, Whereabouts, network_of


def test_only_a_phone_on_the_home_network_is_at_home() -> None:
    home = Whereabouts(["192.0.2.9"], [network_of("192.0.2.5")])
    assert home.not_at_home("192.0.2.30") == ""
    assert "hub" in home.not_at_home("192.0.2.9")
    assert "network" in home.not_at_home("198.51.100.7")
    assert "network" in home.not_at_home("2001:db8::7")
    assert "unsure" in Whereabouts([], [network_of("192.0.2.5")]).not_at_home("192.0.2.30")
    six = Whereabouts(["192.0.2.9"], [network_of("2001:db8::1")])
    assert "unsure" in six.not_at_home("2001:db8::7")


def test_a_device_that_does_not_answer_may_be_a_home_hub() -> None:
    async def main() -> None:
        async with AsyncZeroconf(interfaces=["127.0.0.1"]) as ours:
            home = Whereabouts(["192.0.2.9"], [network_of("192.0.2.5")])
            change = ServiceStateChange
            home._service_changed(ours.zeroconf, AIRPLAY, f"Tv.{AIRPLAY}", change.Added)
            assert "may be" in home.not_at_home("192.0.2.30")
            home._service_changed(ours.zeroconf, AIRPLAY, f"Tv.{AIRPLAY}", change.Removed)
            assert home.not_at_home("192.0.2.30") == ""
            await home.close()

    run(main, 10)


def test_home_hubs_are_found_on_the_network() -> None:
    async def main() -> None:
        def device(name: str, model: str, address: str) -> AsyncServiceInfo:
            return AsyncServiceInfo(
                *(AIRPLAY, f"{name}.{AIRPLAY}"),
                addresses=[socket.inet_aton(address)],
                port=7000,
                properties={"model": model},
                server=f"{name.lower()}.local.",
            )

        async with (
            AsyncZeroconf(interfaces=["127.0.0.1"]) as network,
            AsyncZeroconf(interfaces=["127.0.0.1"]) as ours,
        ):
            await network.async_register_service(device("Tv", "AppleTV14,1", "192.0.2.9"))
            await network.async_register_service(device("Pod", "AudioAccessory5,1", "192.0.2.10"))
            await network.async_register_service(device("Other", "Television1", "192.0.2.11"))
            home = Whereabouts([], [network_of("192.0.2.5")])
            home.watch(ours)
            await until(lambda: len(home.hubs) == 2, 10)
            await asyncio.sleep(0.5)
            assert home.hubs == {"192.0.2.9", "192.0.2.10"}
            assert home.not_at_home("192.0.2.11") == ""
            await home.close()

    run(main, 30)


class FakeFfmpeg:
    def __init__(self, wish: Wish, feed: Feed) -> None:
        self.wish, self.feed = wish, feed
        self.gone = asyncio.Event()
        self.last_words = "gone"

    def show(self) -> None:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            packet = struct.pack("!BBHII", 0x80, 99, 1, 1, 1)
            sock.sendto(packet, self.feed.video_url.removeprefix("unix:"))

    @property
    def ended(self) -> bool:
        return self.gone.is_set()

    async def wait(self) -> int:
        await self.gone.wait()
        return 1

    async def stop(self) -> None:
        self.gone.set()


def request(max_kbps: int = 800) -> LiveRequest:
    target = SrtpTarget("127.0.0.1", 9, base64.b64encode(bytes(30)).decode(), 1, 99)
    return LiveRequest(1280, 720, 30, max_kbps, "high", "3.1", 1378, target, target)


def view_test(
    test: Callable[[LiveView, list[FakeFfmpeg], list[str]], object], generous: bool = True
) -> None:
    async def main() -> None:
        started: list[FakeFfmpeg] = []
        ends: list[str] = []

        async def convert(wish: Wish, feed: Feed) -> tuple[Process, bool]:
            if wish.request.width == 1:
                raise FfmpegError("no")
            started.append(FakeFfmpeg(wish, feed))
            return cast(Process, started[-1]), generous

        view = LiveView("Yard", Wish(request()), convert, ends.append)
        await view.open()
        try:
            await cast("asyncio.Future[None]", test(view, started, ends))
        finally:
            await view.stop()
        assert all(ffmpeg.gone.is_set() for ffmpeg in started)

    run(main, 10)


def test_a_smaller_wish_is_followed_without_a_gap() -> None:
    async def test(view: LiveView, started: list[FakeFfmpeg], ends: list[str]) -> None:
        view.ask(640, 360, 30, 132)
        await until(lambda: len(started) == 2)
        assert not started[0].gone.is_set(), "the old picture goes on"
        assert started[1].wish.struggling
        assert started[1].wish.request.max_kbps == 132
        started[1].show()
        await until(started[0].gone.is_set)
        await asyncio.sleep(0.05)
        assert not ends
        # Asking for the same again changes nothing.
        view.ask(640, 360, 30, 132)
        await asyncio.sleep(0.05)
        assert len(started) == 2
        # More is allowed again, but the app stays careful.
        view.ask(1280, 720, 30, 299)
        await until(lambda: len(started) == 3)
        assert started[2].wish.careful
        started[2].gone.set()
        await asyncio.sleep(0.05)
        assert not started[1].gone.is_set(), "a failed change keeps the picture"
        with pytest.raises(OSError):
            started[2].show()
        view.ask(1, 1, 30, 100)
        await asyncio.sleep(0.05)
        assert not ends

    view_test(test)


def test_a_picture_that_stops_is_started_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_module, "STALL", 0.2)
    monkeypatch.setattr(live_module, "WATCH_EVERY", 0.02)
    monkeypatch.setattr(live_module, "RETRY", 0.05)
    monkeypatch.setattr(live_module, "GIVE_UP", 0.8)

    async def test(view: LiveView, started: list[FakeFfmpeg], ends: list[str]) -> None:
        started[0].show()
        # ffmpeg runs on but the camera sends nothing.
        await until(lambda: len(started) == 2)
        # The next one breaks off at once, and another one follows.
        started[1].gone.set()
        await until(lambda: len(started) == 3)
        started[2].show()
        await until(started[0].gone.is_set)
        # This one ends after it showed something.
        started[2].gone.set()
        await until(lambda: len(started) == 4)
        started[3].show()
        await asyncio.sleep(0.05)
        assert not ends
        # Now nothing comes back.
        started[3].gone.set()
        await until(lambda: ends)
        assert "no picture" in ends[0]
        await asyncio.sleep(0.3)
        assert len(ends) == 1

    view_test(test)


def test_a_picture_that_keeps_stopping_is_given_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_module, "WATCH_EVERY", 0.01)
    monkeypatch.setattr(live_module, "RETRY", 0.05)

    async def test(view: LiveView, started: list[FakeFfmpeg], ends: list[str]) -> None:
        loop = asyncio.get_running_loop()
        times = []
        while not ends:
            count = len(started)
            started[-1].show()
            await asyncio.sleep(0.05)
            started[-1].gone.set()
            times.append(loop.time())
            await until(lambda count=count: len(started) > count or ends)  # type: ignore[misc]
        assert len(started) == 1 + live_module.MAX_BRIEF
        assert "keeps stopping" in ends[0]
        # The waits get longer: 0, 0.05, 0.1, 0.2 and 0.4 seconds.
        assert times[-1] - times[0] > 0.75

    view_test(test)


def test_a_view_without_any_picture_ends_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_module, "WATCH_EVERY", 0.02)

    async def test(view: LiveView, started: list[FakeFfmpeg], ends: list[str]) -> None:
        started[0].gone.set()
        await until(lambda: ends)
        assert len(started) == 1

    view_test(test)


def test_lost_packets_lower_the_bit_rate_once() -> None:
    async def test(view: LiveView, started: list[FakeFfmpeg], ends: list[str]) -> None:
        for loss in (0.2, 0.0, 0.2, 0.01):
            view.report(loss)
        await asyncio.sleep(0.05)
        assert len(started) == 1, "single losses are normal"
        for loss in (0.2, 0.2, 0.2, 0.2):
            view.report(loss)
        await until(lambda: len(started) == 2)
        assert started[1].wish.careful == "packets were lost"
        started[1].show()
        await until(started[0].gone.is_set)
        view.report(0.5)
        view.report(0.5)
        await asyncio.sleep(0.05)
        assert len(started) == 2

    view_test(test)


def test_lost_packets_do_not_disturb_a_view_that_is_modest_already() -> None:
    async def test(view: LiveView, started: list[FakeFfmpeg], ends: list[str]) -> None:
        for _ in range(5):
            view.report(0.3)
        await asyncio.sleep(0.05)
        assert len(started) == 1

    view_test(test, generous=False)


def test_a_failed_change_can_be_tried_again() -> None:
    async def test(view: LiveView, started: list[FakeFfmpeg], ends: list[str]) -> None:
        for number in (2, 3):
            view.report(0.2)
            view.report(0.2)
            await until(lambda number=number: len(started) == number)  # type: ignore[misc]
            started[-1].gone.set()
            await asyncio.sleep(0.05)
        assert not ends

    view_test(test)


@pytest.mark.parametrize("turns", range(15))
def test_stopping_right_after_a_change_leaves_nothing(turns: int) -> None:
    async def test(view: LiveView, started: list[FakeFfmpeg], ends: list[str]) -> None:
        view.ask(640, 360, 30, 132)
        await until(lambda: len(started) == 2)
        started[1].show()
        for _ in range(turns):
            await asyncio.sleep(0)

    view_test(test)


@pytest.mark.parametrize("while_changing", [False, True])
def test_stopping_leaves_nothing(while_changing: bool) -> None:
    async def test(view: LiveView, started: list[FakeFfmpeg], ends: list[str]) -> None:
        if while_changing:
            view.ask(640, 360, 30, 132)
            await until(lambda: len(started) == 2)

    view_test(test)
