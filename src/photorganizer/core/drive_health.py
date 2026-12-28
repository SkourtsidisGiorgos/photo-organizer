"""What a drive says about its own condition, and whether it is getting worse.

Hard disks and SSDs keep count of their own trouble (S.M.A.R.T.), and often show it weeks before
they fail. On Linux the system service that mounts drives (UDisks) reads this every few minutes,
and hands it out without a password. This only asks that service; it never wakes or tests a drive.

A disk has spare room, and moves data there when a spot goes bad. A few such spots that stay the
same for years are no reason to worry, but a number that grows is the best sign there is of a disk
that is about to fail. So the numbers are remembered, on this computer and per disk
(:class:`History`).

Many USB adapters don't pass the information on. That is an answer too: "unknown", never "fine".
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal

from photorganizer import logging_setup
from photorganizer.core import disks, udisks

logger = logging.getLogger(__name__)

_HOT_CELSIUS: Final = 60
#: More damaged spots than this are bad news even if their number stays the same.
_FEW_SPOTS: Final = 10
#: A number that grew this recently means that the disk is getting worse now, and urgently so if
#: it grew by this many.
_GROWING: Final = timedelta(days=180)
_FAST: Final = 3

#: S.M.A.R.T. attributes: data that couldn't be read or moved to a spare spot so far.
_WAITING: Final = (197, 198)

Condition = Literal["good", "watch", "warning", "failing", "unknown"]


@dataclass(frozen=True, slots=True)
class DriveHealth:
    """The condition of the disk that holds a folder."""

    #: ``watch`` is good to know, but nothing to act on. ``failing`` can't wait.
    condition: Condition
    #: One or two sentences for people.
    text: str
    bad_sectors: int | None = None
    hours_used: int | None = None


UNKNOWN: Final = DriveHealth("unknown", "This drive doesn't tell its condition.")


def history_file() -> Path:
    """Where the numbers of damaged spots are remembered."""
    return logging_setup.default_log_dir().parent / "drive-health.json"


class History:
    """How many damaged spots each disk had, and since when. Only changes are written down."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def _load(self) -> dict[str, list[tuple[date, int]]]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            return {
                str(disk): [(date.fromisoformat(day), int(count)) for day, count in entries]
                for disk, entries in data.items()
            }
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            logger.warning("Can't read %s: %s", self._path, exc)
            return {}

    def add(self, disk: str, count: int, today: date) -> list[tuple[date, int]]:
        """Remember today's number, and return all numbers of this disk, oldest first."""
        known = self._load()
        entries = known.setdefault(disk, [])
        if entries and entries[-1][1] == count:
            return entries
        entries.append((today, count))
        data = {k: [(day.isoformat(), number) for day, number in v] for k, v in known.items()}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(f"{self._path.name}.tmp")
            tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
            tmp.replace(self._path)
        except OSError as exc:
            logger.warning("Can't write %s: %s", self._path, exc)
        return entries


def check(folder: Path, *, today: date | None = None) -> DriveHealth:
    """The condition of the disk that holds ``folder``."""
    name = disks.physical_disk(folder)
    if name is None or not udisks.available():
        return UNKNOWN
    try:
        path = udisks.properties(udisks.BLOCK_DEVICES + name, "Block")["Drive"]
        disk = udisks.properties(path, "Drive")
        if ata := _properties(path, "Drive.Ata"):
            key = str(disk.get("Id") or path)
            return _judge_ata(ata, _waiting(path), key, today or datetime.now().astimezone().date())
        if nvme := _properties(path, "NVMe.Controller"):
            return _judge_nvme(nvme)
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        logger.info("Can't read the condition of %s: %s", name, exc)
    return UNKNOWN


def _properties(path: str, interface: str) -> dict[str, Any]:
    """The properties of an interface, or nothing if the drive doesn't have it."""
    try:
        return udisks.properties(path, interface)
    except udisks.UDisksError as exc:
        logger.debug("%s has no %s: %s", path, interface, exc)
        return {}


def _waiting(path: str) -> int:
    """How many spots hold data that can't be read for certain."""
    try:
        interface = f"{udisks.SERVICE}.Drive.Ata"
        attributes = udisks.call(path, interface, "SmartGetAttributes", "a{sv}", "0")
        # Each is (id, name, flags, value, worst, threshold, raw number, its unit, more).
        return max((int(a[6]) for a in attributes if a[0] in _WAITING), default=0)
    except (OSError, ValueError, IndexError, TypeError) as exc:
        logger.debug("%s doesn't list its numbers: %s", path, exc)
        return 0


def _judge_ata(found: dict[str, Any], waiting: int, disk: str, today: date) -> DriveHealth:
    if not found.get("SmartSupported") or not found.get("SmartUpdated"):
        return UNKNOWN
    spots = int(found.get("SmartNumBadSectors", -1))
    seconds = int(found.get("SmartPowerOnSeconds", 0))

    def result(condition: Condition, text: str) -> DriveHealth:
        hours = seconds // 3600 if seconds else None
        return DriveHealth(condition, text, spots if spots >= 0 else None, hours)

    history = History(history_file()).add(disk, spots, today) if spots >= 0 else []
    if found.get("SmartFailing"):
        return result(
            "failing",
            "This drive reports that it is about to fail. Make sure that the other drive has "
            "everything, and replace this one now.",
        )
    if history:
        # What it was half a year ago, or as long ago as is known.
        older = [entry for entry in history if today - entry[0] > _GROWING]
        day, before = older[-1] if older else history[0]
        if spots - before >= _FAST:
            return result(
                "failing",
                f"This drive is getting worse: it had {before:,} damaged spot(s) on "
                f"{day:%d %b %Y}, and has {spots:,} now. Make sure that the other drive has "
                "everything, and replace this one soon.",
            )
        if spots > before:
            return result(
                "warning",
                f"This drive had {before:,} damaged spot(s) on {day:%d %b %Y}, and has {spots:,} "
                "now. That is still few, but make sure that the other drive has everything. You "
                "will be warned if it goes on.",
            )
    if waiting:
        return result(
            "warning",
            f"This drive has {waiting:,} spot(s) that it can't read for certain. Check for "
            "damaged files, and plan to replace it.",
        )
    if spots > _FEW_SPOTS:
        return result(
            "warning", f"This drive has {spots:,} damaged spots. That is a lot. Plan to replace it."
        )
    if str(found.get("SmartSelftestStatus", "")).startswith(("fatal", "error")):
        return result("warning", "This drive failed its last self-test. Plan to replace it.")
    if int(found.get("SmartNumAttributesFailing", 0)) > 0:
        return result("warning", "This drive reports a worn-out part. Plan to replace it.")
    celsius = float(found.get("SmartTemperature", 0)) - 273.15
    if celsius >= _HOT_CELSIUS:
        return result("warning", f"This drive is very hot ({celsius:.0f} °C). Let it cool down.")
    if spots > 0:
        since = f", the same as on {history[-1][0]:%d %b %Y}" if history[-1][0] != today else ""
        return result(
            "watch",
            f"This drive has replaced {spots:,} damaged spot(s) with spare ones{since}. That is "
            "fine as long as the number stays the same. You will be warned if it grows.",
        )
    return result("good", "This drive reports no problems.")


def _judge_nvme(found: dict[str, Any]) -> DriveHealth:
    if not found.get("SmartUpdated"):
        return UNKNOWN
    hours = int(found.get("SmartPowerOnHours", 0)) or None
    if warnings := found.get("SmartCriticalWarning"):
        what = ", ".join(str(w) for w in warnings)
        return DriveHealth(
            "failing", f"This drive reports a serious problem ({what}). Replace it.", None, hours
        )
    return DriveHealth("good", "This drive reports no problems.", None, hours)
