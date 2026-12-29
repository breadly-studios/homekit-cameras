"""Checks the data folder at the start and says how to repair it."""

from __future__ import annotations

import os
import shlex
import stat
from collections.abc import Mapping
from pathlib import Path, PurePosixPath


def problem(folder: Path, environ: Mapping[str, str]) -> str | None:
    """Why ``folder`` cannot be used, with the likely repair, or ``None``.

    The compose file passes the folder's path on the server, as it put it
    together from ``DATA_DIR``, in ``HOST_DATA_PATH``.
    """
    if os.access(folder, os.R_OK | os.W_OK | os.X_OK):
        return None
    uid, gid = os.getuid(), os.getgid()
    on_host = environ.get("HOST_DATA_PATH", "")
    lines = [f"The data folder {folder} is not writable for user {uid}."]
    if on_host:
        lines.append(f"On the server it is {on_host} (DATA_DIR plus /homekit-cameras).")
    try:
        info = folder.stat()
    except OSError as err:
        lines.append(f"It cannot be looked at: {err.strerror}.")
        return "\n".join(lines)
    mode = stat.S_IMODE(info.st_mode)
    lines.append(f"It belongs to {info.st_uid}:{info.st_gid} with mode {mode:o}.")

    path = PurePosixPath(on_host)
    if path.name and path.name == path.parent.name:
        lines.append(
            f"DATA_DIR probably has the app's own folder in it. Set DATA_DIR={path.parent.parent} "
            "and update the stack; a restart alone keeps the old value."
        )
        return "\n".join(lines)
    target = shlex.quote(on_host) if on_host else "<the folder on the server>"
    owner_can = info.st_uid == uid and mode & stat.S_IRWXU == stat.S_IRWXU
    if owner_can:
        lines.append(
            "Owner and mode are right, so something else blocks it: a read-only mount or "
            "file system, or SELinux on the server."
        )
    elif info.st_uid == uid:
        lines.append(f"To repair it, run on the server: sudo chmod u+rwx {target}")
    else:
        lines.append(
            "Docker creates a missing folder as root. To repair it, run on the server: "
            f"sudo chown {uid}:{gid} {target}"
        )
    return "\n".join(lines)
