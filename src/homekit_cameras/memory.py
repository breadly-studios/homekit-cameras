"""Gives memory that is no longer used back to the server."""

from __future__ import annotations

import asyncio
import ctypes

INTERVAL = 60.0


def give_back() -> bool:
    """Return whether the C library could be asked.

    Views and pictures need large buffers for a moment. glibc keeps the space
    between what is still in use, so the app would look bigger every hour.
    """
    try:
        trim = ctypes.CDLL(None).malloc_trim
    except (AttributeError, OSError):
        return False
    trim(ctypes.c_size_t(0))
    return True


async def keep_small() -> None:
    while True:
        await asyncio.sleep(INTERVAL)
        give_back()
