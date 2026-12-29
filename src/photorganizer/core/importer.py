"""Import wizard: pull new media from a phone/camera/SD card into the library.

Aggregation is the point: the same SD card or phone folder gets pointed at the app
over and over as it fills up, and the killer feature is that re-importing costs
nothing — content already in the library (byte-wise, regardless of filename) is
recognized and skipped. Follows the project's plan/execute split:

* :func:`plan_import` is pure — it hashes the source (the unavoidable cost of the
  "already imported" guarantee), classifies every file, and resolves a destination for
  each via :func:`~photorganizer.core.organizer.resolve_destination_group`. It never touches
  the library.
* :func:`execute_import` is the only function that writes files. **Copy only, never
  move** — the source is left bit-identical. Each copy lands via a temp file that is
  re-hashed against the source digest before an atomic rename, retried once on verification
  failure (a flaky card reader), then recorded as failed. The library's content index is
  updated as files land so a following import or sync does not re-hash them.

People wipe the card afterwards, so what was *not* copied matters as much as what was:
:attr:`ImportPlan.left_behind` lists every file that is unreadable or of a type the app doesn't
handle, and :func:`is_source_fully_imported` is the only basis for telling anyone that
formatting the source is safe.
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal, TypeAlias

from photorganizer.core import history, index, templates
from photorganizer.core.busy import one_at_a_time
from photorganizer.core.dates import resolve_taken_date
from photorganizer.core.fileops import (
    DestinationExistsError,
    LandedFiles,
    VerifyFailedError,
    check_free_space,
    copy_verified,
)
from photorganizer.core.index import CancellableToken
from photorganizer.core.organizer import (
    FolderNames,
    find_sidecars,
    group_media_by_companions,
    resolve_destination_group,
)
from photorganizer.core.scan import describe_types, find_unsupported, scan_to_list
from photorganizer.core.trash import TrashSession
from photorganizer.events import NULL_REPORTER, ProgressReporter, log_and_report
from photorganizer.models import (
    DateSource,
    DuplicatePolicy,
    MediaFile,
    MediaKind,
    OperationResult,
)

logger = logging.getLogger(__name__)

#: Suffix for in-flight copies; never valid library content.
_TMP_SUFFIX: Final = ".pimport-tmp"

#: Total attempts (initial + retries) for a single file's copy+verify.
_MAX_ATTEMPTS: Final = 2

ImportClassification = Literal["new", "already_imported", "duplicate_in_source"]


class ImportOverlapError(ValueError):
    """Raised when the source and library paths are the same or nested."""


# --- Plan models -----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ImportPlanItem:
    """One source file's classification and (prospective) destination.

    ``dest`` is where a ``"new"`` file will go. For the others it is where the library has that
    content already, or will after this import; they are not copied by :func:`execute_import`.
    ``digest`` is the source's content hash when computed during planning (exact mode); ``None``
    in fast mode, where :func:`execute_import` hashes the source just before copying it.
    """

    source: Path
    dest: Path
    taken: datetime
    date_source: DateSource
    classification: ImportClassification
    size: int
    digest: bytes | None


@dataclass(slots=True)
class ImportPlan:
    """The full result of :func:`plan_import`."""

    source: Path
    library: Path
    items: list[ImportPlanItem] = field(default_factory=list)
    #: Files and folders on the source that could not be read.
    scan_failures: list[Path] = field(default_factory=list)
    #: Files on the source that are not photos, videos, or a photo's sidecar.
    unsupported: list[Path] = field(default_factory=list)
    duplicate_policy: DuplicatePolicy = DuplicatePolicy.RENAME
    #: ``False`` in fast mode, where "already imported" is only a guess.
    exact: bool = True
    complete: bool = True

    @property
    def left_behind(self) -> list[Path]:
        """Everything on the source that this import will not copy and is not in the library."""
        return [*self.scan_failures, *self.unsupported]

    @property
    def counts(self) -> dict[ImportClassification, int]:
        result: dict[ImportClassification, int] = {
            "new": 0,
            "already_imported": 0,
            "duplicate_in_source": 0,
        }
        for item in self.items:
            result[item.classification] += 1
        return result

    @property
    def new_items(self) -> list[ImportPlanItem]:
        return [i for i in self.items if i.classification == "new"]

    @property
    def new_bytes(self) -> int:
        return sum(i.size for i in self.items if i.classification == "new")


# --- Report models ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FailedImport:
    source: Path
    error: str


@dataclass(slots=True)
class ImportResult:
    """Outcome of :func:`execute_import`."""

    imported: int = 0
    skipped_already_present: int = 0
    skipped_source_duplicate: int = 0
    failed: int = 0
    total_bytes: int = 0
    cancelled: bool = False
    duration_seconds: float = 0.0
    failed_files: list[FailedImport] = field(default_factory=list)
    #: Trash operation holding files replaced under :attr:`DuplicatePolicy.REPLACE`.
    operation_id: str | None = None

    @property
    def average_speed_bps(self) -> float:
        if self.duration_seconds <= 0:
            return 0.0
        return self.total_bytes / self.duration_seconds


def is_source_fully_imported(plan: ImportPlan, result: ImportResult) -> bool:
    """Whether everything on the source is verifiably in the library, so it may be wiped."""
    return (
        plan.exact
        and plan.complete
        and not plan.left_behind
        and not result.cancelled
        and result.failed == 0
        and result.imported == len(plan.new_items)
    )


# --- Planning ----------------------------------------------------------------------------


def _check_no_overlap(source: Path, library: Path) -> None:
    """Refuse to plan when the source and library paths are identical or nested."""
    src, lib = source.resolve(), library.resolve()
    if src == lib or src.is_relative_to(lib) or lib.is_relative_to(src):
        raise ImportOverlapError(
            f"Source ({source}) and library ({library}) overlap — choose a source "
            "outside the library."
        )


def plan_import(
    source: Path,
    library: Path,
    *,
    duplicate_policy: DuplicatePolicy = DuplicatePolicy.RENAME,
    exact: bool = True,
    template: str = templates.DEFAULT_TEMPLATE,
    pair_companions: bool = True,
    progress: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> ImportPlan:
    """Classify every supported file on ``source`` against the ``library`` index.

    New files go into the folder ``template`` gives them (see :mod:`photorganizer.core.templates`;
    invalid ones raise ``TemplateError``). ``.xmp``/``.aae`` sidecars follow the photo they
    belong to. With ``pair_companions`` (the default) so do the parts of one shot, a RAW and its
    JPG or a Live Photo and its video: they share a folder and a name, even when that name has
    to change. Camera counters wrap around, so a JPG left alone under its old name could end up
    next to a different photo's RAW and pass for its copy.

    ``exact`` (the default) hashes every source file — the only way to guarantee that
    re-importing the same card, or a phone folder that still holds last year's photos,
    imports nothing twice. This is the slow phase; progress is reported honestly
    against total bytes. Passing ``exact=False`` uses a much cheaper size+filename
    heuristic instead: it weakens the "already imported" guarantee (different content
    with the same size and name reads as a duplicate; renamed-but-identical content
    reads as new) and should only be offered as an explicit, documented opt-out.

    Never writes to ``library`` besides refreshing its content index (the same
    up-to-date-index precondition :func:`~photorganizer.core.sync.compare` uses).
    """
    _check_no_overlap(source, library)
    templates.validate_template(template)
    token = is_cancelled if is_cancelled is not None else index._null_token

    log_and_report(logger, progress, logging.INFO, f"Refreshing library index: {library}")
    result = ImportPlan(
        source=source, library=library, duplicate_policy=duplicate_policy, exact=exact
    )
    known = _KnownContent.load(library, exact=exact, progress=progress, token=token)

    def on_scan_error(exc: OSError) -> None:
        result.scan_failures.append(Path(exc.filename) if exc.filename else source)
        log_and_report(logger, progress, logging.WARNING, f"Could not read {exc.filename}: {exc}")

    media_files = scan_to_list(source, on_error=on_scan_error)
    folders: dict[Path, FolderNames] = {}
    sidecars_done: set[Path] = set()

    total_bytes = sum(m.size for m in media_files)
    log_and_report(
        logger,
        progress,
        logging.INFO,
        f"Scanning {len(media_files)} file(s) on {source} "
        f"({'exact hash' if exact else 'fast heuristic'} mode)",
    )
    progress.on_start(total_files=len(media_files), total_bytes=total_bytes if exact else 0)

    groups: list[list[MediaFile]] = [[m] for m in media_files]
    if pair_companions:
        by_path = {m.path: m for m in media_files}
        groups = [
            [by_path[p] for p in (primary.path, *companions) if p in by_path]
            for primary, companions in group_media_by_companions(media_files)
        ]

    for group in groups:
        digests: dict[Path, bytes | None] = {}
        for media in group:
            if token.is_cancelled():
                break
            try:
                digests[media.path] = index._hash_file(media.path, token) if exact else None
            except index._Cancelled:
                break
            except OSError as exc:
                result.scan_failures.append(media.path)
                log_and_report(
                    logger, progress, logging.WARNING, f"Could not read {media.path}: {exc}"
                )
                continue
            progress.on_file(media.path, media.size if exact else 0)
        if token.is_cancelled():
            result.complete = False
            break
        readable = [m for m in group if m.path in digests]
        if not readable:
            continue

        first = len(result.items)
        _plan_group(readable, digests, result, known, folders, template)
        for item in result.items[first:]:
            for sidecar in find_sidecars(item.source):
                if sidecar in sidecars_done:  # e.g. one .xmp for both the RAW and the JPG
                    continue
                sidecars_done.add(sidecar)
                key = _content_key(item.source, item.size, item.digest)
                planned = _plan_sidecar(sidecar, known.location(key), item, folders)
                if planned is None:
                    result.scan_failures.append(sidecar)
                else:
                    result.items.append(planned)

    result.unsupported = [p for p in find_unsupported(source) if p not in sidecars_done]
    if result.unsupported:
        log_and_report(
            logger,
            progress,
            logging.WARNING,
            f"{len(result.unsupported)} file(s) on the source are not photos or videos and "
            f"will NOT be imported: {describe_types(result.unsupported)}",
        )

    counts = result.counts
    log_and_report(
        logger,
        progress,
        logging.INFO,
        f"Plan: {counts['new']} new, {counts['already_imported']} already in library, "
        f"{counts['duplicate_in_source']} duplicate(s) on source",
    )
    progress.on_done(OperationResult(processed=len(result.items)))
    return result


#: What identifies a file's content: its digest, or ``(size, name)`` in fast mode.
_ContentKey: TypeAlias = bytes | tuple[int, str]


def _content_key(path: Path, size: int, digest: bytes | None) -> _ContentKey:
    return digest if digest is not None else (size, path.name.lower())


@dataclass(slots=True)
class _KnownContent:
    """Where each piece of content lives in the library, or will after this import."""

    in_library: dict[_ContentKey, Path]
    planned: dict[_ContentKey, Path] = field(default_factory=dict)

    @staticmethod
    def load(
        library: Path, *, exact: bool, progress: ProgressReporter, token: CancellableToken
    ) -> _KnownContent:
        """Refresh the library's index and read it.

        A library file that can't be read right now doesn't count as "already imported": the
        copy on the source may be the only good one left.
        """
        report = index.update(library, progress=progress, is_cancelled=token)
        lost = tuple(f"{folder}/" for folder in report.unreadable_dirs)
        with index.IndexDB(library) as db:
            entries = [
                e
                for e in db.get_all_entries()
                if e.relative_path not in report.failed_files
                and not e.relative_path.startswith(lost)
            ]
        found: dict[_ContentKey, Path] = {}
        for e in entries:
            path = library / e.relative_path
            found.setdefault(_content_key(path, e.size, e.digest if exact else None), path)
        return _KnownContent(found)

    def classify(self, key: _ContentKey) -> ImportClassification:
        if key in self.in_library:
            return "already_imported"
        return "duplicate_in_source" if key in self.planned else "new"

    def add(self, key: _ContentKey, dest: Path) -> None:
        self.planned[key] = dest

    def location(self, key: _ContentKey) -> Path:
        return self.in_library.get(key) or self.planned[key]


def _plan_group(
    group: list[MediaFile],
    digests: dict[Path, bytes | None],
    result: ImportPlan,
    known: _KnownContent,
    folders: dict[Path, FolderNames],
    template: str,
) -> None:
    """Classify the files of one shot (usually just one) and give the new ones a place."""
    date = resolve_taken_date(group[0].path)
    target_dir = result.library / templates.render_template(template, date.taken, group[0].kind)
    keys = {m.path: _content_key(m.path, m.size, digests[m.path]) for m in group}
    classes = {m.path: known.classify(keys[m.path]) for m in group}
    new = [m.path for m in group if classes[m.path] == "new"]
    present = [m.path for m in group if classes[m.path] != "new"]

    dests: dict[Path, Path] = {}
    if new and present:
        # Part of this shot is in the library already: put the rest next to it.
        anchor = known.location(keys[present[0]])
        names = _names_in(anchor.parent, folders)
        for path in new:
            dest = anchor.with_suffix(path.suffix)
            counter = 0
            while names.is_taken(dest.name):
                counter += 1
                dest = anchor.with_name(f"{anchor.stem}_{counter}{path.suffix}")
            names.reserve(dest.name)
            dests[path] = dest
    if not new or not present:
        # Not SKIP: its same-name shortcut would call a file "new" yet give it no new place.
        policy = result.duplicate_policy
        if policy is DuplicatePolicy.SKIP:
            policy = DuplicatePolicy.RENAME
        members = new or present
        names = _names_in(target_dir, folders)
        placed = resolve_destination_group(
            members[0], members[1:], target_dir, names, policy, "copy"
        )
        dests = {path: dest for path, (dest, _action) in placed.items()}
        for path in new:
            names.reserve(dests[path].name)

    for media in group:
        path = media.path
        # Two identical files can carry the same name with different suffixes.
        if classes[path] == "new" and known.classify(keys[path]) == "new":
            known.add(keys[path], dests[path])
        elif classes[path] == "new":
            classes[path] = known.classify(keys[path])
        result.items.append(
            ImportPlanItem(
                source=path,
                dest=dests[path] if classes[path] == "new" else known.location(keys[path]),
                taken=date.taken,
                date_source=date.source,
                classification=classes[path],
                size=media.size,
                digest=digests[path],
            )
        )


def _names_in(folder: Path, folders: dict[Path, FolderNames]) -> FolderNames:
    if folder not in folders:
        folders[folder] = FolderNames(folder)
    return folders[folder]


def _plan_sidecar(
    sidecar: Path, owner_dest: Path, owner: ImportPlanItem, folders: dict[Path, FolderNames]
) -> ImportPlanItem | None:
    """Place a sidecar next to its photo's copy in the library; ``None`` if it can't be read.

    Sidecars are matched by location, not by content alone: phones write byte-identical
    ``.aae`` files for many photos, and each photo needs its own.
    """
    try:
        size = sidecar.stat().st_size
        digest = index._hash_file(sidecar)
        names = _names_in(owner_dest.parent, folders)

        dest = owner_dest.with_suffix(sidecar.suffix)
        counter = 0
        classification: ImportClassification = "new"
        while names.is_taken(dest.name):
            if dest.is_file() and index._hash_file(dest) == digest:
                classification = "already_imported"
                break
            counter += 1
            dest = owner_dest.with_name(f"{owner_dest.stem}_{counter}{sidecar.suffix}")
    except OSError as exc:
        logger.warning("Could not read %s: %s", sidecar, exc)
        return None
    if classification == "new":
        names.reserve(dest.name)
    return ImportPlanItem(
        source=sidecar,
        dest=dest,
        taken=owner.taken,
        date_source=owner.date_source,
        classification=classification,
        size=size,
        digest=digest,
    )


# --- Execution ---------------------------------------------------------------------------


def _cleanup_stale_tmp(library: Path) -> int:
    """Remove leftover ``.pimport-tmp`` files from a previously interrupted import."""
    removed = 0
    for dirpath, _dirnames, filenames in os.walk(library):
        for name in filenames:
            if name.endswith(_TMP_SUFFIX):
                with contextlib.suppress(OSError):
                    (Path(dirpath) / name).unlink()
                    removed += 1
    return removed


def _copy_with_retry(
    item: ImportPlanItem, *, replaced: TrashSession, replace: bool, token: CancellableToken
) -> bytes:
    """Copy with one retry on failure — the flaky-card-reader case from the spec."""
    attempt = 1
    while True:
        try:
            return copy_verified(
                item.source,
                item.dest,
                tmp_suffix=_TMP_SUFFIX,
                expected_digest=item.digest,
                token=token,
                replace=replace,
                before_replace=replaced.send,
                sync_folder=replace,
            )
        except DestinationExistsError:
            raise
        except (OSError, VerifyFailedError) as exc:
            if attempt >= _MAX_ATTEMPTS:
                raise
            attempt += 1
            logger.warning(
                "Retrying %s after copy/verify failure (attempt %d/%d): %s",
                item.source.name,
                attempt,
                _MAX_ATTEMPTS,
                exc,
            )


@one_at_a_time("an import", "import_plan.library")
def execute_import(
    import_plan: ImportPlan,
    *,
    progress: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
    in_history: bool = True,
) -> ImportResult:
    """Copy every ``"new"`` item in ``import_plan`` into the library.

    The source is never modified: files are only ever read, never moved or deleted.
    Cancellation between (or during) files leaves both the source and the library
    valid — completed files are complete, the in-flight temp file is removed, and
    re-running plan + execute finishes the remainder. Files replaced under
    :attr:`DuplicatePolicy.REPLACE` go to the library's trash. Raises
    :class:`~photorganizer.core.fileops.InsufficientSpaceError` before copying anything if the
    new files don't fit. ``in_history=False`` is for a part of a longer job that writes its own
    line to the library's history.
    """
    token = is_cancelled if is_cancelled is not None else index._null_token
    result = ImportResult()
    start = time.time()

    removed = _cleanup_stale_tmp(import_plan.library)
    if removed:
        log_and_report(
            logger,
            progress,
            logging.INFO,
            f"Removed {removed} leftover temp file(s) from an interrupted import",
        )

    check_free_space(import_plan.library, import_plan.new_bytes)

    for item in import_plan.items:
        if item.classification == "already_imported":
            result.skipped_already_present += 1
        elif item.classification == "duplicate_in_source":
            result.skipped_source_duplicate += 1

    new_items = import_plan.new_items
    progress.on_start(total_files=len(new_items), total_bytes=import_plan.new_bytes)

    index._ensure_index_dir(import_plan.library)
    replace = import_plan.duplicate_policy is DuplicatePolicy.REPLACE
    with (
        index.IndexDB(import_plan.library) as db,
        LandedFiles(import_plan.library, db) as landed,
        TrashSession(import_plan.library, "import-replace") as replaced,
    ):
        for item in new_items:
            if token.is_cancelled():
                result.cancelled = True
                break
            try:
                digest = _copy_with_retry(item, replaced=replaced, replace=replace, token=token)
                dest_stat = item.dest.stat()
                now = datetime.now(UTC)
                is_media = MediaKind.from_suffix(item.dest.suffix) is not None
                landed.add(
                    index.IndexEntry(
                        relative_path=item.dest.relative_to(import_plan.library).as_posix(),
                        size=dest_stat.st_size,
                        mtime_ns=dest_stat.st_mtime_ns,
                        hash_algo=index._HASH_ALGORITHM,
                        digest=digest,
                        hashed_at=now,
                        verified_at=now,
                        taken_at=item.taken if is_media else None,
                        date_source=item.date_source if is_media else None,
                    )
                )
                result.imported += 1
                result.total_bytes += item.size
                progress.on_file(item.dest, item.size)
            except index._Cancelled:
                result.cancelled = True
                break
            except (OSError, VerifyFailedError) as exc:
                result.failed += 1
                result.failed_files.append(FailedImport(source=item.source, error=str(exc)))
                log_and_report(
                    logger,
                    progress,
                    logging.WARNING,
                    f"Import failed for {item.source.name}: {exc}",
                )
        result.operation_id = replaced.operation_id

    result.duration_seconds = time.time() - start
    if result.cancelled:
        log_and_report(
            logger,
            progress,
            logging.WARNING,
            "Import cancelled — completed files are intact; re-run to finish the remainder",
        )
    log_and_report(
        logger,
        progress,
        logging.INFO,
        f"Import done: {result.imported} imported, {result.skipped_already_present} "
        f"already present, {result.skipped_source_duplicate} source duplicate(s), "
        f"{result.failed} failed. Source not modified.",
    )
    if in_history and (result.imported or result.failed):
        text = f"{history.count(result.imported)} imported from {import_plan.source}."
        if result.failed:
            text += f" {history.count(result.failed)} failed."
        if result.cancelled:
            text += " Stopped before the end."
        history.note(text, import_plan.library, problem=result.failed > 0)
    progress.on_done(
        OperationResult(
            processed=result.imported,
            skipped=result.skipped_already_present + result.skipped_source_duplicate,
            failed=result.failed,
            total_bytes=result.total_bytes,
            duration_seconds=result.duration_seconds,
            failed_files=[f.source for f in result.failed_files],
            operation_id=result.operation_id,
            cancelled=result.cancelled,
        )
    )
    return result
