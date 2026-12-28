"""What was done with the photos, in sentences for people to read.

A library keeps one line per finished job in ``history.jsonl``, next to its index. A sync gives
each drive the lines of the other one. Nothing depends on them: what has to be copied is always
found out by comparing the drives, which also notices what other programs did.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from photorganizer.core import disks, library, records
from photorganizer.core.scan import STATE_DIR

logger = logging.getLogger(__name__)

_FILE_NAME: Final = "history.jsonl"


@dataclass(frozen=True, slots=True)
class Event:
    """One line of the history."""

    #: The same on every drive that has this line.
    id: str
    at: datetime
    text: str
    #: Something went wrong, or needs attention.
    problem: bool = False


def _path(root: Path) -> Path:
    return root / STATE_DIR / _FILE_NAME


def count(number: int, thing: str = "file") -> str:
    """``1 file``, ``2,000 files``."""
    return f"{number:,} {thing}" + ("" if number == 1 else "s")


def names(*folders: Path) -> str:
    """The drives of these folders, as people call them: ``PHOTOS A and PHOTOS B``."""
    drives = [disks.drive_name(folder) for folder in folders]
    if len(set(drives)) < len(drives):  # test folders on one drive, say
        drives = [str(folder) for folder in folders]
    return " and ".join("this computer" if d == "This computer" else d for d in drives)


def _library_of(folder: Path) -> Path | None:
    """The library to write to for a job in ``folder``, which can be a part of it."""
    for place in (folder, *folder.parents):
        if library.peek_id(place) is not None:
            return place
    return library.find_root(folder)


def note(text: str, *folders: Path, problem: bool = False) -> None:
    """Add a line to the history of the libraries that ``folders`` belong to.

    Folders outside of a library are left alone. Never raises: the job itself went fine.
    """
    event = {
        "id": uuid.uuid4().hex,
        "at": datetime.now(UTC).isoformat(),
        "text": text,
        "problem": problem,
    }
    for root in dict.fromkeys(_library_of(folder) for folder in folders):
        if root is not None:
            try:
                records.append(_path(root), [event])
            except OSError as exc:
                logger.warning("Can't write to the history of %s: %s", root, exc)


def _events(root: Path) -> dict[str, Event]:
    found = {}
    for record in records.read(_path(root)):
        try:
            at = datetime.fromisoformat(str(record["at"]))
            event = Event(
                str(record["id"]),
                at if at.tzinfo else at.replace(tzinfo=UTC),
                str(record["text"]),
                bool(record.get("problem")),
            )
        except (KeyError, ValueError):
            logger.warning("Ignoring an unreadable line in the history of %s", root)
            continue
        found[event.id] = event
    return found


def read(*roots: Path) -> list[Event]:
    """The history of these libraries together, newest first. Raises ``OSError``."""
    found: dict[str, Event] = {}
    for root in roots:
        found.update(_events(root))
    return sorted(found.values(), key=lambda event: event.at, reverse=True)


def copy_missing(source: Path, dest: Path) -> int:
    """Add the lines to ``dest`` that only ``source`` has. Returns how many. Raises ``OSError``."""
    known = _events(dest)
    missing = [event for id_, event in _events(source).items() if id_ not in known]
    records.append(
        _path(dest),
        (
            {"id": e.id, "at": e.at.isoformat(), "text": e.text, "problem": e.problem}
            for e in missing
        ),
    )
    return len(missing)
