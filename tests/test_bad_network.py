"""Live views away from home, over connections that are not good."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from itertools import pairwise
from pathlib import Path

import pytest
from bad_link import PHONE, BadLink, Link
from conftest import Running, free_port, make_config, run, running, until
from controller import Controller, LiveSession
from fake_protect import FakeProtect
from test_end_to_end import idle, pair_and_connect, streams_known

from homekit_cameras import homekit

pytestmark = pytest.mark.integration

HD = (1280, 720, 30)


@asynccontextmanager
async def viewing(
    folder: Path, data: Path, link: Link, *, audio_ms: int, max_kbps: int = 299
) -> AsyncIterator[tuple[Running, BadLink, LiveSession, Controller]]:
    fake = FakeProtect(folder)
    await fake.start()
    async with running(fake, make_config(fake, data)) as app:
        await until(lambda: streams_known(app), 40)
        phone = await pair_and_connect(app)
        bad = BadLink(link)
        await bad.open()
        yard = (await phone.accessories())["Test Yard"]
        live = await phone.start_live(
            yard,
            address=PHONE,
            video_port=bad.port,
            audio_port=free_port(),
            keys=(bad.key, bytes(30)),
            size=HD,
            audio_ms=audio_ms,
            max_kbps=max_kbps,
        )
        await until(lambda: any(p.complete for p in bad.pictures()))
        yield app, bad, live, phone
        bad.close()
        await phone.close()
    await fake.stop()


@pytest.mark.parametrize(
    ("link", "good"),
    [
        (Link(), 0.97),
        (Link(jitter=0.02), 0.9),
        (Link(kbps=450), 0.95),
        # Without repeated packets each loss damages the picture until the next
        # keyframe, at most two seconds later.
        (Link(loss=0.01), 0.4),
    ],
    ids=["clean", "jitter", "narrow", "lossy"],
)
def test_a_view_from_away_keeps_to_what_was_asked(
    media_folder: Path, tmp_path: Path, link: Link, good: float
) -> None:
    async def main() -> None:
        async with viewing(media_folder, tmp_path, link, audio_ms=60) as (_, bad, live, _):
            start = asyncio.get_running_loop().time()
            await asyncio.sleep(12)
            end = asyncio.get_running_loop().time()
            seconds = [bad.kbps(start + s, start + s + 1) for s in range(12)]
            share = bad.good_share(start, end)
            print(f"{link}: good {share:.0%}, kbit/s {[round(s) for s in seconds]}")
            await live.stop()
            assert share >= good
            assert sum(seconds) / len(seconds) <= 299 * 1.15
            assert max(seconds) <= 299 * 1.6

    run(main, 60)


def test_a_wrong_guess_is_corrected(media_folder: Path, tmp_path: Path) -> None:
    """The app takes the view for one at home, but the connection is narrow."""

    async def main() -> None:
        link = Link(kbps=1000)
        async with viewing(media_folder, tmp_path, link, audio_ms=20) as (app, bad, live, _):
            video = next(iter(app.app._videos.values()))
            start = bad.packets[0][5]
            await until(lambda: "packets were lost" in (video.last_view or ""), 15)
            noticed = asyncio.get_running_loop().time() - start
            await until(lambda: len(ffmpegs(app)) == 1, 15)
            switched = asyncio.get_running_loop().time()
            await asyncio.sleep(8)
            share = bad.good_share(switched + 1, switched + 8)
            print(
                f"noticed after {noticed:.1f} s, switched after {switched - start:.1f} s, "
                f"then good {share:.0%} at {bad.kbps(switched + 1, switched + 8):.0f} kbit/s"
            )
            await live.stop()
            assert switched - start < 10
            assert share >= 0.95

    run(main, 60)


def ffmpegs(app: Running) -> set[object]:
    return {s for s in app.fake.rtsp.sessions if s.playing}


def test_the_phone_asks_for_less(media_folder: Path, tmp_path: Path) -> None:
    async def main() -> None:
        async with viewing(media_folder, tmp_path, Link(), audio_ms=60) as (app, bad, live, _):
            await asyncio.sleep(3)
            await live.reconfigure((640, 360, 30), 132)
            await until(lambda: len(ffmpegs(app)) == 2)
            await until(lambda: len(ffmpegs(app)) == 1)
            switched = asyncio.get_running_loop().time()
            await asyncio.sleep(6)
            assert next(iter(app.app._videos.values())).live_views == 1
            await live.stop()
            numbers = [p[0] for p in bad.packets]
            assert numbers == list(range(numbers[0], numbers[0] + len(numbers)))
            pictures = bad.pictures()
            assert all(p.complete for p in pictures[:-1])
            longest = max(b.when - a.when for a, b in pairwise(pictures))
            clock = [(b.time - a.time) % (1 << 32) for a, b in pairwise(pictures)]
            after = bad.kbps(switched + 1, switched + 6)
            print(f"longest gap {longest * 1000:.0f} ms, then {after:.0f} kbit/s")
            assert longest < 0.4
            assert all(0 < step < 90000 for step in clock)
            assert after <= 132 * 1.2

    run(main, 60)


def test_a_phone_that_vanishes(
    media_folder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(homekit, "VIEWER_TIMEOUT", 4.0)

    async def main() -> None:
        async with viewing(media_folder, tmp_path, Link(), audio_ms=60) as (app, bad, _, _):
            video = next(iter(app.app._videos.values()))
            await asyncio.sleep(5)
            assert video.live_views == 1, "its reports keep the view alive"
            bad.close()
            await until(lambda: video.live_views == 0, 8)
            await until(lambda: idle(app.fake), 5)

    run(main, 60)
