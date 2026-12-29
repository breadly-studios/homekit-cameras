"""Remembers cameras and lights across restarts.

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
# Far from the cameras, so that an older version, which knows no lights, cannot
# give the number of one to a new camera.
FIRST_LIGHT_AID = 1000


@dataclass
class Known:
    """What Apple Home must keep seeing the same way."""

    aid: int
    name: str
    model: str
    mac: str
    doorbell: bool
    present: bool = True
    speaker: bool = False
    dimmable: bool = False


def _parse(text: str) -> dict[str, Known]:
    # Leave out what only a newer version knows, so that going back works.
    names = {field.name for field in fields(Known)}
    return {
        k: Known(**{name: value for name, value in v.items() if name in names})
        for k, v in json.loads(text)["cameras"].items()
    }


class Registry:
    """A small JSON file, replaced as a whole on every change."""

    def __init__(self, path: Path, first_aid: int = FIRST_AID) -> None:
        self._path = path
        self._first_aid = first_aid
        self.known: dict[str, Known] = statefile.read(path, _parse) or {}

    def remember(
        self,
        camera_id: str,
        name: str,
        model: str,
        mac: str,
        doorbell: bool = False,
        speaker: bool = False,
        dimmable: bool = False,
    ) -> Known:
        """Return the entry of a camera or light, new or updated.

        What it once could do stays: its services must not change once paired.
        """
        known = self.known.get(camera_id)
        if known is None:
            aid = max((k.aid for k in self.known.values()), default=self._first_aid - 1) + 1
            return self._store(
                camera_id, Known(aid, name, model, mac, doorbell, True, speaker, dimmable)
            )
        new = Known(
            *(known.aid, name, model, mac),
            doorbell=known.doorbell or doorbell,
            speaker=known.speaker or speaker,
            dimmable=known.dimmable or dimmable,
        )
        return new if new == known else self._store(camera_id, new)

    def forget(self, camera_id: str) -> None:
        """Stop offering a camera, but keep its number for its return."""
        if camera_id in self.known:
            self._store(camera_id, replace(self.known[camera_id], present=False))

    def _store(self, camera_id: str, known: Known) -> Known:
        """Change an entry on the disk first. If that fails, nothing changes.

        A number that Apple Home knows and the file does not could go to
        another camera after a restart.
        """
        cameras = self.known | {camera_id: known}
        data = {"cameras": {k: asdict(v) for k, v in cameras.items()}}
        statefile.write(self._path, json.dumps(data, indent=1))
        self.known = cameras
        return known
