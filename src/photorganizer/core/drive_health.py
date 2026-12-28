"""What a drive says about its own condition.

Hard disks and SSDs keep count of their own trouble (S.M.A.R.T.), and often show it weeks before
they fail. On Linux the system service that mounts drives (UDisks) reads this every few minutes,
and hands it out without a password. This only asks that service; it never wakes or tests a drive.

Many USB adapters don't pass the information on. That is an answer too: "unknown", never "fine".
"""

from __future__ import annotations

import json
import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from photorganizer.core import disks

logger = logging.getLogger(__name__)

_SERVICE: Final = "org.freedesktop.UDisks2"
_BLOCK_DEVICES: Final = "/org/freedesktop/UDisks2/block_devices/"
_TIMEOUT: Final = 10.0
_HOT_CELSIUS: Final = 60

Condition = Literal["good", "warning", "failing", "unknown"]


@dataclass(frozen=True, slots=True)
class DriveHealth:
    """The condition of the disk that holds a folder."""

    condition: Condition
    #: One sentence for people.
    text: str
    bad_sectors: int | None = None
    hours_used: int | None = None


UNKNOWN: Final = DriveHealth("unknown", "This drive doesn't tell its condition.")


def _call(path: str, method: str, *args: str) -> Any:
    """Ask UDisks something. Raises ``OSError`` or ``ValueError`` if there is no answer."""
    command = ["busctl", "--system", "--json=short", "call", _SERVICE, path]
    command += ["org.freedesktop.DBus.Properties", method, "s" * len(args), *args]
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, timeout=_TIMEOUT, check=False
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError("UDisks doesn't answer") from exc
    if done.returncode != 0:
        raise OSError(done.stderr.strip() or f"busctl ended with {done.returncode}")
    return json.loads(done.stdout)["data"][0]


def _properties(drive: str, interface: str) -> dict[str, Any]:
    """All properties of a drive's interface, or nothing if it doesn't have that interface."""
    try:
        found = _call(drive, "GetAll", f"{_SERVICE}.{interface}")
    except OSError as exc:
        logger.debug("%s has no %s: %s", drive, interface, exc)
        return {}
    return {name: value["data"] for name, value in found.items()}


def check(folder: Path) -> DriveHealth:
    """The condition of the disk that holds ``folder``."""
    disk = disks.physical_disk(folder)
    if disk is None:
        return UNKNOWN
    try:
        drive = _call(_BLOCK_DEVICES + disk, "Get", f"{_SERVICE}.Block", "Drive")["data"]
        if ata := _properties(drive, "Drive.Ata"):
            return _judge_ata(ata)
        if nvme := _properties(drive, "NVMe.Controller"):
            return _judge_nvme(nvme)
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        logger.info("Can't read the condition of %s: %s", disk, exc)
    return UNKNOWN


def _judge_ata(found: dict[str, Any]) -> DriveHealth:
    if not found.get("SmartSupported") or not found.get("SmartUpdated"):
        return UNKNOWN
    sectors = int(found.get("SmartNumBadSectors", -1))
    bad_sectors = sectors if sectors >= 0 else None
    seconds = int(found.get("SmartPowerOnSeconds", 0))
    hours = seconds // 3600 if seconds else None

    def result(condition: Condition, text: str) -> DriveHealth:
        return DriveHealth(condition, text, bad_sectors, hours)

    if found.get("SmartFailing"):
        return result(
            "failing",
            "This drive reports that it is about to fail. Make sure that the other drive has "
            "everything, and replace this one now.",
        )
    if bad_sectors:
        return result(
            "warning",
            f"This drive has {bad_sectors:,} damaged spot(s). Such drives fail more often. "
            "Plan to replace it.",
        )
    if str(found.get("SmartSelftestStatus", "")).startswith(("fatal", "error")):
        return result("warning", "This drive failed its last self-test. Plan to replace it.")
    if int(found.get("SmartNumAttributesFailing", 0)) > 0:
        return result("warning", "This drive reports a worn-out part. Plan to replace it.")
    celsius = float(found.get("SmartTemperature", 0)) - 273.15
    if celsius >= _HOT_CELSIUS:
        return result("warning", f"This drive is very hot ({celsius:.0f} °C). Let it cool down.")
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
