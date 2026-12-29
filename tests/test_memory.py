from pathlib import Path

import pytest

from homekit_cameras.memory import give_back


def used_mb() -> float:
    pages = int(Path("/proc/self/statm").read_text().split()[1])
    return pages * 4096 / 1e6


def test_gives_unused_space_back() -> None:
    blocks = [b"x" * 50_000 for _ in range(2000)]
    # What is left holds on to the space in between.
    del blocks[::2]
    before = used_mb()
    if not give_back():
        pytest.skip("Only glibc can do this")
    assert used_mb() < before - 30
    assert all(block == b"x" * 50_000 for block in blocks)
