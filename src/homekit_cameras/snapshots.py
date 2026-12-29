"""Notes about the pictures that Apple Home asked for, to find out why a tile is dark."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

# A picture that took longer than this is worth a line in the log.
SLOW = 1.0

FRESH = "fresh"
REUSED = "reused"
FAILED = "failed"


@dataclass(frozen=True)
class SnapshotNote:
    """One request for a picture."""

    # When Apple Home asked, and how many seconds it waited.
    at: datetime
    seconds: float
    # A new picture from the console, the one from a moment ago, or no new one.
    result: str
    # The age of a picture that was not new, if one was shown.
    age: float | None = None

    def __str__(self) -> str:
        shown = self.result
        if self.age is not None:
            shown += f", showed one from {self.age:.0f} s ago"
        return f"{self.at:%H:%M:%S %Z}: {shown}, took {self.seconds:.2f} s"

    def public(self) -> dict[str, object]:
        return {
            "at": self.at.isoformat(timespec="seconds"),
            "seconds": round(self.seconds, 3),
            "result": self.result,
            "age": None if self.age is None else round(self.age, 1),
        }
