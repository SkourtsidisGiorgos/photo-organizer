"""Discover supported media files under a root directory.

Replaces the legacy ``PhotoOrganizer.get_all_files``: a recursive walk that yields every
file whose suffix is in :data:`photorganizer.models.SUPPORTED`, attaching its size and
kind. Unreadable entries are skipped with a logged warning rather than aborting the scan.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

from photorganizer.models import MediaFile, MediaKind

logger = logging.getLogger(__name__)


def scan(root: Path) -> Iterator[MediaFile]:
    """Yield every supported media file under ``root`` (recursively).

    Files with an unsupported suffix are ignored. Entries that cannot be stat-ed (e.g.
    permission errors, broken symlinks) are skipped with a warning.

    The ``.photorganizer/`` directory (where the index and state live) is excluded.
    """
    for path in root.rglob("*"):
        # Exclude the app's own state directory
        if path.is_relative_to(root / ".photorganizer"):
            continue
        kind = MediaKind.from_suffix(path.suffix)
        if kind is None:
            continue
        try:
            if not path.is_file():
                continue
            size = path.stat().st_size
        except OSError as exc:
            logger.warning("Skipping unreadable file %s: %s", path, exc)
            continue
        yield MediaFile(path=path, size=size, kind=kind)


def scan_to_list(root: Path) -> list[MediaFile]:
    """Eagerly collect :func:`scan` into a list.

    The organizer needs a total file count and total byte size up front (for the disk-space
    check and the progress bar total), so it materialises one scan pass with this helper.
    """
    return list(scan(root))
