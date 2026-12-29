"""When were the drives last synced and checked, and is it time to do so again?

:func:`look_at` collects the facts about one connected drive. They can be saved
(:meth:`DriveFacts.to_dict`), because the drives are usually in a drawer when it is time for a
reminder. :func:`reminders` turns facts into sentences.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal

from photorganizer.core import disks, drive_health, index, library, phone
from photorganizer.core.drive_health import DriveHealth

logger = logging.getLogger(__name__)

SYNC_EVERY: Final = timedelta(days=30)
CHECK_EVERY: Final = timedelta(days=90)

#: What a reminder is about, so that a frontend can offer the right button.
Topic = Literal["backup", "check", "health"]


@dataclass(frozen=True, slots=True)
class DriveFacts:
    """What is known about one drive's library, as of ``seen_at``."""

    root: str
    name: str
    library_id: str
    seen_at: datetime
    files: int
    synced_at: datetime | None
    #: Files that came in after that sync, so the other drive doesn't have them.
    added_since: int
    #: Every file has been read and compared with its checksum since then.
    checked_at: datetime | None
    #: Groups of files that were imported from a phone before.
    phone_groups: tuple[str, ...] = ()
    health: DriveHealth = drive_health.UNKNOWN
    #: Of its file system, to recognize the drive when it is connected but not open.
    uuid: str = ""

    def to_dict(self) -> dict[str, Any]:
        """For saving as JSON."""
        data = asdict(self)
        for key in ("seen_at", "synced_at", "checked_at"):
            data[key] = data[key].isoformat() if data[key] else None
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DriveFacts:
        """Raises ``ValueError``, ``KeyError`` or ``TypeError`` for anything else."""
        values = dict(data)
        for key in ("seen_at", "synced_at", "checked_at"):
            values[key] = datetime.fromisoformat(values[key]) if values[key] else None
        values["phone_groups"] = tuple(values["phone_groups"])
        values["health"] = DriveHealth(**values["health"])
        return cls(**values)


@dataclass(frozen=True, slots=True)
class Reminder:
    """One thing to do, or to know."""

    topic: Topic
    text: str
    #: Can't wait.
    urgent: bool = False


def look_at(root: Path) -> DriveFacts:
    """The facts about the library at ``root``. Reads its index but none of the photos.

    Raises ``OSError`` if the folder or its index can't be read.
    """
    if not root.is_dir():
        raise FileNotFoundError(f"This folder isn't there. Is the drive connected? {root}")
    identity = library.peek(root) or library.LibraryIdentity("")
    files, added, checked_at = 0, 0, None
    if (root / index._INDEX_FILENAME).is_file():
        since = identity.synced_at.isoformat() if identity.synced_at else ""
        with index.IndexDB(root) as db:
            try:
                files, added, oldest = db.summary(since)
            except sqlite3.Error as exc:
                raise index.IndexUnusableError(db._explain(exc)) from exc
        checked_at = datetime.fromisoformat(oldest) if oldest else None
    return DriveFacts(
        root=str(root),
        name=disks.drive_name(root),
        library_id=identity.library_id,
        seen_at=datetime.now(UTC),
        files=files,
        synced_at=identity.synced_at,
        added_since=added if identity.synced_at else 0,
        checked_at=checked_at,
        phone_groups=tuple(sorted(phone.imported_groups(root))),
        health=drive_health.check(root),
        uuid=disks.filesystem_id(root),
    )


def locate(wanted: Sequence[str], known: Sequence[DriveFacts]) -> list[str]:
    """Where the libraries are now that were at ``wanted``; empty places are filled.

    A drive can turn up at another place than last time, which its library's id tells. Empty
    places get the libraries of drives that are connected and not chosen yet.
    """
    connected = library.find_on_drives(disks.external_drives())
    ids = {drive.root: drive.library_id for drive in known}
    result = list(wanted)
    for i, place in enumerate(result):
        if place and not Path(place).is_dir() and (wanted_id := ids.get(place)):
            for folder in connected:
                if str(folder) not in result and library.peek_id(folder) == wanted_id:
                    result[i] = str(folder)
                    break
    for folder in connected:
        if "" in result and str(folder) not in result:
            result[result.index("")] = str(folder)
    return result


def in_words(when: datetime, now: datetime) -> str:
    """``today``, ``yesterday``, ``5 days ago``, ``3 months ago``."""
    days = (now.astimezone().date() - when.astimezone().date()).days
    if days <= 0:
        return "today"
    if days == 1:
        return "yesterday"
    if days < 60:
        return f"{days} days ago"
    return f"{days // 30} months ago" if days < 730 else f"{days // 365} years ago"


def reminders(drives: Sequence[DriveFacts], *, now: datetime | None = None) -> list[Reminder]:
    """What needs attention, most important first. Nothing if there are no drives yet."""
    if not drives:
        return []
    now = now or datetime.now(UTC)
    found = [
        Reminder("health", f"{d.name}: {d.health.text}", urgent=d.health.condition == "failing")
        for d in drives
        if d.health.condition in ("failing", "warning")
    ]
    for drive in drives:
        if drive.added_since:
            found.append(
                Reminder(
                    "backup",
                    f"{drive.added_since:,} file(s) on {drive.name} are not on the other drive "
                    "yet. If this drive fails, they are lost.",
                    urgent=True,
                )
            )
    synced = [d.synced_at for d in drives if d.synced_at is not None]
    for drive in drives:
        # A sync writes the same time on both drives. A drive that isn't connected and was last seen
        # before that sync may well have been part of it.
        if synced and drive.synced_at != max(synced) and drive.seen_at >= max(synced):
            found.append(
                Reminder(
                    "backup",
                    f"{drive.name} was not part of the last backup, so photos may be missing there."
                    if drive.synced_at is not None
                    else f"{drive.name} has no backup yet. Your photos may be on one drive only.",
                    urgent=True,
                )
            )
    if not synced:
        found.append(
            Reminder("backup", "No backup is on record yet. Connect both drives and make one.")
        )
    elif now - max(synced) > SYNC_EVERY:
        found.append(Reminder("backup", f"The last backup was {in_words(max(synced), now)}."))
    for drive in drives:
        if drive.checked_at is not None and now - drive.checked_at > CHECK_EVERY:
            found.append(
                Reminder(
                    "check",
                    f"{drive.name} was last checked for damaged files "
                    f"{in_words(drive.checked_at, now)}.",
                )
            )
    return sorted(found, key=lambda r: not r.urgent)
