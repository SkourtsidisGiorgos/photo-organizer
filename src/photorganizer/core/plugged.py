"""Drives that are plugged in: take them out safely, and open those that won't open.

A drive that is unplugged while a program still uses it is marked as "not closed properly", and
Linux refuses to open it until it was repaired. So :func:`take_out` closes a drive the proper way
and stops it, or tells which program is in the way. It never forces anything.
:func:`closed_drives` finds drives that are connected but didn't open, and :func:`open_drive` and
:func:`repair` do what the "Disks" app of the desktop would do.

Only on Linux, through UDisks. Elsewhere :func:`available` is false.
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from photorganizer.core import disks, udisks
from photorganizer.core.busy import LibraryBusyError, working_on

logger = logging.getLogger(__name__)

_NO_OPTIONS: Final = ("a{sv}", "0")
_FILESYSTEM: Final = f"{udisks.SERVICE}.Filesystem"
_DRIVE: Final = f"{udisks.SERVICE}.Drive"
#: The desktop often looks at a drive for a moment, for example to make thumbnails.
_TRIES_IF_BUSY: Final = 4
_WAIT_IF_BUSY: Final = 1.0
#: Writing out what is still in memory can take a while on a slow drive.
_CLOSE_TIMEOUT: Final = 300.0
_REPAIR_TIMEOUT: Final = 3600.0

_SHELLS: Final = frozenset({"bash", "zsh", "fish", "sh", "dash"})


def available() -> bool:
    """Whether this works on this computer."""
    return udisks.available()


@dataclass(frozen=True, slots=True)
class TakenOut:
    """What :func:`take_out` did with the drive that holds ``folder``."""

    folder: Path
    name: str
    #: Nothing uses it any more, so it can be unplugged.
    safe: bool
    #: Programs that still use it, as ``name (what)``.
    users: list[str] = field(default_factory=list)
    problem: str = ""


@dataclass(frozen=True, slots=True)
class ClosedDrive:
    """A partition on a drive that is plugged in but not open."""

    #: What UDisks calls it.
    path: str
    name: str
    uuid: str
    filesystem: str


# --- Taking a drive out ----------------------------------------------------------------------


def _mount_folder(folder: Path) -> Path | None:
    """The top folder of the plugged-in drive that holds ``folder``."""
    drives = disks.external_drives()
    return next((f for f in (folder, *folder.parents) if f in drives), None)


def users_of(drive: Path) -> list[str]:
    """The programs of this user that have a file or folder of ``drive`` open."""
    found: dict[str, str] = {}
    prefix = f"{drive}{os.sep}"
    for process in Path("/proc").glob("[0-9]*"):
        used = _used_by(process, str(drive), prefix)
        if used is None:
            continue
        try:
            name = (process / "comm").read_text().strip()
        except OSError:
            continue
        if process.name == str(os.getpid()):
            name = "this app"
        elif name in _SHELLS:
            name = f"a terminal ({name})"
        found.setdefault(name, used)
    return [f"{name}, in {used}" if used else name for name, used in sorted(found.items())]


def _used_by(process: Path, drive: str, prefix: str) -> str | None:
    """What a process uses there, relative to the drive, or ``None``."""
    links = [process / "cwd", process / "exe"]
    with contextlib.suppress(OSError):  # another user's process, or gone
        links += (process / "fd").iterdir()
    for link in links:
        try:
            target = str(link.readlink())
        except OSError:
            continue
        if target == drive:
            return ""
        if target.startswith(prefix):
            return target.removeprefix(prefix)
    return None


def _close(path: str, wait: Callable[[float], None]) -> None:
    """Unmount. Raises :class:`udisks.UDisksError` if it is still busy after some tries."""
    for tries_left in reversed(range(_TRIES_IF_BUSY)):
        try:
            udisks.call(path, _FILESYSTEM, "Unmount", *_NO_OPTIONS, timeout=_CLOSE_TIMEOUT)
            return
        except udisks.UDisksError as exc:
            if not exc.busy or not tries_left:
                raise
        wait(_WAIT_IF_BUSY)


def take_out(folder: Path, *, wait: Callable[[float], None] = time.sleep) -> TakenOut:
    """Close the drive that holds ``folder`` and stop it, so it can be unplugged.

    Nothing is forced: a drive that is in use stays open, and the result names the programs.
    """
    drive = _mount_folder(folder)
    if drive is None:
        return TakenOut(folder, disks.drive_name(folder), False, problem="It isn't plugged in.")
    try:
        with working_on("removing the drive", folder):  # a job may have no file open right now
            return _take_out(folder, drive, wait)
    except LibraryBusyError as exc:
        return TakenOut(folder, drive.name, False, problem=str(exc))


def _take_out(folder: Path, drive: Path, wait: Callable[[float], None]) -> TakenOut:
    name = drive.name
    try:
        everything = udisks.everything()
        disk = _disk_with(everything, drive)
        if disk is None:
            return TakenOut(folder, name, False, problem="The system doesn't know this drive.")
        # A drive can have several partitions. All have to be closed before it can be stopped.
        for path, interfaces in everything.items():
            if interfaces.get("Block", {}).get("Drive") != disk:
                continue
            for _mount in interfaces.get("Filesystem", {}).get("MountPoints", []):
                _close(path, wait)
    except udisks.UDisksError as exc:
        logger.info("Can't close %s: %s", drive, exc)
        if exc.busy:
            return TakenOut(folder, name, False, users=users_of(drive), problem="It is in use.")
        return TakenOut(folder, name, False, problem=str(exc))
    except (ValueError, KeyError, TypeError) as exc:
        logger.warning("Can't close %s", drive, exc_info=True)
        return TakenOut(folder, name, False, problem=f"The system's answer is unclear: {exc}")
    _stop(everything[disk].get("Drive", {}), disk)
    logger.info("Closed %s", drive)
    return TakenOut(folder, name, True)


def _disk_with(everything: dict[str, dict[str, dict[str, Any]]], mounted: Path) -> str | None:
    for interfaces in everything.values():
        places = interfaces.get("Filesystem", {}).get("MountPoints", [])
        if str(mounted) in (udisks.text(place) for place in places):
            disk = interfaces.get("Block", {}).get("Drive", "/")
            return disk if disk in everything else None
    return None


def _stop(drive: dict[str, Any], path: str) -> None:
    """Park and switch off a closed drive. It is safe without this too, so it may fail."""
    if not drive.get("CanPowerOff"):
        return
    try:
        udisks.call(path, _DRIVE, "PowerOff", *_NO_OPTIONS, timeout=60)
    except udisks.UDisksError as exc:
        logger.info("Can't switch off %s: %s", path, exc)


# --- Opening a drive -------------------------------------------------------------------------


def closed_drives() -> list[ClosedDrive]:
    """Partitions on USB drives that could be open but aren't."""
    if not available():
        return []
    try:
        everything = udisks.everything()
        return sorted(_find_closed(everything), key=lambda d: (d.name, d.uuid))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.info("Can't look for closed drives: %s", exc)
        return []


def _find_closed(everything: dict[str, dict[str, dict[str, Any]]]) -> list[ClosedDrive]:
    found = []
    for path, interfaces in everything.items():
        block, filesystem = interfaces.get("Block"), interfaces.get("Filesystem")
        if block is None or filesystem is None or filesystem.get("MountPoints"):
            continue
        drive = everything.get(block.get("Drive", "/"), {}).get("Drive", {})
        hidden = block.get("HintSystem") or block.get("HintIgnore")
        if drive.get("ConnectionBus") != "usb" or hidden or block.get("IdUsage") != "filesystem":
            continue
        name = block.get("IdLabel") or drive.get("Model") or "A drive without a name"
        found.append(ClosedDrive(path, name, block.get("IdUUID", ""), block.get("IdType", "")))
    return found


def open_drive(drive: ClosedDrive) -> Path:
    """Open the drive as the file manager would. Raises ``OSError`` if that doesn't work."""
    place = udisks.call(drive.path, _FILESYSTEM, "Mount", *_NO_OPTIONS, timeout=60)
    logger.info("Opened %s at %s", drive.name, place)
    return Path(place)


def needs_repair(drive: ClosedDrive) -> bool:
    """Whether the drive's file system has a fault that :func:`repair` may solve. Only looks."""
    if not _can("Check", drive) or not _can("Repair", drive):
        return False
    fine = udisks.call(drive.path, _FILESYSTEM, "Check", *_NO_OPTIONS, timeout=_REPAIR_TIMEOUT)
    return not fine


def repair(drive: ClosedDrive) -> bool:
    """Repair the drive's file system, and return whether it is fine now.

    Raises ``OSError`` if it couldn't be repaired. This changes the drive, so ask first.
    """
    logger.info("Repairing the file system of %s", drive.name)
    done = udisks.call(drive.path, _FILESYSTEM, "Repair", *_NO_OPTIONS, timeout=_REPAIR_TIMEOUT)
    return bool(done) and not needs_repair(drive)


def _can(what: str, drive: ClosedDrive) -> bool:
    """Whether the program for this kind of file system is installed."""
    answer = udisks.call(
        f"{udisks.MANAGER}/Manager",
        f"{udisks.SERVICE}.Manager",
        f"Can{what}",
        "s",
        drive.filesystem,
    )
    return bool(answer[0])
