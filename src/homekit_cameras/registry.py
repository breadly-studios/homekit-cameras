"""Remembers cameras across restarts.

Apple Home drops an accessory, with its room and automations, when a bridge
stops listing it. So the cameras seen last are stored and offered right after
a start, even while the console is down. Numbers are never given out twice.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path

from . import statefile

FIRST_AID = 10


@dataclass
class Known:
    """What Apple Home must keep seeing the same way."""

    aid: int
    name: str
    model: str
    mac: str
    doorbell: bool
    present: bool = True


def _parse(text: str) -> dict[str, Known]:
    # Leave out what only a newer version knows, so that going back works.
    names = {field.name for field in fields(Known)}
    return {
        k: Known(**{name: value for name, value in v.items() if name in names})
        for k, v in json.loads(text)["cameras"].items()
    }


class Registry:
    """A small JSON file, replaced as a whole on every change."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self.cameras: dict[str, Known] = statefile.read(path, _parse) or {}

    def remember(self, camera_id: str, name: str, model: str, mac: str, doorbell: bool) -> Known:
        """Return the entry of a camera, new or updated.

        A doorbell stays one: its services must not change once paired.
        """
        known = self.cameras.get(camera_id)
        if known is None:
            aid = max((k.aid for k in self.cameras.values()), default=FIRST_AID - 1) + 1
            return self._store(camera_id, Known(aid, name, model, mac, doorbell))
        new = Known(known.aid, name, model, mac, known.doorbell or doorbell)
        return new if new == known else self._store(camera_id, new)

    def forget(self, camera_id: str) -> None:
        """Stop offering a camera, but keep its number for its return."""
        if camera_id in self.cameras:
            self._store(camera_id, replace(self.cameras[camera_id], present=False))

    def _store(self, camera_id: str, known: Known) -> Known:
        """Change an entry on the disk first. If that fails, nothing changes.

        A number that Apple Home knows and the file does not could go to
        another camera after a restart.
        """
        cameras = self.cameras | {camera_id: known}
        data = {"cameras": {k: asdict(v) for k, v in cameras.items()}}
        statefile.write(self._path, json.dumps(data, indent=1))
        self.cameras = cameras
        return known
