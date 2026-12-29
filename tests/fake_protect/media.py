"""Test videos, made once and then sent like a camera would send them."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Clip:
    """A test video that is played in a loop."""

    codec: str
    width: int
    height: int
    fps: int = 15
    keyframe_s: int = 2
    seconds: int = 12
    audio: bool = True
    # Zero for a small file. Otherwise noise fills this bit rate, like a real camera.
    kbps: int = 0

    @property
    def filename(self) -> str:
        sound = "a" if self.audio else "n"
        if self.kbps:
            sound = f"-{self.kbps}k{sound}"
        return f"{self.codec}-{self.width}x{self.height}-{self.fps}-{self.keyframe_s}{sound}.mkv"


def make(clip: Clip, folder: Path) -> Path:
    """Encode a clip unless it exists."""
    path = folder / clip.filename
    if path.exists():
        return path
    size = f"{clip.width}x{clip.height}"
    gop = str(clip.fps * clip.keyframe_s)
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    noise = ",noise=alls=12:allf=t" if clip.kbps else ""
    command += ["-f", "lavfi", "-i", f"testsrc2=size={size}:rate={clip.fps}{noise}"]
    if clip.audio:
        command += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000"]
    if clip.codec == "h264":
        command += ["-c:v", "libx264", "-preset", "ultrafast", "-profile:v", "high", "-bf", "0"]
        command += ["-g", gop, "-keyint_min", gop, "-sc_threshold", "0"]
    else:
        options = f"pools=none:keyint={gop}:min-keyint={gop}:scenecut=0:bframes=0:log-level=error"
        command += ["-c:v", "libx265", "-preset", "ultrafast", "-x265-params", options]
    command += [
        "-pix_fmt",
        "yuv420p",
        "-b:v",
        f"{clip.kbps or 1500}k",
        "-c:a",
        "aac",
        "-b:a",
        "32k",
    ]
    # Test runs side by side may share the folder.
    temporary = path.with_suffix(f".{os.getpid()}.mkv")
    subprocess.run(
        [*command, "-t", str(clip.seconds), str(temporary)], check=True, capture_output=True
    )
    temporary.replace(path)
    return path


def still(folder: Path, width: int, height: int) -> bytes:
    """Return a JPEG picture."""
    path = folder / f"still-{width}x{height}.jpg"
    if not path.exists():
        command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi"]
        command += ["-i", f"testsrc2=size={width}x{height}", "-frames:v", "1", str(path)]
        subprocess.run(command, check=True)
    return path.read_bytes()


def certificate(folder: Path, name: str = "fake-unvr") -> tuple[Path, Path]:
    """Return a self-signed certificate and its key."""
    cert, key = folder / f"{name}.crt", folder / f"{name}.key"
    if not cert.exists():
        command = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30"]
        command += ["-subj", f"/CN={name}", "-keyout", str(key), "-out", str(cert)]
        subprocess.run(command, check=True, capture_output=True)
    return cert, key
