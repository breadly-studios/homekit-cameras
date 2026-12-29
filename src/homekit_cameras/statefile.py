"""Files that must survive a power cut: written whole, with a last good copy."""

from __future__ import annotations

import contextlib
import logging
import os
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger(__name__)
# What parsing damaged content raises.
_DAMAGED = (ValueError, KeyError, TypeError, AttributeError)


class StateError(Exception):
    """A stored file is damaged and there is no good copy."""


def _copy_of(path: Path) -> Path:
    return path.with_name(path.name + ".bak")


def _replace(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    # The files hold pairing keys, so only this user may read them.
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(path)


def write(path: Path, text: str) -> None:
    _replace(path, text)
    _replace(_copy_of(path), text)


def read[T](path: Path, parse: Callable[[str], T]) -> T | None:
    """Parse a file, or its last good copy when it is damaged.

    ``None`` means that there is no file. Starting empty instead of failing
    would make Apple Home forget the bridge or its cameras.
    """
    copy = _copy_of(path)
    try:
        return parse(path.read_text())
    except FileNotFoundError:
        if not copy.exists():
            return None
        log.warning("%s is missing, using its last good copy", path)
    except OSError as err:
        raise StateError(f"Cannot read {path}: {err.strerror}") from err
    except _DAMAGED:
        log.warning("%s is damaged, trying the last good copy", path)
        with contextlib.suppress(OSError):
            _replace(path.with_name(path.name + ".damaged"), path.read_text(errors="replace"))
    try:
        text = copy.read_text()
        value = parse(text)
    except (OSError, *_DAMAGED) as err:
        raise StateError(
            f"{path} is damaged or missing and has no good copy. Restore it from a backup, "
            f"or move it and {copy.name} away to start over"
        ) from err
    # Until here the damaged file stays, so a crash never leaves nothing.
    try:
        _replace(path, text)
    except OSError as err:
        raise StateError(f"Cannot write {path}: {err.strerror}") from err
    return value


def keep_copy(path: Path, parse: Callable[[str], object]) -> None:
    """Update the copy of a file that another library writes."""
    try:
        text = path.read_text()
        parse(text)
        copy = _copy_of(path)
        if not copy.exists() or copy.read_text() != text:
            _replace(copy, text)
    except (OSError, *_DAMAGED) as err:
        log.warning("Cannot keep a copy of %s: %s", path, type(err).__name__)
