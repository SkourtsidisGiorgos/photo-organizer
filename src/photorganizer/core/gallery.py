"""Gallery browsing model (prompt 08): the library's own ``YEAR/MM/`` folder structure.

No new database — this module walks :func:`photorganizer.core.scan.scan` and buckets each
file by its *actual* parent folder read as ``YEAR/MM``. This is deliberately different from
``core/stats.py``'s "misplaced files" structure-health check: that check compares a file's
actual folder against the folder its *resolved capture date* says it should be in, to flag
mistakes. Here there is no "should be" — whatever ``YEAR/MM`` folder a file actually sits in
*is* its album, because the gallery is a browser, not an auditor. A file that doesn't sit
exactly two folders deep in a ``YEAR/MM`` shape (loose files at the library root, or folders
such as ``Chats/WhatsApp`` or ``2024/12/holiday``) is not part of any year/month album. All of
those together are the "unorganized" node, and each such folder is a node of its own, so nothing
in the library is invisible from the gallery.

Building the year/month tree (:func:`build_tree`) is cheap (one stat-walk, no EXIF reads).
Building the entries for a single node (:func:`build_entries`) resolves each file's capture
date too because the gallery grid needs it both for the default sort and for the
preview/tooltip's "Taken" field. The index already knows it for files it has seen; for the others
it takes one EXIF/exiftool read per file (via ``core/dates.py``). So this step is the slow one and
is meant to run on a worker thread, with cooperative cancellation.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Literal

from photorganizer.core.dates import resolve_taken_date
from photorganizer.core.index import entry_lookup
from photorganizer.core.scan import scan
from photorganizer.models import DateSource, MediaKind

logger = logging.getLogger(__name__)

_YEAR_RE = re.compile(r"^\d{4}$")
_MONTH_RE = re.compile(r"^(0[1-9]|1[0-2])$")

#: Which slice of the library a :class:`GalleryNode` selects.
NodeKind = Literal["all", "year", "month", "unorganized", "folder"]

#: How :func:`sort_entries` orders a node's files.
SortBy = Literal["taken", "filename"]


class LibraryNotFoundError(FileNotFoundError):
    """The gallery's library root does not exist (e.g. an unplugged drive)."""


@dataclass(frozen=True, slots=True)
class GalleryNode:
    """One selectable node in the gallery's year/month sidebar tree."""

    kind: NodeKind
    year: int | None = None
    month: int | None = None
    #: For a "folder" node: the folder relative to the library, ``/``-separated.
    folder: str | None = None

    @staticmethod
    def all() -> GalleryNode:
        return GalleryNode(kind="all")

    @staticmethod
    def for_year(year: int) -> GalleryNode:
        return GalleryNode(kind="year", year=year)

    @staticmethod
    def for_month(year: int, month: int) -> GalleryNode:
        return GalleryNode(kind="month", year=year, month=month)

    @staticmethod
    def unorganized() -> GalleryNode:
        return GalleryNode(kind="unorganized")

    @staticmethod
    def for_folder(folder: str) -> GalleryNode:
        return GalleryNode(kind="folder", folder=folder)


@dataclass(slots=True)
class MonthSummary:
    """One month's file count/bytes within a :class:`YearSummary`."""

    month: int
    count: int = 0
    bytes: int = 0


@dataclass(slots=True)
class YearSummary:
    """One calendar year's totals, with only the months that actually have files."""

    year: int
    count: int = 0
    bytes: int = 0
    months: list[MonthSummary] = field(default_factory=list)


@dataclass(slots=True)
class FolderSummary:
    """A folder outside the ``YEAR/MM`` albums, counted with everything below it."""

    path: str
    count: int = 0
    bytes: int = 0


@dataclass(slots=True)
class GalleryTree:
    """Per-year/month counts of the whole library, built from its folder structure."""

    total_count: int = 0
    total_bytes: int = 0
    years: list[YearSummary] = field(default_factory=list)
    unorganized_count: int = 0
    unorganized_bytes: int = 0
    #: The folders the unorganized files are in, each parent before its subfolders.
    folders: list[FolderSummary] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class GalleryEntry:
    """One media file as shown in the grid, with its capture date already resolved."""

    path: Path
    kind: MediaKind
    size: int
    taken: datetime | None
    date_source: DateSource | None


def _year_month(relative: PurePosixPath) -> tuple[int, int] | None:
    """The ``(year, month)`` a file's *actual* parent folder reads as, or ``None``."""
    parts = relative.parent.parts
    if len(parts) != 2:
        return None
    year_part, month_part = parts
    if not (_YEAR_RE.match(year_part) and _MONTH_RE.match(month_part)):
        return None
    return int(year_part), int(month_part)


def _matches(node: GalleryNode, relative: PurePosixPath) -> bool:
    year_month = _year_month(relative)
    if node.kind == "all":
        return True
    if node.kind == "unorganized":
        return year_month is None
    if node.kind == "folder":
        return year_month is None and relative.is_relative_to(node.folder or "")
    if node.kind == "year":
        return year_month is not None and year_month[0] == node.year
    # "month"
    return year_month is not None and year_month == (node.year, node.month)


def _summarize_folders(files: list[tuple[PurePosixPath, int]]) -> list[FolderSummary]:
    """The folders worth showing: those that hold files, and those that hold several of these.

    A folder whose only content is one other folder would just be an extra click.
    """
    totals: dict[PurePosixPath, FolderSummary] = {}
    subfolders: dict[PurePosixPath, set[PurePosixPath]] = {}
    direct: set[PurePosixPath] = set()
    for relative, size in files:
        direct.add(relative.parent)
        for folder in relative.parents:
            summary = totals.setdefault(folder, FolderSummary(folder.as_posix()))
            summary.count += 1
            summary.bytes += size
            subfolders.setdefault(folder.parent, set()).add(folder)
    root = PurePosixPath()
    return [
        totals[folder]
        for folder in sorted(totals, key=lambda f: f.parts)
        if folder != root and (folder in direct or len(subfolders.get(folder, ())) > 1)
    ]


def _require_root(root: Path) -> None:
    if not root.is_dir():
        raise LibraryNotFoundError(f"Library path not found: {root}")


def build_tree(root: Path) -> GalleryTree:
    """Build the year/month navigation tree for the library rooted at ``root``.

    Cheap: one pass over :func:`~photorganizer.core.scan.scan` (a stat per file, no EXIF
    reads), so this is fine to call fairly often — still worth running on a worker thread for
    a very large library, which is why it never touches Qt.
    """
    _require_root(root)
    tree = GalleryTree()
    by_year: dict[int, dict[int, MonthSummary]] = {}
    elsewhere: list[tuple[PurePosixPath, int]] = []
    for media in scan(root):
        relative = PurePosixPath(media.path.relative_to(root).as_posix())
        tree.total_count += 1
        tree.total_bytes += media.size
        year_month = _year_month(relative)
        if year_month is None:
            tree.unorganized_count += 1
            tree.unorganized_bytes += media.size
            elsewhere.append((relative, media.size))
            continue
        year, month = year_month
        months = by_year.setdefault(year, {})
        summary = months.setdefault(month, MonthSummary(month=month))
        summary.count += 1
        summary.bytes += media.size

    for year in sorted(by_year):
        month_list = sorted(by_year[year].values(), key=lambda m: m.month)
        tree.years.append(
            YearSummary(
                year=year,
                count=sum(m.count for m in month_list),
                bytes=sum(m.bytes for m in month_list),
                months=month_list,
            )
        )
    tree.years.sort(key=lambda y: y.year, reverse=True)
    tree.folders = _summarize_folders(elsewhere)
    return tree


def build_entries(
    root: Path,
    node: GalleryNode,
    *,
    is_cancelled: Callable[[], bool] | None = None,
) -> list[GalleryEntry]:
    """Every file selected by ``node``, with its capture date resolved.

    This is the slow step (one EXIF/exiftool read for each file not in the index) — meant to
    run on a worker thread. ``is_cancelled`` is polled between files for cooperative
    cancellation (e.g. the user switched to a different month before this finished); a
    cancelled run simply returns whatever it gathered so far.
    """
    _require_root(root)
    cancelled = is_cancelled or (lambda: False)
    out: list[GalleryEntry] = []
    indexed = entry_lookup(root)
    for media in scan(root):
        if cancelled():
            break
        if not _matches(node, PurePosixPath(media.path.relative_to(root).as_posix())):
            continue
        record = indexed(media.path)
        if record is not None and record.date_source is not None:
            taken, source = record.taken_at, record.date_source
        else:
            date_result = resolve_taken_date(media.path)
            taken, source = date_result.taken, date_result.source
        out.append(
            GalleryEntry(
                path=media.path,
                kind=media.kind,
                size=media.size,
                taken=taken,
                date_source=source,
            )
        )
    return out


def filter_entries(
    entries: list[GalleryEntry],
    *,
    kind: MediaKind | None = None,
    name_contains: str = "",
) -> list[GalleryEntry]:
    """Return the subset of ``entries`` matching an optional kind and filename substring."""
    needle = name_contains.strip().lower()
    out = entries
    if kind is not None:
        out = [e for e in out if e.kind is kind]
    if needle:
        out = [e for e in out if needle in e.path.name.lower()]
    return out


def sort_entries(entries: list[GalleryEntry], by: SortBy) -> list[GalleryEntry]:
    """Return ``entries`` sorted by taken date (default, undated last) or filename."""
    if by == "filename":
        return sorted(entries, key=lambda e: e.path.name.lower())

    # Undated entries sort after every dated one, regardless of how far in the future
    # datetime.max is — they simply have no meaningful position in a taken-date timeline.
    def sort_key(e: GalleryEntry) -> tuple[bool, datetime, str]:
        return (e.taken is None, e.taken or datetime.max, e.path.name.lower())

    return sorted(entries, key=sort_key)
