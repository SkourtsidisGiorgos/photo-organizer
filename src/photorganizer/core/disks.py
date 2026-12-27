"""Which physical disk a folder is on.

Two questions depend on it. Are the "two copies" really on two disks, so that one can fail? And
can both be read at the same time? That is twice as fast on two disks, but slower on two
partitions of one disk, whose head would have to jump back and forth.
"""

from __future__ import annotations

import os
from pathlib import Path

_SYS_BLOCK = Path("/sys/dev/block")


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
