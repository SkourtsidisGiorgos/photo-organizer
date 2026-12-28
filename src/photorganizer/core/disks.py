"""Which physical disk a folder is on.

Two questions depend on it. Are the "two copies" really on two disks, so that one can fail? And
can both be read at the same time? That is twice as fast on two disks, but slower on two
partitions of one disk, whose head would have to jump back and forth.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

import psutil

_SYS_BLOCK = Path("/sys/dev/block")
_ATTACHED = Path("/sys/class/block")
_BY_UUID = Path("/dev/disk/by-uuid")
#: Where systems put drives that people plug in.
_PLUGGED_IN = (Path("/media"), Path("/run/media"), Path("/mnt"), Path("/Volumes"))


def physical_disk(path: Path) -> str | None:
    """Name of the disk that holds ``path`` (``"sda"``), or ``None`` if that can't be told.

    Only Linux says so in a simple way. Network, encrypted, and combined volumes have no single
    disk behind them and give ``None`` or a name of their own.
    """
    try:
        device = path.stat().st_dev
        entry = (_SYS_BLOCK / f"{os.major(device)}:{os.minor(device)}").resolve(strict=True)
    except (OSError, AttributeError):  # AttributeError: no os.major on Windows
        return None
    return entry.parent.name if (entry / "partition").exists() else entry.name


def filesystem_id(path: Path) -> str:
    """The UUID of the file system that holds ``path``, or ``""`` if that can't be told."""
    try:
        device = path.stat().st_dev
        links = sorted(_BY_UUID.iterdir())
    except OSError:
        return ""
    for link in links:
        with contextlib.suppress(OSError):
            if link.stat().st_rdev == device:
                return link.name
    return ""


def attached() -> frozenset[str]:
    """The names of all disks and partitions that are there now, open or not. Cheap to ask."""
    try:
        return frozenset(entry.name for entry in _ATTACHED.iterdir())
    except OSError:
        return frozenset()


def on_same_disk(a: Path, b: Path) -> bool | None:
    """Whether two folders share a physical disk; ``None`` if that can't be told."""
    try:
        if a.stat().st_dev == b.stat().st_dev:
            return True
    except OSError:
        return None
    disk_a, disk_b = physical_disk(a), physical_disk(b)
    if disk_a is None or disk_b is None:
        return None
    return disk_a == disk_b


def external_drives() -> list[Path]:
    """The top folders of the drives that are plugged in, sorted by name."""
    try:
        mounts = [Path(p.mountpoint) for p in psutil.disk_partitions(all=True)]
    except (OSError, RuntimeError):
        return []
    return sorted({m for m in mounts if any(base in m.parents for base in _PLUGGED_IN)})


def drive_name(path: Path) -> str:
    """What people call the drive that holds ``path``: ``PHOTOS``, or "This computer"."""
    for folder in (path, *path.parents):
        if any(base in folder.parents for base in _PLUGGED_IN) and os.path.ismount(folder):
            return folder.name
    return "This computer"
