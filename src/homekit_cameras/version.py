"""Which version of the app this is, to compare a running one with the repository."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from importlib import metadata
from pathlib import Path

_COMMIT = re.compile(r"[0-9a-f]{7,40}")
SHORT = 10
# The license wants everyone who uses the app over a network to get at its source code. If you run
# a changed version for others, put the address of your own source here.
SOURCE_URL = "https://github.com/breadly-studios/homekit-cameras"


def describe(env: Mapping[str, str], folder: Path = Path(__file__).parent) -> str:
    """Return the version number with the git commit, or with what the code hashes to.

    The commit comes from ``APP_COMMIT``, which the image gets when it is built.
    Portainer builds without git data. The hash of the code then tells the same,
    as git has it too: ``git rev-parse <commit>:src/homekit_cameras``.
    """
    try:
        number = metadata.version("homekit-cameras")
    except metadata.PackageNotFoundError:
        number = "unknown"
    commit = env.get("APP_COMMIT", "").strip().lower()
    if _COMMIT.fullmatch(commit):
        return f"{number} (commit {commit[:SHORT]})"
    return f"{number} (code {code_hash(folder)[:SHORT]})"


def code_hash(folder: Path) -> str:
    """Return git's name for this folder of plain files."""
    entries = b""
    for path in sorted(folder.iterdir()):
        if path.is_file():
            entries += b"100644 " + path.name.encode() + b"\0" + _git(b"blob", path.read_bytes())
    return _git(b"tree", entries).hex()


def _git(kind: bytes, data: bytes) -> bytes:
    # Not for security: git names things by their SHA-1.
    head = kind + b" " + str(len(data)).encode() + b"\0"
    return hashlib.sha1(head + data, usedforsecurity=False).digest()
