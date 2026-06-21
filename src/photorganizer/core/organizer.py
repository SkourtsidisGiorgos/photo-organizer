"""Organize media into ``<dest>/YEAR/MM/`` folders by capture date.

This is the behavior the rewrite most needs to preserve, ported from the legacy
``PhotoOrganizer`` as a **plan-then-execute** engine:

- :meth:`Organizer.plan` is pure — it scans the source, resolves each file's capture date,
  and returns a list of :class:`~photorganizer.models.PlannedMove` describing the intended
  ``YEAR/MM`` destinations and actions. It touches no destination files, so it doubles as
  the dry-run preview.
- :meth:`Organizer.execute` performs a plan: making directories, copying/moving with
  integrity verification and retries, honoring dry-run, and reporting progress.

Folder layout (preserved exactly): ``year = str(date.year)``,
``month = str(date.month).zfill(2)`` -> ``<dest>/YEAR/MM/<filename>``.
"""

from __future__ import annotations

import logging
import shutil
import time
from collections.abc import Callable
from pathlib import Path

import humanize
import psutil

from photorganizer.core.dates import resolve_taken_date
from photorganizer.core.scan import scan_to_list
from photorganizer.events import NULL_REPORTER, ProgressReporter, log_and_report
from photorganizer.models import (
    DuplicatePolicy,
    FileAction,
    OperationResult,
    PlannedMove,
)

logger = logging.getLogger(__name__)

# 100 MB safety margin for the destination free-space check (ported from legacy).
_DISK_SAFETY_MARGIN = 100 * 1024 * 1024
# Bytes compared from the head of two same-size files when deciding duplicate-ness.
_QUICK_COMPARE_BYTES = 512
# Same-size files whose mtimes differ by <= this many seconds are treated as duplicates.
_MTIME_DUPLICATE_WINDOW = 2.0


class DiskSpaceError(RuntimeError):
    """Raised by :meth:`Organizer.execute` when the destination lacks free space."""


class Organizer:
    """Plan and execute year/month organization of a source directory."""

    def __init__(
        self,
        source_dir: Path,
        dest_dir: Path,
        *,
        move_files: bool = False,
        dry_run: bool = False,
        duplicate_policy: DuplicatePolicy = DuplicatePolicy.SKIP,
        retry_count: int = 3,
    ) -> None:
        self.source_dir = source_dir
        self.dest_dir = dest_dir
        self.move_files = move_files
        self.dry_run = dry_run
        self.duplicate_policy = duplicate_policy
        self.retry_count = retry_count

    # --- Planning (pure, no filesystem writes) ---------------------------------------

    def plan(self) -> list[PlannedMove]:
        """Build the list of intended moves without touching the destination.

        Safe to call for a dry-run preview. Within a single planning pass we track names
        already claimed in each target folder so that two source files mapping to the same
        destination name are disambiguated consistently (the second is renamed/skipped just
        as it would be against an on-disk file).
        """
        moves: list[PlannedMove] = []
        # Names reserved per target dir during this plan, so intra-batch collisions resolve.
        reserved: dict[Path, set[str]] = {}

        for media in scan_to_list(self.source_dir):
            date_result = resolve_taken_date(media.path)
            taken = date_result.taken
            target_dir = self.dest_dir / str(taken.year) / f"{taken.month:02d}"
            claimed = reserved.setdefault(target_dir, set())

            dest, action = self._resolve_destination(media.path, target_dir, claimed)
            if action != "skip":
                claimed.add(dest.name)

            moves.append(
                PlannedMove(
                    source=media.path,
                    dest=dest,
                    taken=taken,
                    date_source=date_result.source,
                    action=action,
                )
            )
        return moves

    def _resolve_destination(
        self, source: Path, target_dir: Path, claimed: set[str]
    ) -> tuple[Path, FileAction]:
        """Decide the destination path + action for one file given the duplicate policy."""
        base_dest = target_dir / source.name
        conflict = base_dest.name in claimed or base_dest.exists()

        if not conflict:
            return base_dest, ("move" if self.move_files else "copy")

        if self.duplicate_policy is DuplicatePolicy.REPLACE:
            return base_dest, ("move" if self.move_files else "copy")

        if self.duplicate_policy is DuplicatePolicy.SKIP:
            # Only an on-disk file with the same name can be a true duplicate to skip.
            if base_dest.exists() and _is_duplicate_file(source, base_dest):
                return base_dest, "skip"
            return self._unique_name(base_dest, claimed), ("move" if self.move_files else "copy")

        # RENAME: always disambiguate.
        return self._unique_name(base_dest, claimed), ("move" if self.move_files else "copy")

    @staticmethod
    def _unique_name(dest: Path, claimed: set[str]) -> Path:
        """Append ``_1``, ``_2``, ... until the name is free on disk and within this plan."""
        base, suffix = dest.stem, dest.suffix
        counter = 1
        candidate = dest
        while candidate.name in claimed or candidate.exists():
            candidate = dest.parent / f"{base}_{counter}{suffix}"
            counter += 1
        return candidate

    # --- Execution -------------------------------------------------------------------

    def execute(
        self,
        plan: list[PlannedMove] | None = None,
        reporter: ProgressReporter = NULL_REPORTER,
        *,
        should_cancel: Callable[[], bool] | None = None,
    ) -> OperationResult:
        """Perform a plan (or compute one first), reporting progress.

        Honors ``dry_run`` (no filesystem writes). Verifies the destination free space
        before starting and raises :class:`DiskSpaceError` if insufficient.

        ``should_cancel`` is an optional cooperative-cancellation predicate polled before
        each file; when it returns ``True`` the per-file loop stops early and the partial
        :class:`OperationResult` gathered so far is returned. Leaving it ``None`` preserves
        the historical, non-cancellable behavior.
        """
        if plan is None:
            plan = self.plan()

        result = OperationResult()
        total_bytes = sum(self._safe_size(m.source) for m in plan if m.action != "skip")
        result.total_bytes = total_bytes

        self._check_disk_space(total_bytes)

        log_and_report(
            logger,
            reporter,
            logging.INFO,
            f"{'(dry-run) ' if self.dry_run else ''}Organizing {len(plan)} files "
            f"({humanize.naturalsize(total_bytes)}); duplicates={self.duplicate_policy.value}",
        )
        reporter.on_start(total_files=len(plan), total_bytes=total_bytes)

        start = time.time()
        for move in plan:
            if should_cancel is not None and should_cancel():
                log_and_report(
                    logger, reporter, logging.WARNING, "Cancelled; stopping after current batch."
                )
                break
            size = self._safe_size(move.source)
            if self._process(move, reporter):
                if move.action == "skip":
                    result.skipped += 1
                else:
                    result.processed += 1
            else:
                result.failed += 1
                result.failed_files.append(move.source)
            reporter.on_file(move.source, size)

        result.duration_seconds = time.time() - start
        self._log_summary(result, reporter)
        reporter.on_done(result)
        return result

    def _process(self, move: PlannedMove, reporter: ProgressReporter) -> bool:
        """Execute a single planned move with retries; return success."""
        if move.action == "skip":
            log_and_report(
                logger, reporter, logging.INFO, f"Skipping duplicate: {move.source.name}"
            )
            return True

        verb = "move" if move.action == "move" else "copy"
        if self.dry_run:
            log_and_report(
                logger,
                reporter,
                logging.INFO,
                f"Would {verb} {move.source} -> {move.dest}",
            )
            return True

        for attempt in range(1, self.retry_count + 1):
            try:
                move.dest.parent.mkdir(parents=True, exist_ok=True)
                source_size = move.source.stat().st_size
                if move.action == "move":
                    shutil.move(str(move.source), str(move.dest))
                else:
                    shutil.copy2(str(move.source), str(move.dest))

                if not _verify_integrity(move.dest, source_size):
                    raise OSError("integrity check failed after transfer")
                return True
            except PermissionError:
                logger.warning(
                    "Permission denied on %s (attempt %d/%d); retrying",
                    move.source.name,
                    attempt,
                    self.retry_count,
                )
                time.sleep(1)
            except Exception as exc:
                if attempt == self.retry_count:
                    log_and_report(
                        logger,
                        reporter,
                        logging.ERROR,
                        f"Failed to {verb} {move.source.name} after "
                        f"{self.retry_count} attempts: {exc}",
                    )
                    return False
                logger.warning(
                    "Retrying %s (attempt %d/%d): %s",
                    move.source.name,
                    attempt + 1,
                    self.retry_count,
                    exc,
                )
                time.sleep(1)
        return False

    def _check_disk_space(self, total_size: int) -> None:
        """Raise :class:`DiskSpaceError` if the destination lacks room (skipped in dry-run)."""
        if self.dry_run:
            return
        self.dest_dir.mkdir(parents=True, exist_ok=True)
        free = psutil.disk_usage(str(self.dest_dir)).free
        # A move within the same filesystem needs only the margin, not the full payload.
        needed = _DISK_SAFETY_MARGIN if self.move_files else total_size + _DISK_SAFETY_MARGIN
        if free < needed:
            raise DiskSpaceError(
                f"Not enough space in destination: need "
                f"{humanize.naturalsize(needed)}, have {humanize.naturalsize(free)}"
            )

    def _log_summary(self, result: OperationResult, reporter: ProgressReporter) -> None:
        log_and_report(
            logger,
            reporter,
            logging.INFO,
            f"Done: {result.processed} processed, {result.skipped} skipped, "
            f"{result.failed} failed, {humanize.naturalsize(result.total_bytes)} in "
            f"{humanize.naturaldelta(result.duration_seconds)}",
        )
        if result.failed_files:
            logger.warning("Failed files (%d):", len(result.failed_files))
            for path in result.failed_files:
                logger.warning("  - %s", path)

    @staticmethod
    def _safe_size(path: Path) -> int:
        try:
            return path.stat().st_size
        except OSError:
            return 0


# --- Duplicate / integrity helpers (ported from legacy, made standalone) -------------


def _is_duplicate_file(source: Path, dest: Path) -> bool:
    """Fast metadata-first duplicate check between two same-named files.

    Ported from the legacy ``is_duplicate_file``: same size is required; zero-byte files are
    duplicates; same size + near-identical mtime is a duplicate; otherwise compare the first
    512 bytes.
    """
    try:
        s, d = source.stat(), dest.stat()
    except OSError:
        return False

    if s.st_size != d.st_size:
        return False
    if s.st_size == 0:
        return True
    if abs(s.st_mtime - d.st_mtime) <= _MTIME_DUPLICATE_WINDOW:
        return True
    return _heads_match(source, dest, s.st_size)


def _heads_match(a: Path, b: Path, size: int) -> bool:
    """Compare the leading bytes of two files."""
    n = min(_QUICK_COMPARE_BYTES, size)
    try:
        with a.open("rb") as fa, b.open("rb") as fb:
            return fa.read(n) == fb.read(n)
    except OSError:
        return False


def _verify_integrity(dest: Path, expected_size: int) -> bool:
    """Confirm the destination exists and matches the source size after a transfer."""
    try:
        return dest.exists() and dest.stat().st_size == expected_size
    except OSError:
        return False
