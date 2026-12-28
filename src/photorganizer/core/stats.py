"""Library dashboard & health report (prompt 07).

Answers "what's in my library and is it healthy?": counts and sizes by year/month and by
type, plus health signals — low-confidence dates, files outside the ``YEAR/MM/`` structure,
an estimated duplicate count, and index/verify freshness. This generalizes the legacy
``print_statistics``/``compare_folders.sh`` into one typed, testable report shared by the
CLI (``photorganizer stats``) and the GUI Dashboard view.

:func:`generate_report` is pure computation — no Qt/Typer/``print`` — and prefers prompt 01's
content index when present (all in-memory once the index and a cheap directory stat-walk are
read: no re-hashing, no re-reading EXIF). Without an index it falls back to a live scan via
``core/scan.py`` + ``core/dates.py``, which is slower (one EXIF/exiftool read per file) and
therefore reports progress and honors cooperative cancellation.

Exporting a report to disk (:func:`write_json_report`, :func:`write_markdown_report`) is a
separate, explicit step from computing it — this module never writes anything unless a caller
calls one of those two functions.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from photorganizer.core import index as index_module
from photorganizer.core import templates, trash
from photorganizer.core.dates import resolve_taken_date
from photorganizer.core.index import CancellableToken, IndexDB, IndexEntry
from photorganizer.core.scan import find_unsupported, scan_to_list
from photorganizer.events import NULL_REPORTER, ProgressReporter
from photorganizer.models import DateSource, MediaKind, OperationResult

logger = logging.getLogger(__name__)

#: Files older than this (by capture year) are treated as bad EXIF, not real history.
_MIN_SANE_YEAR = 1990
#: Default cap on example paths shown per health finding (the full count is never capped).
_DEFAULT_EXAMPLE_LIMIT = 20
#: Default "not verified in N days" window for the storage-health section.
_DEFAULT_STALE_VERIFY_DAYS = 90
#: Report format version, bumped only on a breaking JSON export shape change.
_REPORT_VERSION = 1

ReportSource = Literal["index", "scan"]


class _NullToken:
    """A token that never cancels — the default when a caller doesn't care."""

    def is_cancelled(self) -> bool:
        return False


_NULL_TOKEN: CancellableToken = _NullToken()


# --- Report models -------------------------------------------------------------------


@dataclass(slots=True)
class KindCount:
    """Inventory rolled up by :class:`~photorganizer.models.MediaKind`."""

    kind: str
    count: int = 0
    bytes: int = 0


@dataclass(slots=True)
class SuffixCount:
    """Inventory rolled up by file suffix (e.g. ``.jpg``)."""

    suffix: str
    count: int = 0
    bytes: int = 0


@dataclass(slots=True)
class MonthCount:
    """One month's file count/bytes within a :class:`YearCount`.

    Present for every month 1-12 of a spanned year even when empty, so a chart renders a
    zero-height gap rather than skipping the month entirely.
    """

    month: int
    count: int = 0
    bytes: int = 0


@dataclass(slots=True)
class YearCount:
    """One calendar year's totals, with a fixed 12-entry month breakdown."""

    year: int
    count: int = 0
    bytes: int = 0
    months: list[MonthCount] = field(default_factory=list)


@dataclass(slots=True)
class Inventory:
    """What the library contains: totals, breakdowns, and the capture-date range.

    ``by_year``/``oldest_taken``/``newest_taken`` only ever reflect files with a resolved,
    plausible capture date (see :data:`_MIN_SANE_YEAR`) — files with a suspicious or
    unresolved date still count toward ``total_files``/``total_bytes``/``by_kind``/
    ``by_suffix``, they just don't skew the timeline (see :class:`DateHealth` instead).
    """

    total_files: int = 0
    total_bytes: int = 0
    by_kind: list[KindCount] = field(default_factory=list)
    by_suffix: list[SuffixCount] = field(default_factory=list)
    by_year: list[YearCount] = field(default_factory=list)
    oldest_taken: datetime | None = None
    newest_taken: datetime | None = None


@dataclass(slots=True)
class StructureHealth:
    """Files that don't belong where they are."""

    #: Files whose actual folder isn't the one the folder template gives their capture date.
    misplaced_count: int = 0
    misplaced_bytes: int = 0
    misplaced_examples: list[str] = field(default_factory=list)
    #: Files present in the tree (outside ``.photorganizer/``) with an unsupported suffix.
    foreign_count: int = 0
    foreign_bytes: int = 0
    foreign_examples: list[str] = field(default_factory=list)


@dataclass(slots=True)
class DateHealth:
    """How trustworthy the library's capture dates are."""

    #: Count of resolved files per :data:`~photorganizer.models.DateSource`.
    by_source: dict[str, int] = field(default_factory=dict)
    #: ``filesystem``/``now`` sourced dates — the file's real capture date is a guess.
    low_confidence_count: int = 0
    low_confidence_examples: list[str] = field(default_factory=list)
    #: Resolved dates before :data:`_MIN_SANE_YEAR` or in the future — almost certainly bad
    #: EXIF, excluded from the inventory timeline rather than silently skewing it.
    suspicious_count: int = 0
    suspicious_examples: list[str] = field(default_factory=list)
    #: Index rows with no cached date yet (pre-migration rows not yet touched by an
    #: ``index update``) — excluded from every date-based aggregation above.
    unresolved_count: int = 0


@dataclass(slots=True)
class StorageHealth:
    """Index/verify freshness and trash usage — meaningless without an index."""

    index_present: bool = False
    last_index_update: datetime | None = None
    last_verify: datetime | None = None
    never_verified_count: int = 0
    stale_verify_count: int = 0
    stale_verify_days: int = _DEFAULT_STALE_VERIFY_DAYS
    #: Files added, changed, or removed since the index was last updated.
    pending_files: int = 0
    #: ``True`` iff ``pending_files > 0`` — i.e. these stats may already be stale.
    index_stale: bool = False
    trash_operation_count: int = 0
    trash_bytes: int = 0


@dataclass(slots=True)
class DuplicateEstimate:
    """Exact-hash duplicate groups found by grouping the index's digests — never re-hashes.

    ``available`` is ``False`` (with ``note`` explaining why) when there is no index to group
    over; the dashboard is never allowed to force a full hash pass just to populate this.
    """

    available: bool = False
    group_count: int = 0
    duplicate_file_count: int = 0
    reclaimable_bytes: int = 0
    note: str | None = None


@dataclass(slots=True)
class LibraryReport:
    """The full, typed library health report."""

    root: str
    generated_at: datetime
    source: ReportSource
    inventory: Inventory
    structure: StructureHealth
    dates: DateHealth
    storage: StorageHealth
    duplicates: DuplicateEstimate
    #: Files that could not be read/dated during a live scan (always 0 on the index path).
    scan_failures: int = 0
    #: ``False`` if a live scan was cancelled partway through — the report reflects only
    #: what was gathered before cancellation.
    complete: bool = True


# --- Internal per-file record --------------------------------------------------------


@dataclass(slots=True)
class _Entry:
    relative_path: str
    size: int
    kind: MediaKind
    taken: datetime | None
    source: DateSource | None


def _is_suspicious(taken: datetime) -> bool:
    return taken.year < _MIN_SANE_YEAR or taken > datetime.now()


# --- Gathering: index path -------------------------------------------------------------


def _dated_from_index(entries: list[IndexEntry]) -> tuple[list[_Entry], int]:
    """Build :class:`_Entry` records straight from cached index data. Touches no files."""
    out: list[_Entry] = []
    unresolved = 0
    for e in entries:
        kind = MediaKind.from_suffix(PurePosixPath(e.relative_path).suffix)
        if kind is None:
            continue
        if e.taken_at is None or e.date_source is None:
            unresolved += 1
            out.append(_Entry(e.relative_path, e.size, kind, None, None))
            continue
        out.append(_Entry(e.relative_path, e.size, kind, e.taken_at, e.date_source))
    return out, unresolved


# --- Gathering: live-scan fallback (no index) -------------------------------------------


def _dated_from_scan(
    root: Path, progress: ProgressReporter, token: CancellableToken
) -> tuple[list[_Entry], int, bool]:
    """Build :class:`_Entry` records by scanning disk and resolving each file's date.

    The slow path: one EXIF/exiftool read per file. Reports progress and stops early
    (returning ``complete=False``) if ``token`` is cancelled.
    """
    media = scan_to_list(root)
    progress.on_start(len(media), sum(m.size for m in media))
    out: list[_Entry] = []
    failures = 0
    complete = True
    for m in media:
        if token.is_cancelled():
            complete = False
            break
        rel = m.path.relative_to(root).as_posix()
        try:
            date_result = resolve_taken_date(m.path)
        except Exception as exc:  # resolve_taken_date is documented not to raise; be defensive
            failures += 1
            logger.warning("Could not resolve date for %s: %s", m.path, exc)
            out.append(_Entry(rel, m.size, m.kind, None, None))
            progress.on_file(m.path, m.size)
            continue
        out.append(_Entry(rel, m.size, m.kind, date_result.taken, date_result.source))
        progress.on_file(m.path, m.size)
    return out, failures, complete


# --- Foreign files (always a live walk; cheap — stat only, no hashing/EXIF) -------------


def _scan_foreign_files(root: Path, example_limit: int) -> tuple[int, int, list[str]]:
    """Count/size files under ``root`` that aren't media (OS litter and app state excluded)."""
    count = 0
    total_bytes = 0
    examples: list[str] = []
    for path in find_unsupported(root):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            size = path.stat().st_size
        except OSError as exc:
            logger.debug("Skipping unreadable %s: %s", path, exc)
            continue
        count += 1
        total_bytes += size
        examples.append(path.relative_to(root).as_posix())
    examples.sort()
    return count, total_bytes, examples[:example_limit]


# --- Aggregation ------------------------------------------------------------------------


def _build_inventory(dated: list[_Entry]) -> Inventory:
    inv = Inventory(total_files=len(dated), total_bytes=sum(e.size for e in dated))

    kinds: dict[MediaKind, KindCount] = {}
    suffixes: dict[str, SuffixCount] = {}
    by_year_month: dict[int, dict[int, MonthCount]] = {}
    oldest: datetime | None = None
    newest: datetime | None = None

    for e in dated:
        kc = kinds.setdefault(e.kind, KindCount(kind=e.kind.value))
        kc.count += 1
        kc.bytes += e.size

        suffix = PurePosixPath(e.relative_path).suffix.lower()
        sc = suffixes.setdefault(suffix, SuffixCount(suffix=suffix))
        sc.count += 1
        sc.bytes += e.size

        if e.taken is None or _is_suspicious(e.taken):
            continue
        if oldest is None or e.taken < oldest:
            oldest = e.taken
        if newest is None or e.taken > newest:
            newest = e.taken
        year_months = by_year_month.setdefault(e.taken.year, {})
        mc = year_months.setdefault(e.taken.month, MonthCount(month=e.taken.month))
        mc.count += 1
        mc.bytes += e.size

    inv.by_kind = sorted(kinds.values(), key=lambda k: k.kind)
    inv.by_suffix = sorted(suffixes.values(), key=lambda s: s.suffix)
    for year in sorted(by_year_month):
        months_by_num = by_year_month[year]
        month_list = [months_by_num.get(m, MonthCount(month=m)) for m in range(1, 13)]
        inv.by_year.append(
            YearCount(
                year=year,
                count=sum(mc.count for mc in month_list),
                bytes=sum(mc.bytes for mc in month_list),
                months=month_list,
            )
        )
    inv.oldest_taken = oldest
    inv.newest_taken = newest
    return inv


def _build_structure_health(
    dated: list[_Entry],
    foreign: tuple[int, int, list[str]],
    example_limit: int,
    template: str,
) -> StructureHealth:
    foreign_count, foreign_bytes, foreign_examples = foreign
    sh = StructureHealth(
        foreign_count=foreign_count, foreign_bytes=foreign_bytes, foreign_examples=foreign_examples
    )
    examples: list[str] = []

    # A RAW, its JPG, and a Live Photo's video are filed together, under the kind of the first.
    kinds_of: dict[str, set[MediaKind]] = {}
    for e in dated:
        kinds_of.setdefault(e.relative_path.rpartition(".")[0], set()).add(e.kind)

    def expected_folders(e: _Entry) -> set[str]:
        assert e.taken is not None
        kinds = kinds_of[e.relative_path.rpartition(".")[0]]
        return {templates.render_template(template, e.taken, kind).as_posix() for kind in kinds}

    for e in dated:
        if e.taken is None or _is_suspicious(e.taken):
            continue  # can't judge placement against a date we don't trust
        actual = PurePosixPath(e.relative_path).parent.as_posix()
        expected = expected_folders(e)
        if actual not in expected and not any(
            templates.kept_folder(PurePosixPath(actual), PurePosixPath(folder))
            for folder in expected
        ):
            sh.misplaced_count += 1
            sh.misplaced_bytes += e.size
            examples.append(e.relative_path)
    examples.sort()
    sh.misplaced_examples = examples[:example_limit]
    return sh


def _build_date_health(dated: list[_Entry], unresolved: int, example_limit: int) -> DateHealth:
    dh = DateHealth(unresolved_count=unresolved)
    low_examples: list[str] = []
    suspicious_examples: list[str] = []
    for e in dated:
        if e.taken is None or e.source is None:
            continue
        dh.by_source[e.source] = dh.by_source.get(e.source, 0) + 1
        if e.source in ("filesystem", "now"):
            dh.low_confidence_count += 1
            low_examples.append(e.relative_path)
        if _is_suspicious(e.taken):
            dh.suspicious_count += 1
            suspicious_examples.append(e.relative_path)
    low_examples.sort()
    suspicious_examples.sort()
    dh.low_confidence_examples = low_examples[:example_limit]
    dh.suspicious_examples = suspicious_examples[:example_limit]
    return dh


def _build_storage_health(
    root: Path,
    idx_status: index_module.IndexStatus,
    has_index: bool,
    entries: list[IndexEntry] | None,
    stale_verify_days: int,
) -> StorageHealth:
    sh = StorageHealth(
        index_present=has_index,
        last_index_update=idx_status.last_update,
        last_verify=idx_status.last_verify,
        stale_verify_days=stale_verify_days,
        pending_files=(
            idx_status.pending_new + idx_status.pending_changed + idx_status.missing_files
        ),
    )
    sh.index_stale = sh.pending_files > 0

    if entries:
        cutoff = datetime.now(UTC) - timedelta(days=stale_verify_days)
        for e in entries:
            if e.verified_at is None:
                sh.never_verified_count += 1
            elif e.verified_at < cutoff:
                sh.stale_verify_count += 1

    sh.trash_operation_count = len(trash.list_operations(root))
    sh.trash_bytes = trash.trash_size(root)
    return sh


def _build_duplicate_estimate(entries: list[IndexEntry] | None) -> DuplicateEstimate:
    if entries is None:
        return DuplicateEstimate(
            available=False,
            note=(
                "No content index for this library — run 'photorganizer index update' to "
                "enable a free duplicate estimate."
            ),
        )
    by_digest: dict[bytes, list[IndexEntry]] = {}
    for e in entries:
        by_digest.setdefault(e.digest, []).append(e)

    group_count = 0
    duplicate_file_count = 0
    reclaimable_bytes = 0
    for group in by_digest.values():
        if len(group) < 2:
            continue
        group_count += 1
        duplicate_file_count += len(group) - 1
        reclaimable_bytes += (len(group) - 1) * group[0].size

    return DuplicateEstimate(
        available=True,
        group_count=group_count,
        duplicate_file_count=duplicate_file_count,
        reclaimable_bytes=reclaimable_bytes,
    )


# --- Public API ---------------------------------------------------------------------


def generate_report(
    root: Path,
    *,
    stale_verify_days: int = _DEFAULT_STALE_VERIFY_DAYS,
    example_limit: int = _DEFAULT_EXAMPLE_LIMIT,
    template: str = templates.DEFAULT_TEMPLATE,
    progress: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> LibraryReport:
    """Compute a full :class:`LibraryReport` for the library rooted at ``root``.

    Uses the content index (instant: cached hashes/dates plus one cheap stat-walk) when
    present; otherwise falls back to a live scan that resolves each file's date on the fly
    (slower — reports progress and honors ``is_cancelled``). Files count as misplaced if they are
    not in the folder ``template`` gives them, nor somewhere they were put on purpose (see
    :func:`~photorganizer.core.templates.kept_folder`). Never writes anything.
    """
    templates.validate_template(template)
    token = is_cancelled if is_cancelled is not None else _NULL_TOKEN
    idx_status = index_module.status(root)
    has_index = index_module.index_exists(root)

    entries: list[IndexEntry] | None = None
    scan_failures = 0
    complete = True

    if has_index:
        source: ReportSource = "index"
        with IndexDB(root) as db:
            # The index covers every file so that sync can; this report is about photos.
            entries = [
                e
                for e in db.get_all_entries()
                if MediaKind.from_suffix(PurePosixPath(e.relative_path).suffix) is not None
            ]
        dated, unresolved = _dated_from_index(entries)
        progress.on_start(len(dated), sum(e.size for e in dated))
        for e in dated:
            progress.on_file(root / e.relative_path, e.size)
    else:
        source = "scan"
        dated, scan_failures, complete = _dated_from_scan(root, progress, token)
        unresolved = 0

    foreign = _scan_foreign_files(root, example_limit)

    inventory = _build_inventory(dated)
    structure = _build_structure_health(dated, foreign, example_limit, template)
    dates_health = _build_date_health(dated, unresolved, example_limit)
    storage = _build_storage_health(root, idx_status, has_index, entries, stale_verify_days)
    duplicates = _build_duplicate_estimate(entries)

    report = LibraryReport(
        root=str(root),
        generated_at=datetime.now(UTC),
        source=source,
        inventory=inventory,
        structure=structure,
        dates=dates_health,
        storage=storage,
        duplicates=duplicates,
        scan_failures=scan_failures,
        complete=complete,
    )
    progress.on_done(OperationResult(processed=inventory.total_files, failed=scan_failures))
    return report


# --- JSON (de)serialization -------------------------------------------------------------


def _dt_to_str(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _dt_from_str(value: Any) -> datetime | None:
    return datetime.fromisoformat(str(value)) if value else None


def report_to_dict(report: LibraryReport) -> dict[str, Any]:
    """Serialize ``report`` to a plain, JSON-ready dict (see :func:`report_from_dict`)."""
    inv = report.inventory
    return {
        "report_version": _REPORT_VERSION,
        "root": report.root,
        "generated_at": report.generated_at.isoformat(),
        "source": report.source,
        "complete": report.complete,
        "scan_failures": report.scan_failures,
        "inventory": {
            "total_files": inv.total_files,
            "total_bytes": inv.total_bytes,
            "by_kind": [{"kind": k.kind, "count": k.count, "bytes": k.bytes} for k in inv.by_kind],
            "by_suffix": [
                {"suffix": s.suffix, "count": s.count, "bytes": s.bytes} for s in inv.by_suffix
            ],
            "by_year": [
                {
                    "year": y.year,
                    "count": y.count,
                    "bytes": y.bytes,
                    "months": [
                        {"month": m.month, "count": m.count, "bytes": m.bytes} for m in y.months
                    ],
                }
                for y in inv.by_year
            ],
            "oldest_taken": _dt_to_str(inv.oldest_taken),
            "newest_taken": _dt_to_str(inv.newest_taken),
        },
        "structure": {
            "misplaced_count": report.structure.misplaced_count,
            "misplaced_bytes": report.structure.misplaced_bytes,
            "misplaced_examples": list(report.structure.misplaced_examples),
            "foreign_count": report.structure.foreign_count,
            "foreign_bytes": report.structure.foreign_bytes,
            "foreign_examples": list(report.structure.foreign_examples),
        },
        "dates": {
            "by_source": dict(report.dates.by_source),
            "low_confidence_count": report.dates.low_confidence_count,
            "low_confidence_examples": list(report.dates.low_confidence_examples),
            "suspicious_count": report.dates.suspicious_count,
            "suspicious_examples": list(report.dates.suspicious_examples),
            "unresolved_count": report.dates.unresolved_count,
        },
        "storage": {
            "index_present": report.storage.index_present,
            "last_index_update": _dt_to_str(report.storage.last_index_update),
            "last_verify": _dt_to_str(report.storage.last_verify),
            "never_verified_count": report.storage.never_verified_count,
            "stale_verify_count": report.storage.stale_verify_count,
            "stale_verify_days": report.storage.stale_verify_days,
            "pending_files": report.storage.pending_files,
            "index_stale": report.storage.index_stale,
            "trash_operation_count": report.storage.trash_operation_count,
            "trash_bytes": report.storage.trash_bytes,
        },
        "duplicates": {
            "available": report.duplicates.available,
            "group_count": report.duplicates.group_count,
            "duplicate_file_count": report.duplicates.duplicate_file_count,
            "reclaimable_bytes": report.duplicates.reclaimable_bytes,
            "note": report.duplicates.note,
        },
    }


def report_from_dict(data: dict[str, Any]) -> LibraryReport:
    """Reconstruct a :class:`LibraryReport` from :func:`report_to_dict`'s output.

    ``report_from_dict(report_to_dict(r)) == r`` for any report ``r`` — the round trip the
    dashboard's "Export" and a later "load report" both rely on.
    """
    inv_d = data["inventory"]
    inventory = Inventory(
        total_files=inv_d["total_files"],
        total_bytes=inv_d["total_bytes"],
        by_kind=[KindCount(**k) for k in inv_d["by_kind"]],
        by_suffix=[SuffixCount(**s) for s in inv_d["by_suffix"]],
        by_year=[
            YearCount(
                year=y["year"],
                count=y["count"],
                bytes=y["bytes"],
                months=[MonthCount(**m) for m in y["months"]],
            )
            for y in inv_d["by_year"]
        ],
        oldest_taken=_dt_from_str(inv_d.get("oldest_taken")),
        newest_taken=_dt_from_str(inv_d.get("newest_taken")),
    )

    struct_d = data["structure"]
    structure = StructureHealth(
        misplaced_count=struct_d["misplaced_count"],
        misplaced_bytes=struct_d["misplaced_bytes"],
        misplaced_examples=list(struct_d["misplaced_examples"]),
        foreign_count=struct_d["foreign_count"],
        foreign_bytes=struct_d["foreign_bytes"],
        foreign_examples=list(struct_d["foreign_examples"]),
    )

    dates_d = data["dates"]
    dates_health = DateHealth(
        by_source=dict(dates_d["by_source"]),
        low_confidence_count=dates_d["low_confidence_count"],
        low_confidence_examples=list(dates_d["low_confidence_examples"]),
        suspicious_count=dates_d["suspicious_count"],
        suspicious_examples=list(dates_d["suspicious_examples"]),
        unresolved_count=dates_d["unresolved_count"],
    )

    storage_d = data["storage"]
    storage = StorageHealth(
        index_present=storage_d["index_present"],
        last_index_update=_dt_from_str(storage_d.get("last_index_update")),
        last_verify=_dt_from_str(storage_d.get("last_verify")),
        never_verified_count=storage_d["never_verified_count"],
        stale_verify_count=storage_d["stale_verify_count"],
        stale_verify_days=storage_d["stale_verify_days"],
        pending_files=storage_d["pending_files"],
        index_stale=storage_d["index_stale"],
        trash_operation_count=storage_d["trash_operation_count"],
        trash_bytes=storage_d["trash_bytes"],
    )

    dup_d = data["duplicates"]
    duplicates = DuplicateEstimate(
        available=dup_d["available"],
        group_count=dup_d["group_count"],
        duplicate_file_count=dup_d["duplicate_file_count"],
        reclaimable_bytes=dup_d["reclaimable_bytes"],
        note=dup_d.get("note"),
    )

    return LibraryReport(
        root=data["root"],
        generated_at=datetime.fromisoformat(data["generated_at"]),
        source=data["source"],
        inventory=inventory,
        structure=structure,
        dates=dates_health,
        storage=storage,
        duplicates=duplicates,
        scan_failures=data.get("scan_failures", 0),
        complete=data.get("complete", True),
    )


def write_json_report(report: LibraryReport, path: Path) -> None:
    """Write ``report`` as machine-readable JSON to ``path``. The only I/O this module does."""
    import json

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report_to_dict(report), indent=2), encoding="utf-8")


def _fmt_dt(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S") if value is not None else "never"


def render_markdown(report: LibraryReport) -> str:
    """Render ``report`` as a human-readable Markdown document."""
    import humanize

    inv = report.inventory
    lines: list[str] = [
        f"# Library report — {report.root}",
        "",
        f"Generated {report.generated_at.strftime('%Y-%m-%d %H:%M:%S UTC')} "
        f"from **{'content index' if report.source == 'index' else 'live scan'}**"
        f"{'' if report.complete else ' (incomplete — scan was cancelled)'}.",
        "",
        "## Inventory",
        "",
        f"- **{inv.total_files:,}** files, **{humanize.naturalsize(inv.total_bytes)}**",
    ]
    if inv.oldest_taken and inv.newest_taken:
        lines.append(
            f"- Date range: {inv.oldest_taken.strftime('%Y-%m-%d')} -> "
            f"{inv.newest_taken.strftime('%Y-%m-%d')}"
        )
    if inv.by_kind:
        lines.append("")
        lines.append("| Kind | Files | Size |")
        lines.append("|---|---:|---:|")
        for k in inv.by_kind:
            lines.append(f"| {k.kind} | {k.count:,} | {humanize.naturalsize(k.bytes)} |")
    if inv.by_year:
        lines.append("")
        lines.append("| Year | Files | Size |")
        lines.append("|---|---:|---:|")
        for y in inv.by_year:
            lines.append(f"| {y.year} | {y.count:,} | {humanize.naturalsize(y.bytes)} |")

    lines += ["", "## Structure health", ""]
    lines.append(
        f"- **{report.structure.misplaced_count:,}** file(s) not in the folder for their date "
        f"({humanize.naturalsize(report.structure.misplaced_bytes)})"
    )
    lines.append(
        f"- **{report.structure.foreign_count:,}** unsupported/foreign file(s) in the tree "
        f"({humanize.naturalsize(report.structure.foreign_bytes)})"
    )

    lines += ["", "## Date health", ""]
    for src, count in sorted(report.dates.by_source.items()):
        lines.append(f"- {src}: {count:,}")
    lines.append(f"- Low-confidence dates: **{report.dates.low_confidence_count:,}**")
    lines.append(f"- Suspicious dates (pre-1990 or future): **{report.dates.suspicious_count:,}**")
    if report.dates.unresolved_count:
        lines.append(
            f"- No cached date yet (needs `index update`): {report.dates.unresolved_count:,}"
        )

    lines += ["", "## Storage health", ""]
    if report.storage.index_present:
        lines.append(f"- Last index update: {_fmt_dt(report.storage.last_index_update)}")
        lines.append(f"- Last verify: {_fmt_dt(report.storage.last_verify)}")
        lines.append(f"- Never verified: {report.storage.never_verified_count:,}")
        lines.append(
            f"- Not verified in {report.storage.stale_verify_days} day(s): "
            f"{report.storage.stale_verify_count:,}"
        )
        if report.storage.index_stale:
            lines.append(
                f"- ⚠ Index is stale — {report.storage.pending_files:,} file(s) pending; "
                "run `photorganizer index update`."
            )
    else:
        lines.append("- No content index for this library.")
    lines.append(
        f"- Trash: {report.storage.trash_operation_count:,} operation(s), "
        f"{humanize.naturalsize(report.storage.trash_bytes)}"
    )

    lines += ["", "## Duplicate estimate", ""]
    if report.duplicates.available:
        lines.append(
            f"- **{report.duplicates.group_count:,}** group(s), "
            f"**{report.duplicates.duplicate_file_count:,}** duplicate file(s), "
            f"**{humanize.naturalsize(report.duplicates.reclaimable_bytes)}** reclaimable"
        )
    else:
        lines.append(f"- {report.duplicates.note}")

    return "\n".join(lines) + "\n"


def write_markdown_report(report: LibraryReport, path: Path) -> None:
    """Write ``report`` as human-readable Markdown to ``path``. The only I/O this module does."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_markdown(report), encoding="utf-8")
