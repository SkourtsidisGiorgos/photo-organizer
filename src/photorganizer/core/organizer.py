"""Organize media into destination folders by capture date, per a configurable template.

This is the behavior the rewrite most needs to preserve, ported from the legacy
``PhotoOrganizer`` as a **plan-then-execute** engine:

- :meth:`Organizer.plan` is pure — it scans the source, resolves each file's capture date,
  and returns a list of :class:`~photorganizer.models.PlannedMove` describing the intended
  destinations and actions. It touches no destination files, so it doubles as the dry-run
  preview.
- :meth:`Organizer.execute` performs a plan: making directories, copying/moving with
  integrity verification and retries, honoring dry-run, and reporting progress. Copies are
  verified against the disk before they get their real name, and a file replaced under
  :attr:`DuplicatePolicy.REPLACE` goes to the destination's trash.

Folder layout is driven by :mod:`photorganizer.core.templates` (prompt 09); the default
template, ``"{year}/{month}"``, renders exactly the historical hardcoded
``<dest>/YEAR/MM/<filename>`` layout.

Companion grouping (prompt 09, on by default): RAW+JPG, HEIC/JPG+Live-Photo-``.mov``, and
``.xmp``/``.aae`` sidecars sharing an exact basename in the same source folder are kept
together — the group's primary (RAW beats JPG, image beats its Live-Photo video) resolves the
date and every member files into the same destination folder under it, renaming together as a
unit on collision. Sidecars are the only non-:data:`~photorganizer.models.SUPPORTED` files this
module ever touches, and only as companions.
"""

from __future__ import annotations

import errno
import filecmp
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import humanize
import psutil

from photorganizer.core import history, index, templates
from photorganizer.core.busy import working_on
from photorganizer.core.dates import resolve_taken_date
from photorganizer.core.fileops import (
    DestinationExistsError,
    VerifyFailedError,
    copy_verified,
)
from photorganizer.core.scan import describe_types, find_unsupported, scan_to_list
from photorganizer.core.trash import TrashSession
from photorganizer.events import NULL_REPORTER, ProgressReporter, log_and_report
from photorganizer.models import (
    DuplicatePolicy,
    FileAction,
    MediaFile,
    MediaKind,
    OperationResult,
    PlannedMove,
)

logger = logging.getLogger(__name__)

# 100 MB safety margin for the destination free-space check (ported from legacy).
_DISK_SAFETY_MARGIN = 100 * 1024 * 1024
#: Suffix for in-flight copies; never valid library content.
_TMP_SUFFIX = ".porg-tmp"
# Sidecar suffixes companion-grouped along with their owning media file — the only
# non-SUPPORTED files this module ever plans/moves, and only riding along with a companion.
_SIDECAR_SUFFIXES: frozenset[str] = frozenset({".xmp", ".aae"})
# Lower sorts first: which kind wins as a companion group's primary (RAW beats JPG/image,
# image beats its Live-Photo video).
_PRIMARY_PRIORITY: dict[MediaKind, int] = {
    MediaKind.RAW: 0,
    MediaKind.IMAGE: 1,
    MediaKind.VIDEO: 2,
}


class DiskSpaceError(RuntimeError):
    """Raised by :meth:`Organizer.execute` when the destination lacks free space."""


@dataclass(frozen=True, slots=True)
class _CallbackToken:
    """Adapts a ``should_cancel`` predicate to the token the copy primitive polls."""

    predicate: Callable[[], bool] | None

    def is_cancelled(self) -> bool:
        return self.predicate is not None and self.predicate()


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
        template: str = templates.DEFAULT_TEMPLATE,
        pair_companions: bool = True,
    ) -> None:
        # Validated eagerly (before any scanning/planning) so a typo surfaces immediately.
        templates.validate_template(template)
        self.source_dir = source_dir
        self.dest_dir = dest_dir
        self.move_files = move_files
        self.dry_run = dry_run
        self.duplicate_policy = duplicate_policy
        self.retry_count = retry_count
        self.template = template
        self.pair_companions = pair_companions

    # --- Planning (pure, no filesystem writes) ---------------------------------------

    def plan(self, *, should_cancel: Callable[[], bool] | None = None) -> list[PlannedMove]:
        """Build the list of intended moves without touching the destination.

        Safe to call for a dry-run preview. Within a single planning pass we track names
        already claimed in each target folder so that two source files mapping to the same
        destination name are always both kept (the second is renamed, whatever the duplicate
        policy). A file that is already where it belongs is skipped, and so is one that was put
        somewhere on purpose (see :meth:`_is_kept`). When ``pair_companions``
        is enabled (the default), same-basename RAW+JPG/Live-Photo/sidecar groups are detected
        and planned as a unit; disabled, every file plans independently exactly as it always
        has. Cancelling returns the moves planned so far.
        """
        moves: list[PlannedMove] = []
        action: FileAction = "move" if self.move_files else "copy"
        folders: dict[Path, FolderNames] = {}

        media = scan_to_list(self.source_dir)
        groups: list[tuple[MediaFile, list[Path]]] = (
            group_media_by_companions(media) if self.pair_companions else [(m, []) for m in media]
        )

        for primary, companions in groups:
            if should_cancel is not None and should_cancel():
                break
            date_result = resolve_taken_date(primary.path)
            taken = date_result.taken
            target_dir = self.dest_dir / templates.render_template(
                self.template, taken, primary.kind
            )
            if self._is_kept(primary.path, target_dir):
                moves.extend(
                    PlannedMove(
                        source=member,
                        dest=member,
                        taken=taken,
                        date_source=date_result.source,
                        action="skip",
                        group_primary=primary.path if companions else None,
                        companion_count=len(companions) if member == primary.path else 0,
                    )
                    for member in (primary.path, *companions)
                )
                continue
            if target_dir not in folders:
                folders[target_dir] = FolderNames(target_dir)
            resolved = resolve_destination_group(
                primary.path,
                companions,
                target_dir,
                folders[target_dir],
                self.duplicate_policy,
                action,
            )
            for member in (primary.path, *companions):
                dest, member_action = resolved[member]
                if member_action != "skip":
                    folders[target_dir].reserve(dest.name)
                moves.append(
                    PlannedMove(
                        source=member,
                        dest=dest,
                        taken=taken,
                        date_source=date_result.source,
                        action=member_action,
                        group_primary=primary.path if companions else None,
                        companion_count=len(companions) if member == primary.path else 0,
                    )
                )
        return moves

    def _is_kept(self, path: Path, target_dir: Path) -> bool:
        """Whether ``path`` is in an album or a separate folder of the library being organized.

        Screenshots and chat pictures would otherwise be mixed into the photos, and albums
        dissolved. Choosing such a folder itself as the source still organizes it.
        """
        source_dir, dest_dir = self.source_dir.resolve(), self.dest_dir.resolve()
        folder = source_dir / path.parent.relative_to(self.source_dir)
        if not folder.is_relative_to(dest_dir):
            return False
        kept = templates.kept_folder(
            PurePosixPath(folder.relative_to(dest_dir).as_posix()),
            PurePosixPath(target_dir.relative_to(self.dest_dir).as_posix()),
        )
        return kept is not None and source_dir in (dest_dir / kept).parents

    def left_behind(self, plan: list[PlannedMove]) -> list[Path]:
        """Source files the plan doesn't cover because the app doesn't know their type."""
        planned = {m.source for m in plan}
        return [p for p in find_unsupported(self.source_dir) if p not in planned]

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
        each file and while copying; when it returns ``True`` the run stops and the partial
        :class:`OperationResult` gathered so far is returned. Leaving it ``None`` preserves
        the historical, non-cancellable behavior.
        """
        folders = () if self.dry_run else (self.source_dir, self.dest_dir)
        with working_on("organizing", *folders):
            return self._execute(plan, reporter, should_cancel)

    def _execute(
        self,
        plan: list[PlannedMove] | None,
        reporter: ProgressReporter,
        should_cancel: Callable[[], bool] | None,
    ) -> OperationResult:
        if plan is None:
            plan = self.plan(should_cancel=should_cancel)

        result = OperationResult()
        total_bytes = sum(self._safe_size(m.source) for m in plan if m.action != "skip")
        result.total_bytes = total_bytes
        token = _CallbackToken(should_cancel)

        self._check_disk_space(total_bytes)

        log_and_report(
            logger,
            reporter,
            logging.INFO,
            f"{'(dry-run) ' if self.dry_run else ''}Organizing {len(plan)} files "
            f"({humanize.naturalsize(total_bytes)}); duplicates={self.duplicate_policy.value}",
        )
        reporter.on_start(total_files=len(plan), total_bytes=total_bytes)

        left_behind = self.left_behind(plan)
        if left_behind:
            log_and_report(
                logger,
                reporter,
                logging.WARNING,
                f"{len(left_behind)} file(s) are not photos or videos and stay in the source: "
                f"{describe_types(left_behind)}",
            )

        start = time.time()
        with TrashSession(self.dest_dir, "organize-replace") as replaced:
            for move in plan:
                if token.is_cancelled():
                    result.cancelled = True
                    break
                size = self._safe_size(move.source)
                try:
                    succeeded = self._process(move, reporter, replaced, token)
                except index._Cancelled:
                    result.cancelled = True
                    break
                if not succeeded:
                    result.failed += 1
                    result.failed_files.append(move.source)
                elif move.action == "skip":
                    result.skipped += 1
                else:
                    result.processed += 1
                reporter.on_file(move.source, size)
        if result.cancelled:
            log_and_report(
                logger, reporter, logging.WARNING, "Cancelled; stopping after current batch."
            )
        result.operation_id = replaced.operation_id
        if result.operation_id is not None:
            log_and_report(
                logger,
                reporter,
                logging.INFO,
                f"Replaced files are in the trash of {self.dest_dir} "
                f"(operation {result.operation_id})",
            )

        result.duration_seconds = time.time() - start
        self._log_summary(result, reporter)
        if not self.dry_run and (result.processed or result.failed):
            text = (
                f"{history.count(result.processed)} {'moved' if self.move_files else 'copied'} "
                f"into date folders from {self.source_dir}."
            )
            if result.failed:
                text += f" {history.count(result.failed)} failed."
            history.note(text, self.dest_dir, problem=result.failed > 0)
        reporter.on_done(result)
        return result

    def _process(
        self,
        move: PlannedMove,
        reporter: ProgressReporter,
        replaced: TrashSession,
        token: _CallbackToken,
    ) -> bool:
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

        error: Exception | None = None
        for attempt in range(1, self.retry_count + 1):
            try:
                self._transfer(move, replaced, token)
                return True
            except (DestinationExistsError, FileNotFoundError) as exc:
                error = exc  # trying again won't change this
                break
            except (OSError, VerifyFailedError) as exc:
                error = exc
                if attempt < self.retry_count:
                    logger.warning(
                        "Could not %s %s (attempt %d/%d), retrying: %s",
                        verb,
                        move.source.name,
                        attempt,
                        self.retry_count,
                        exc,
                    )
                    time.sleep(1)
        log_and_report(
            logger, reporter, logging.ERROR, f"Failed to {verb} {move.source.name}: {error}"
        )
        return False

    def _transfer(self, move: PlannedMove, replaced: TrashSession, token: _CallbackToken) -> None:
        """Copy or move one file without ever leaving a partial or overwritten one behind."""
        replace = self.duplicate_policy is DuplicatePolicy.REPLACE
        move.dest.parent.mkdir(parents=True, exist_ok=True)

        if move.action == "move" and (move.source.stat().st_dev == move.dest.parent.stat().st_dev):
            if os.path.lexists(move.dest):
                if not replace:
                    raise DestinationExistsError(f"Destination already exists: {move.dest}")
                replaced.send(move.dest)
            try:
                move.source.rename(move.dest)
                return
            except OSError as exc:
                if exc.errno != errno.EXDEV:  # e.g. a bind mount: same device, still refuses
                    raise

        copy_verified(
            move.source,
            move.dest,
            tmp_suffix=_TMP_SUFFIX,
            token=token,
            replace=replace,
            before_replace=replaced.send,
        )
        if move.action == "move":
            try:
                move.source.unlink()
            except OSError as exc:
                logger.warning("Copied %s but could not remove it: %s", move.source, exc)

    def _check_disk_space(self, total_size: int) -> None:
        """Raise :class:`DiskSpaceError` if the destination lacks room (skipped in dry-run)."""
        if self.dry_run:
            return
        self.dest_dir.mkdir(parents=True, exist_ok=True)
        free = psutil.disk_usage(str(self.dest_dir)).free
        # A move within the same filesystem needs only the margin, not the full payload.
        renames = self.move_files and (self.source_dir.stat().st_dev == self.dest_dir.stat().st_dev)
        needed = _DISK_SAFETY_MARGIN if renames else total_size + _DISK_SAFETY_MARGIN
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


# --- Companion grouping (prompt 09) ---------------------------------------------------


def group_media_by_companions(media: list[MediaFile]) -> list[tuple[MediaFile, list[Path]]]:
    """Group scanned media into ``(primary, companions)`` pairs by exact same-folder basename.

    Only an *exact* ``(parent, stem)`` match pairs — ``IMG_001.jpg`` and ``IMG_001 (1).jpg``
    have different stems and never group. ``companions`` holds companion *paths* only (other
    SUPPORTED siblings sharing the primary's directory+stem, plus any ``.xmp``/``.aae``
    sidecar of that basename); a companion's own date is never resolved; it inherits the
    primary's. Files with no companions come back with an empty list — a "singleton" group
    that :meth:`Organizer.plan` treats identically to a file scanned with pairing disabled.
    """
    by_key: dict[tuple[Path, str], list[MediaFile]] = {}
    order: list[tuple[Path, str]] = []
    for m in media:
        key = (m.path.parent, m.path.stem)
        if key not in by_key:
            order.append(key)
        by_key.setdefault(key, []).append(m)

    groups: list[tuple[MediaFile, list[Path]]] = []
    for key in order:
        members = by_key[key]
        primary = min(members, key=lambda m: (_PRIMARY_PRIORITY[m.kind], m.path.suffix.lower()))
        companions = [m.path for m in members if m.path != primary.path]
        companions.extend(find_sidecars(primary.path))
        groups.append((primary, companions))
    return groups


def find_sidecars(primary_path: Path) -> list[Path]:
    """Same-basename ``.xmp``/``.aae`` sidecars of ``primary_path``.

    These are the only non-:data:`~photorganizer.models.SUPPORTED` files organize and import
    ever touch, and only as companions of a media file — never independently.
    """
    found: list[Path] = []
    for suffix in sorted(_SIDECAR_SUFFIXES):
        for candidate_suffix in (suffix, suffix.upper()):
            candidate = primary_path.with_suffix(candidate_suffix)
            if candidate.is_file():
                found.append(candidate)
                break
    return found


# --- Destination resolution (shared with core/importer.py) ---------------------------


class FolderNames:
    """Names in use in one destination folder: on disk, or reserved by the current plan.

    Compared without regard to case. The drives may be NTFS or exFAT, where ``IMG_1.JPG`` and
    ``img_1.jpg`` are the same file and writing the second destroys the first.
    """

    def __init__(self, folder: Path) -> None:
        try:
            self._on_disk = {entry.name.casefold() for entry in folder.iterdir()}
        except OSError:
            self._on_disk = set()
        self._reserved: set[str] = set()

    def reserve(self, name: str) -> None:
        """Claim ``name`` for a file this plan will write."""
        self._reserved.add(name.casefold())

    def is_reserved(self, name: str) -> bool:
        return name.casefold() in self._reserved

    def is_taken(self, name: str) -> bool:
        return name.casefold() in self._on_disk or self.is_reserved(name)


def _already_there(source: Path, dest: Path) -> bool:
    """Whether ``dest`` *is* ``source`` (organizing a library onto itself)."""
    try:
        return dest.samefile(source)
    except OSError:
        return False


def resolve_destination(
    source: Path,
    target_dir: Path,
    names: FolderNames,
    duplicate_policy: DuplicatePolicy,
    action: FileAction,
) -> tuple[Path, FileAction]:
    """Decide the destination path + action for one file given a duplicate policy.

    Standalone so both :class:`Organizer` and ``core/importer.py`` share one
    collision-resolution implementation. ``action`` is the action to return for a placement
    (``"copy"`` or ``"move"``); a policy-driven skip always overrides it.
    """
    return resolve_destination_group(source, [], target_dir, names, duplicate_policy, action)[
        source
    ]


def resolve_destination_group(
    primary: Path,
    companions: list[Path],
    target_dir: Path,
    names: FolderNames,
    duplicate_policy: DuplicatePolicy,
    action: FileAction,
) -> dict[Path, tuple[Path, FileAction]]:
    """Decide destinations for an entire companion group as one unit.

    Every member (the primary and its companions) keeps the *same* stem — a collision bumps
    the whole group's stem together (``IMG_001_1.dng`` + ``IMG_001_1.jpg``), never splitting
    it. Under ``SKIP``, numbered names are checked for a copy from an earlier run too, so
    organizing the same source twice adds nothing. A companion the earlier run did not have is
    still placed next to its primary.
    """
    members = [primary, *companions]
    counter = 0
    while True:
        stem = f"{primary.stem}_{counter}" if counter else primary.stem
        dests = {member: target_dir / f"{stem}{member.suffix}" for member in members}
        taken = [dest for dest in dests.values() if names.is_taken(dest.name)]
        if not taken:
            return {member: (dest, action) for member, dest in dests.items()}

        if not any(names.is_reserved(dest.name) for dest in taken):
            target = dests[primary]
            if _already_there(primary, target) or (
                duplicate_policy is DuplicatePolicy.SKIP and _is_duplicate_file(primary, target)
            ):
                return _join_existing(dests, names, action)
            if duplicate_policy is DuplicatePolicy.REPLACE and all(d.exists() for d in taken):
                return {member: (dest, action) for member, dest in dests.items()}
        counter += 1


def _join_existing(
    dests: dict[Path, Path], names: FolderNames, action: FileAction
) -> dict[Path, tuple[Path, FileAction]]:
    """The primary is already at its destination: skip it, and place only what is missing."""
    resolved: dict[Path, tuple[Path, FileAction]] = {}
    for member, dest in dests.items():
        candidate = dest
        counter = 0
        while names.is_taken(candidate.name):
            if _already_there(member, candidate) or _is_duplicate_file(member, candidate):
                resolved[member] = (candidate, "skip")
                break
            counter += 1
            candidate = dest.with_name(f"{dest.stem}_{counter}{dest.suffix}")
        else:
            resolved[member] = (candidate, action)
    return resolved


def _is_duplicate_file(source: Path, dest: Path) -> bool:
    """Whether two files have identical content, compared byte for byte.

    "Skip" tells the user the photo is already safe at the destination, so nothing less than a
    full comparison will do. It stops at the first difference, so only true duplicates cost a
    complete read.
    """
    try:
        if source.stat().st_size != dest.stat().st_size:
            return False
        return filecmp.cmp(source, dest, shallow=False)
    except OSError:
        return False
