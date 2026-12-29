"""Which Protect stream to use for a request, and whether it must be converted."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

H264 = "h264"
# HomeKit goes up to H.264 level 4.0, which is 1080p at 30 frames per second.
MAX_FPS = 30
# H.264 profile numbers as ffprobe names them; HomeKit knows these three.
_PROFILES = frozenset({"Constrained Baseline", "Baseline", "Main", "High"})


@dataclass(frozen=True)
class StreamInfo:
    """What ffprobe found in a stream."""

    codec: str
    width: int
    height: int
    fps: float
    profile: str
    has_audio: bool
    # Longest time between two keyframes; infinite if they are too rare to measure.
    keyframe_interval: float | None = None

    @classmethod
    def from_ffprobe(cls, data: Mapping[str, Any]) -> StreamInfo:
        """Read the output of ``ffprobe -show_streams``."""
        streams = data.get("streams") or []
        video = next((s for s in streams if s.get("codec_type") == "video"), None)
        if video is None or not video.get("width") or not video.get("height"):
            raise ValueError("The stream has no video")
        return cls(
            codec=str(video.get("codec_name")),
            width=int(video["width"]),
            height=int(video["height"]),
            fps=_rate(video.get("avg_frame_rate")) or _rate(video.get("r_frame_rate")),
            profile=str(video.get("profile", "")),
            has_audio=any(s.get("codec_type") == "audio" for s in streams),
        )

    @property
    def passes_as_h264(self) -> bool:
        return self.codec == H264 and self.profile in _PROFILES


@dataclass(frozen=True)
class Choice:
    """The stream to read, and whether its video can be copied."""

    quality: str
    info: StreamInfo
    copy: bool


def _rate(text: object) -> float:
    try:
        return float(Fraction(str(text)))
    except (ValueError, ZeroDivisionError):
        return 0.0


def _often_enough(info: StreamInfo, limit: float) -> bool:
    # Measured times are never exact.
    return info.keyframe_interval is None or info.keyframe_interval <= limit * 1.05


def _pixels(item: tuple[str, StreamInfo]) -> int:
    return item[1].width * item[1].height


def _fits(info: StreamInfo, width: int, height: int, keyframe_limit: float | None) -> bool:
    return (
        info.passes_as_h264
        and info.width <= width
        and info.height <= height
        and info.fps <= MAX_FPS * 1.05
        and (keyframe_limit is None or _often_enough(info, keyframe_limit))
    )


def choose(
    streams: Mapping[str, StreamInfo],
    width: int,
    height: int,
    *,
    keyframe_limit: float | None = None,
    low_cpu: bool = False,
    may_copy: bool = True,
) -> Choice | None:
    """Pick the stream for a request of ``width`` x ``height``.

    This is the sharpest stream. It is copied if Apple Home can use it as it
    is, and converted otherwise.

    With ``low_cpu`` an H.264 stream that fits is preferred, unless it has less
    than half the requested height while a sharper one exists. Otherwise the
    smallest stream that covers the request is converted, or else the largest.

    ``keyframe_limit`` is the longest time between keyframes for a copy. A
    stream that was not measured yet counts as good.
    """
    if not streams:
        return None
    by_size = sorted(streams.items(), key=_pixels)
    if not low_cpu:
        quality, info = by_size[-1]
        copy = may_copy and _fits(info, width, height, keyframe_limit)
        return Choice(quality, info, copy)
    fitting = [(q, i) for q, i in by_size if _fits(i, width, height, keyframe_limit)]
    if fitting and may_copy:
        quality, info = fitting[-1]
        if info.height * 2 >= height or by_size[-1][0] == quality:
            return Choice(quality, info, copy=True)
    covering = [(q, i) for q, i in by_size if i.width >= width or i.height >= height]
    quality, info = covering[0] if covering else by_size[-1]
    return Choice(quality, info, copy=False)
