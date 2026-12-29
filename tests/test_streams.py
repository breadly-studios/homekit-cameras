from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from homekit_cameras.streams import StreamInfo, choose

HIGH = StreamInfo("h264", 2688, 1512, 24, "High", True)
MEDIUM = StreamInfo("h264", 1280, 720, 24, "Main", True)
LOW = StreamInfo("h264", 640, 360, 24, "Main", True)
ALL = {"high": HIGH, "medium": MEDIUM, "low": LOW}


def pick(streams: dict[str, StreamInfo], *size: int, **options: Any) -> tuple[str, bool]:
    choice = choose(streams, *size, **options)
    assert choice is not None
    return choice.quality, choice.copy


def test_the_sharpest_stream_is_used() -> None:
    assert pick(ALL, 1920, 1080) == ("high", False)
    assert pick(ALL, 1280, 720) == ("high", False)
    # Only without the sharpest one is another good enough.
    assert pick({"medium": MEDIUM, "low": LOW}, 1920, 1080) == ("medium", True)


def test_a_sharpest_stream_that_fits_is_left_alone() -> None:
    full_hd = {**ALL, "high": replace(HIGH, width=1920, height=1080)}
    assert pick(full_hd, 1920, 1080) == ("high", True)
    assert pick(full_hd, 1920, 1080, may_copy=False) == ("high", False)
    assert pick(full_hd, 1280, 720) == ("high", False)
    fast = {"high": replace(full_hd["high"], fps=60)}
    assert pick(fast, 1920, 1080) == ("high", False)


@pytest.mark.parametrize(
    ("size", "quality"), [((1920, 1080), "medium"), ((1280, 720), "medium"), ((640, 360), "low")]
)
def test_low_cpu_copies_what_fits(size: tuple[int, int], quality: str) -> None:
    assert pick(ALL, *size, low_cpu=True) == (quality, True)


def test_low_cpu_converts_the_smallest_sufficient_stream() -> None:
    streams = {q: replace(i, codec="hevc") for q, i in ALL.items()}
    assert pick(streams, 1280, 720, low_cpu=True) == ("medium", False)
    assert pick(streams, 1920, 1080, low_cpu=True) == ("high", False)


def test_low_cpu_does_not_use_a_tiny_stream_for_a_large_view() -> None:
    assert pick({"high": HIGH, "low": LOW}, 1920, 1080, low_cpu=True) == ("high", False)
    assert pick({"low": LOW}, 1920, 1080, low_cpu=True) == ("low", True)


def test_rare_keyframes_prevent_a_copy() -> None:
    streams = {"medium": replace(MEDIUM, keyframe_interval=5.0)}
    choice = choose(streams, 1920, 1080, keyframe_limit=4)
    assert choice is not None
    assert not choice.copy
    streams = {"medium": replace(MEDIUM, keyframe_interval=4.02)}
    choice = choose(streams, 1920, 1080, keyframe_limit=4)
    assert choice is not None
    assert choice.copy


def test_unusual_profile_is_converted() -> None:
    choice = choose({"medium": replace(MEDIUM, profile="High 10")}, 1280, 720)
    assert choice is not None
    assert not choice.copy


def test_no_streams() -> None:
    assert choose({}, 1280, 720) is None


def test_reading_ffprobe() -> None:
    info = StreamInfo.from_ffprobe(
        {
            "streams": [
                {"codec_type": "audio", "codec_name": "aac"},
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "profile": "High",
                    "width": 1280,
                    "height": 720,
                    "avg_frame_rate": "0/0",
                    "r_frame_rate": "24/1",
                },
            ]
        }
    )
    assert info == StreamInfo("h264", 1280, 720, 24, "High", True)
    with pytest.raises(ValueError, match="no video"):
        StreamInfo.from_ffprobe({"streams": []})
