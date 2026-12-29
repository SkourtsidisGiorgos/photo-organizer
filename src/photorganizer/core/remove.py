"""Delete chosen files from a library, and the same files from its copy on another drive.

Choosing what to delete is the slow part, so it should only have to happen once. Files go to the
trash of the drive they are on, as one operation per drive, and :func:`undo` brings both back.

On the other drive a file is deleted only if it is at the same place and has the same content.
Anything else stays: a different photo that happens to have that name, a copy that is filed
elsewhere, or a duplicate if the one that was kept isn't there as well. If that drive isn't
connected, nothing is lost either: the deletion is remembered (see
:func:`photorganizer.core.trash.deleted_files`), and the next sync offers to repeat it there.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from photorganizer.core import history, library, trash
from photorganizer.core.busy import one_at_a_time, working_on
from photorganizer.core.index import checksum, digest_lookup
from photorganizer.events import NULL_REPORTER, ProgressReporter, log_and_report

logger = logging.getLogger(__name__)

#: Starts with "clean", so sync takes it for a deliberate deletion and not for a lost file.
_KIND = "clean-selected"


@dataclass(slots=True)
class DriveReport:
    """What happened on one drive."""

    root: Path
    operation_id: str | None = None
    deleted: list[Path] = field(default_factory=list)
    failed: list[Path] = field(default_factory=list)
    freed_bytes: int = 0


@dataclass(slots=True)
class RemoveReport:
    """The result of :func:`delete_selected`."""

    library: DriveReport
    #: ``None`` if only one drive was asked for, or the other one isn't connected.
    other: DriveReport | None = None
    #: Not on the other drive at that place, as paths relative to the library.
    not_on_other: list[str] = field(default_factory=list)
    #: On the other drive under that name, but with other content or unreadable. Left alone.
    different_on_other: list[str] = field(default_factory=list)
    #: On the other drive, but the file that was kept instead is not. Left alone.
    needed_on_other: list[str] = field(default_factory=list)

    def describe(self) -> str:
        """What happened, in a sentence for the user."""
        parts = [f"Deleted {len(self.library.deleted):,} file(s)"]
        if self.other is not None:
            parts[0] += f" here and {len(self.other.deleted):,} on the other drive"
        if failed := len(self.library.failed) + (len(self.other.failed) if self.other else 0):
            parts.append(f"{failed:,} could not be deleted, see the log")
        if self.not_on_other:
            parts.append(f"{len(self.not_on_other):,} not found on the other drive")
        if self.different_on_other:
            parts.append(
                f"{len(self.different_on_other):,} kept on the other drive because the content "
                "there is different"
            )
        if self.needed_on_other:
            parts.append(
                f"{len(self.needed_on_other):,} kept on the other drive because the one you keep "
                "is not there"
            )
        return "; ".join(parts) + "."


def _check_roots(root: Path, other_root: Path) -> None:
    a, b = root.resolve(), other_root.resolve()
    if a == b or a in b.parents or b in a.parents:
        raise ValueError(f"The two folders must not be the same or inside each other: {other_root}")


def _known_checksums(root: Path, files: Sequence[Path]) -> dict[Path, str]:
    """Checksums from the index, or by reading the file. Unreadable files are left out."""
    known = digest_lookup(root)
    found: dict[Path, str] = {}
    for path in files:
        try:
            found[path] = known(path) or checksum(path)
        except OSError as exc:
            logger.warning("Cannot read %s: %s", path, exc)
    return found


def _trash_on(
    root: Path,
    files: Sequence[Path],
    lookup: Callable[[Path], str | None],
    reporter: ProgressReporter,
) -> DriveReport:
    report = DriveReport(root)
    if not files:
        return report
    try:
        manifest = trash.trash(root, _KIND, files, index_lookup=lookup, reporter=reporter)
    except OSError as exc:
        log_and_report(logger, reporter, logging.ERROR, f"Cannot delete files on {root}: {exc}")
        report.failed.extend(files)
        return report
    report.operation_id = manifest.operation_id
    done = {e.original_path: e.size for e in manifest.files if e.status == "trashed"}
    for path in files:
        if path in done:
            report.deleted.append(path)
            report.freed_bytes += done[path]
        else:
            report.failed.append(path)
        reporter.on_file(path, done.get(path, 0))
    log_and_report(
        logger,
        reporter,
        logging.INFO,
        f"Moved {len(report.deleted)} file(s) to the trash of {root}"
        + (f", {len(report.failed)} failed" if report.failed else ""),
    )
    return report


@one_at_a_time("a deletion", "root", "other_root")
def delete_selected(
    root: Path,
    files: Sequence[Path],
    *,
    other_root: Path | None = None,
    kept: Mapping[Path, Sequence[Path]] | None = None,
    reporter: ProgressReporter = NULL_REPORTER,
) -> RemoveReport:
    """Move ``files`` from the library at ``root`` to its trash, and their copies likewise.

    ``other_root`` is the library's folder on the other drive. A file that can't be deleted here
    isn't deleted there. ``kept`` names the files that a file is deleted in favour of: on the other
    drive it goes only if one of those is there too, with the same content. That they are still
    here is up to the caller. Raises ``ValueError`` if the two folders overlap. Either folder can be
    one inside the library.
    """
    root = library.home_of(root)
    if other_root is not None:
        other_root = library.home_of(other_root)
        _check_roots(root, other_root)
        if not other_root.is_dir():
            logger.warning("The other drive isn't connected: %s", other_root)
            other_root = None
    files = list(dict.fromkeys(files))
    reporter.on_start(len(files) * (2 if other_root is not None else 1), 0)
    checksums = _known_checksums(root, files)
    report = RemoveReport(library=_trash_on(root, files, checksums.get, reporter))
    if other_root is None:
        _note(report)
        return report

    copies: dict[Path, str] = {}
    known_here, known_there = digest_lookup(root), digest_lookup(other_root)

    def is_there(path: Path) -> bool:
        """Whether the other drive has the same file as ``path`` at the same place."""
        copy = other_root / path.relative_to(root)
        try:
            if not copy.is_file():
                return False
            return (known_here(path) or checksum(path)) == (known_there(copy) or checksum(copy))
        except OSError as exc:
            logger.warning("Cannot compare %s with %s: %s", path, copy, exc)
            return False

    stays: dict[Path, bool] = {}  # many files can go in favour of the same one
    for path in report.library.deleted:
        relative = path.relative_to(root)
        copy = other_root / relative
        try:
            if not copy.is_file():
                report.not_on_other.append(relative.as_posix())
                continue
            found = known_there(copy) or checksum(copy)
        except OSError as exc:
            logger.warning("Cannot read %s: %s", copy, exc)
            found = ""
        if not found or found != checksums.get(path):
            report.different_on_other.append(relative.as_posix())
            continue
        if kept is not None and path in kept:
            for keeper in kept[path]:
                if keeper not in stays:
                    stays[keeper] = is_there(keeper)
            if not any(stays[keeper] for keeper in kept[path]):
                report.needed_on_other.append(relative.as_posix())
                continue
        copies[copy] = found
    report.other = _trash_on(other_root, list(copies), copies.get, reporter)
    _note(report)
    return report


def _note(report: RemoveReport) -> None:
    drives = [d for d in (report.library, report.other) if d is not None and d.deleted]
    if drives:
        where = [f"{history.count(len(d.deleted))} from {history.names(d.root)}" for d in drives]
        text = f"Deleted {' and '.join(where)} (moved to the trash)."
        history.note(text, *(d.root for d in drives))


def undo(report: RemoveReport, *, reporter: ProgressReporter = NULL_REPORTER) -> trash.UndoReport:
    """Put back everything :func:`delete_selected` deleted, on both drives.

    A drive that is no longer connected counts as failed; its files stay in its trash.
    """
    total = trash.UndoReport()
    drives = [d for d in (report.library, report.other) if d is not None and d.operation_id]
    with working_on("an undo", *(drive.root for drive in drives)):
        for drive in drives:
            try:
                part = trash.undo(drive.root, drive.operation_id, reporter=reporter)
            except OSError as exc:
                log_and_report(
                    logger, reporter, logging.ERROR, f"Cannot restore files on {drive.root}: {exc}"
                )
                total.failed += len(drive.deleted)
                total.failed_files.extend(str(p) for p in drive.deleted)
                continue
            total.restored += part.restored
            total.already_restored += part.already_restored
            total.renamed += part.renamed
            total.failed += part.failed
            total.failed_files.extend(part.failed_files)
    return total
