"""Import wizard: pull new media from a phone/camera/SD card into the library.

Aggregation is the point: the same SD card or phone folder gets pointed at the app
over and over as it fills up, and the killer feature is that re-importing costs
nothing — content already in the library (byte-wise, regardless of filename) is
recognized and skipped. Follows the project's plan/execute split:

* :func:`plan_import` is pure — it hashes the source (the unavoidable cost of the
  "already imported" guarantee), classifies every file, and resolves a destination for
  each via :func:`~photorganizer.core.organizer.resolve_destination`. It never touches
  the library.
* :func:`execute_import` is the only function that writes files. **Copy only, never
  move** — the source is left bit-identical so the owner can safely wipe the card
  after reviewing the result. Each copy lands via a temp file that is re-hashed against
  the source digest before an atomic rename, retried once on verification failure (a
  flaky card reader), then recorded as failed. The library's content index is updated
  as files land so a following import or sync does not re-hash them.
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal

from photorganizer.core import index
from photorganizer.core.dates import resolve_taken_date
from photorganizer.core.index import CancellableToken
from photorganizer.core.organizer import resolve_destination
from photorganizer.core.scan import scan_to_list
from photorganizer.events import NULL_REPORTER, ProgressReporter, log_and_report
from photorganizer.models import DateSource, DuplicatePolicy, OperationResult

logger = logging.getLogger(__name__)

#: Suffix for in-flight copies; never valid library content.
_TMP_SUFFIX: Final = ".pimport-tmp"

#: Total attempts (initial + retries) for a single file's copy+verify.
_MAX_ATTEMPTS: Final = 2

#: Rows written per index commit during execute — bounds work lost if killed mid-batch.
_BATCH_SIZE: Final = 100

ImportClassification = Literal["new", "already_imported", "duplicate_in_source"]


class ImportOverlapError(ValueError):
    """Raised when the source and library paths are the same or nested."""


class _VerifyFailed(Exception):
    """Copied bytes did not hash to the expected source digest."""


# --- Plan models -----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ImportPlanItem:
    """One source file's classification and (prospective) destination.

    ``dest``/``taken``/``date_source`` are resolved for every file, not just ``"new"``
    ones, so the GUI preview table can show where a skipped file would have landed.
    Only ``"new"`` items are actually copied by :func:`execute_import`. ``digest`` is
    the source's content hash when computed during planning (exact mode); ``None`` in
    fast mode, where :func:`execute_import` hashes the source just before copying it.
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
    scan_failures: list[Path] = field(default_factory=list)
    complete: bool = True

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

    @property
    def average_speed_bps(self) -> float:
        if self.duration_seconds <= 0:
            return 0.0
        return self.total_bytes / self.duration_seconds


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
    progress: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> ImportPlan:
    """Classify every supported file on ``source`` against the ``library`` index.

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
    token = is_cancelled if is_cancelled is not None else index._null_token

    log_and_report(logger, progress, logging.INFO, f"Refreshing library index: {library}")
    index.update(library, progress=progress, is_cancelled=token)

    with index.IndexDB(library) as db:
        entries = db.get_all_entries()
    digests_in_library = {e.digest for e in entries}
    keys_in_library = {(e.size, Path(e.relative_path).name.lower()) for e in entries}

    media_files = scan_to_list(source)
    result = ImportPlan(source=source, library=library)
    reserved: dict[Path, set[str]] = {}
    seen_digests: set[bytes] = set()
    seen_keys: set[tuple[int, str]] = set()

    total_bytes = sum(m.size for m in media_files)
    log_and_report(
        logger,
        progress,
        logging.INFO,
        f"Scanning {len(media_files)} file(s) on {source} "
        f"({'exact hash' if exact else 'fast heuristic'} mode)",
    )
    progress.on_start(total_files=len(media_files), total_bytes=total_bytes if exact else 0)

    for media in media_files:
        if token.is_cancelled():
            result.complete = False
            break

        classification: ImportClassification
        digest: bytes | None = None

        if exact:
            try:
                digest = index._hash_file(media.path, token)
            except index._Cancelled:
                result.complete = False
                break
            except OSError as exc:
                result.scan_failures.append(media.path)
                log_and_report(
                    logger, progress, logging.WARNING, f"Could not read {media.path}: {exc}"
                )
                continue

            if digest in digests_in_library:
                classification = "already_imported"
            elif digest in seen_digests:
                classification = "duplicate_in_source"
            else:
                classification = "new"
                seen_digests.add(digest)
            progress.on_file(media.path, media.size)
        else:
            key = (media.size, media.path.name.lower())
            if key in keys_in_library:
                classification = "already_imported"
            elif key in seen_keys:
                classification = "duplicate_in_source"
            else:
                classification = "new"
                seen_keys.add(key)
            progress.on_file(media.path, 0)

        date_result = resolve_taken_date(media.path)
        target_dir = library / str(date_result.taken.year) / f"{date_result.taken.month:02d}"
        claimed = reserved.setdefault(target_dir, set())
        dest, _action = resolve_destination(
            media.path, target_dir, claimed, duplicate_policy, "copy"
        )
        if classification == "new":
            claimed.add(dest.name)

        result.items.append(
            ImportPlanItem(
                source=media.path,
                dest=dest,
                taken=date_result.taken,
                date_source=date_result.source,
                classification=classification,
                size=media.size,
                digest=digest,
            )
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


def _fsync_dir(path: Path) -> None:
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _copy_verified_once(
    source: Path, dest: Path, expected_digest: bytes | None, token: CancellableToken
) -> bytes:
    """One copy attempt: temp file -> fsync -> re-hash -> verify -> atomic rename.

    Returns the verified digest. On any failure the temp file is removed and an
    existing destination is left untouched.
    """
    tmp = dest.with_name(dest.name + _TMP_SUFFIX)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        digest_expected = (
            expected_digest if expected_digest is not None else index._hash_file(source, token)
        )
        src_stat = source.stat()
        with source.open("rb") as fsrc, tmp.open("wb") as fdst:
            while True:
                if token.is_cancelled():
                    raise index._Cancelled()
                chunk = fsrc.read(index._CHUNK_SIZE)
                if not chunk:
                    break
                fdst.write(chunk)
            fdst.flush()
            os.fsync(fdst.fileno())

        actual = index._hash_file(tmp, token)
        if actual != digest_expected:
            raise _VerifyFailed(
                f"Verification failed for {source.name}: copied bytes do not match the "
                f"source checksum (flaky reader or the card changed mid-copy)."
            )

        # Preserve the source timestamp; best effort (FAT/exFAT truncates precision).
        with contextlib.suppress(OSError):
            os.utime(tmp, ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns))

        tmp.replace(dest)
        _fsync_dir(dest.parent)
        return actual
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _copy_verified(
    source: Path, dest: Path, expected_digest: bytes | None, token: CancellableToken
) -> bytes:
    """Copy with one retry on failure — the flaky-card-reader case from the spec."""
    last_exc: Exception | None = None
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            return _copy_verified_once(source, dest, expected_digest, token)
        except (OSError, _VerifyFailed) as exc:
            last_exc = exc
            if attempt < _MAX_ATTEMPTS:
                logger.warning(
                    "Retrying %s after copy/verify failure (attempt %d/%d): %s",
                    source.name,
                    attempt + 1,
                    _MAX_ATTEMPTS,
                    exc,
                )
    assert last_exc is not None
    raise last_exc


def execute_import(
    import_plan: ImportPlan,
    *,
    progress: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> ImportResult:
    """Copy every ``"new"`` item in ``import_plan`` into the library.

    The source is never modified: files are only ever read, never moved or deleted.
    Cancellation between (or during) files leaves both the source and the library
    valid — completed files are complete, the in-flight temp file is removed, and
    re-running plan + execute finishes the remainder.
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

    for item in import_plan.items:
        if item.classification == "already_imported":
            result.skipped_already_present += 1
        elif item.classification == "duplicate_in_source":
            result.skipped_source_duplicate += 1

    new_items = import_plan.new_items
    progress.on_start(total_files=len(new_items), total_bytes=import_plan.new_bytes)

    index._ensure_index_dir(import_plan.library)
    with index.IndexDB(import_plan.library) as db:
        batch = 0
        for item in new_items:
            if token.is_cancelled():
                result.cancelled = True
                break
            try:
                digest = _copy_verified(item.source, item.dest, item.digest, token)
                dest_stat = item.dest.stat()
                now = datetime.now(UTC)
                db.upsert(
                    index.IndexEntry(
                        relative_path=item.dest.relative_to(import_plan.library).as_posix(),
                        size=dest_stat.st_size,
                        mtime_ns=dest_stat.st_mtime_ns,
                        hash_algo=index._HASH_ALGORITHM,
                        digest=digest,
                        hashed_at=now,
                        verified_at=now,
                    )
                )
                result.imported += 1
                result.total_bytes += item.size
                progress.on_file(item.dest, item.size)
                batch += 1
                if batch >= _BATCH_SIZE:
                    db.commit()
                    batch = 0
            except index._Cancelled:
                result.cancelled = True
                break
            except (OSError, _VerifyFailed) as exc:
                result.failed += 1
                result.failed_files.append(FailedImport(source=item.source, error=str(exc)))
                log_and_report(
                    logger,
                    progress,
                    logging.WARNING,
                    f"Import failed for {item.source.name}: {exc}",
                )
        db.commit()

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
    progress.on_done(
        OperationResult(
            processed=result.imported,
            skipped=result.skipped_already_present + result.skipped_source_duplicate,
            failed=result.failed,
            total_bytes=result.total_bytes,
            duration_seconds=result.duration_seconds,
            failed_files=[f.source for f in result.failed_files],
        )
    )
    return result
