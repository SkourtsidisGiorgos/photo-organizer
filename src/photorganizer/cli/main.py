"""Typer command-line interface wrapping :mod:`photorganizer.core`.

Subcommands map 1:1 to core operations. Destructive commands default to dry-run / no-delete
and print a clear banner; pass the documented flag to actually modify files. Logging is
configured once here with a rich handler; the core itself never prints.
"""

from __future__ import annotations

import logging
import re
import sys
from datetime import timedelta
from enum import Enum
from pathlib import Path

import humanize
import typer
from rich.console import Console
from rich.table import Table

from photorganizer import __version__
from photorganizer.cli.progress import RichProgressReporter, log_result
from photorganizer.core import clean, convert, templates, trash
from photorganizer.core import stats as stats_core
from photorganizer.core.dedupe import Dedupe, GroupSelection, ReviewGroup, apply_review
from photorganizer.core.importer import (
    ImportOverlapError,
    ImportPlan,
    ImportResult,
    execute_import,
    plan_import,
)
from photorganizer.core.index import status, update, verify
from photorganizer.core.organizer import DiskSpaceError, Organizer
from photorganizer.core.sync import (
    DiffEntry,
    DiffStatus,
    LibraryDiff,
    Resolution,
    SyncAction,
    SyncMode,
    SyncPlan,
    SyncReport,
    compare,
    execute,
    plan,
)
from photorganizer.logging_setup import configure_logging
from photorganizer.models import DuplicatePolicy

app = typer.Typer(
    name="photorganizer",
    help="Organize, clean, and convert your photo collection.",
    no_args_is_help=True,
    add_completion=False,
)
console = Console()
logger = logging.getLogger("photorganizer.cli")


@app.callback()
def _root(
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Enable DEBUG logging."),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Only show warnings/errors."),
) -> None:
    """Configure logging once for every invocation.

    The terminal handler (rich) shows everything at the chosen level; the full raw trail is
    also persisted to the rotating log file.
    """
    level = logging.DEBUG if verbose else logging.WARNING if quiet else logging.INFO
    configure_logging(level=level, rich=True, file_logging=True)


def _require_dir(path: Path) -> None:
    if not path.exists() or not path.is_dir():
        raise typer.BadParameter(f"directory does not exist: {path}")


def _dry_run_banner(delete: bool) -> None:
    if not delete:
        console.print(
            "[yellow]DRY RUN[/] — nothing will be deleted. Pass [bold]--delete[/] to apply."
        )


def _print_undo_hint(root: Path, result: object) -> None:
    """After a delete run, print the trash operation id and the exact undo command."""
    from photorganizer.models import OperationResult

    assert isinstance(result, OperationResult)
    if result.operation_id:
        console.print(
            f"[green]Moved {result.processed} file(s) to trash[/] "
            f"(operation [bold]{result.operation_id}[/]). "
            f"Undo with: [bold]photorganizer undo {root} {result.operation_id}[/]"
        )


def _parse_duration(value: str) -> timedelta:
    """Parse a simple duration like ``30d``, ``12h``, or a bare integer (days)."""
    match = re.fullmatch(r"(\d+)([dhm]?)", value.strip())
    if not match:
        raise typer.BadParameter(f"Invalid duration {value!r}; expected e.g. '30d', '12h'")
    amount, unit = int(match.group(1)), match.group(2) or "d"
    if unit == "d":
        return timedelta(days=amount)
    if unit == "h":
        return timedelta(hours=amount)
    return timedelta(minutes=amount)


@app.command()
def version() -> None:
    """Print the installed version."""
    console.print(f"photorganizer {__version__}")


_LOW_CONFIDENCE_DATE_SOURCES = ("filesystem", "now")


@app.command()
def organize(
    source: Path = typer.Argument(..., help="Source directory containing photos."),
    dest: Path = typer.Argument(..., help="Destination root for the organized layout."),
    move: bool = typer.Option(False, "--move/--copy", help="Move files instead of copying."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without writing."),
    duplicates: DuplicatePolicy = typer.Option(
        DuplicatePolicy.SKIP, "--duplicates", help="How to handle name conflicts."
    ),
    template: str = typer.Option(
        templates.DEFAULT_TEMPLATE,
        "--template",
        help="Destination folder template, e.g. '{year}/{month}' or '{year}/{month_name}'. "
        f"Fields: {', '.join(sorted(templates.KNOWN_FIELDS))}.",
    ),
    pair_companions: bool = typer.Option(
        True,
        "--pair-companions/--no-pair-companions",
        help="Keep RAW+JPG, Live Photos, and .xmp/.aae sidecars together (default: on).",
    ),
) -> None:
    """Sort media into <dest>/<template>/ by capture date (default template: YEAR/MM)."""
    _require_dir(source)
    try:
        organizer = Organizer(
            source,
            dest,
            move_files=move,
            dry_run=dry_run,
            duplicate_policy=duplicates,
            template=template,
            pair_companions=pair_companions,
        )
    except templates.TemplateError as exc:
        console.print(f"[red]Error:[/] {exc}")
        raise typer.Exit(code=1) from exc

    plan = organizer.plan()
    console.print(f"Planned {len(plan)} file(s).")
    low_confidence = sum(1 for m in plan if m.date_source in _LOW_CONFIDENCE_DATE_SOURCES)
    if low_confidence:
        console.print(
            f"[yellow]{low_confidence} file(s) will be dated from filesystem time — "
            "verify before executing.[/]"
        )
    if dry_run:
        console.print("[yellow]DRY RUN[/] — no files will be written.")
    try:
        with RichProgressReporter() as reporter:
            result = organizer.execute(plan, reporter)
    except DiskSpaceError as exc:
        console.print(f"[red]Error:[/] {exc}")
        raise typer.Exit(code=1) from exc
    log_result(logger, result)


def _stdin_is_tty() -> bool:
    """Whether stdin is an interactive terminal. A thin, monkeypatchable wrapper for tests."""
    return sys.stdin.isatty()


def _interactive_selections(review_groups: list[ReviewGroup]) -> list[GroupSelection]:
    """Prompt for a keeper per group; enter accepts the auto-suggested keeper (index 0)."""
    selections: list[GroupSelection] = []
    for i, group in enumerate(review_groups, start=1):
        console.print(f"\n[bold]Group {i} of {len(review_groups)}[/] — {len(group.members)} copies")
        for idx, member in enumerate(group.members):
            marker = " [green](suggested keeper)[/]" if idx == group.suggested_keeper else ""
            console.print(f"  [{idx}] {member.path} — {humanize.naturalsize(member.size)}{marker}")
        raw = typer.prompt(
            "Keeper index", default=str(group.suggested_keeper), show_default=True
        )
        try:
            choice = int(raw)
            if not 0 <= choice < len(group.members):
                raise ValueError
        except ValueError:
            console.print(f"[yellow]Invalid choice {raw!r}; using the suggested keeper.[/]")
            choice = group.suggested_keeper
        selections.append(GroupSelection.keeping_only(choice))
    return selections


@app.command()
def dedupe(
    directory: Path = typer.Argument(..., help="Directory to scan for duplicates."),
    delete: bool = typer.Option(False, "--delete", help="Actually delete duplicates."),
    workers: int | None = typer.Option(None, "--workers", help="Parallel hashing workers."),
    min_size: int = typer.Option(1024, "--min-size", help="Ignore files smaller than this."),
    confidence: float = typer.Option(0.95, "--confidence", help="Confidence threshold."),
    max_verify: int = typer.Option(1000, "--max-verify", help="Max files to content-verify."),
    interactive: bool = typer.Option(
        False,
        "--interactive",
        help="Review each group and choose the keeper yourself (falls back to automatic "
        "behavior when stdin isn't a terminal).",
    ),
) -> None:
    """Find and (with --delete) remove byte-identical duplicate files."""
    _require_dir(directory)
    engine = Dedupe(
        directory,
        min_size=min_size,
        confidence_threshold=confidence,
        max_verify=max_verify,
        workers=workers,
    )
    groups = engine.find()
    console.print(f"Found {len(groups)} duplicate group(s).")

    if interactive and not _stdin_is_tty():
        console.print(
            "[yellow]--interactive requested but stdin is not a terminal; "
            "falling back to the automatic keep-rule.[/]"
        )
        interactive = False

    if interactive:
        review_groups = engine.enrich(groups)
        selections = _interactive_selections(review_groups)
        _dry_run_banner(delete)
        with RichProgressReporter() as reporter:
            result = apply_review(
                directory, review_groups, selections, delete=delete, reporter=reporter
            )
    else:
        _dry_run_banner(delete)
        with RichProgressReporter() as reporter:
            result = engine.apply(groups, delete=delete, reporter=reporter)
    log_result(logger, result)
    _print_undo_hint(directory, result)


@app.command("clean-blur")
def clean_blur(
    directory: Path = typer.Argument(..., help="Directory to scan."),
    threshold: float = typer.Option(100.0, "--threshold", help="Lower = more aggressive."),
    delete: bool = typer.Option(False, "--delete", help="Actually delete blurry images."),
) -> None:
    """Remove blurry images (Laplacian-variance sharpness below threshold)."""
    _require_dir(directory)
    _dry_run_banner(delete)
    with RichProgressReporter() as reporter:
        result = clean.clean_blurry_images(
            directory, threshold=threshold, delete=delete, reporter=reporter
        )
    log_result(logger, result)
    _print_undo_hint(directory, result)


@app.command("clean-small")
def clean_small(
    directory: Path = typer.Argument(..., help="Directory to scan."),
    max_dimension: int = typer.Option(400, "--max-dimension", help="Max side in pixels."),
    delete: bool = typer.Option(False, "--delete", help="Actually delete small images."),
) -> None:
    """Remove images whose largest side is at or below max-dimension."""
    _require_dir(directory)
    _dry_run_banner(delete)
    with RichProgressReporter() as reporter:
        result = clean.clean_small_images(
            directory, max_dimension=max_dimension, delete=delete, reporter=reporter
        )
    log_result(logger, result)
    _print_undo_hint(directory, result)


@app.command("clean-pairs")
def clean_pairs(
    directory: Path = typer.Argument(..., help="Directory to scan."),
    delete: bool = typer.Option(False, "--delete", help="Actually delete redundant JPGs."),
) -> None:
    """Remove a JPG when a same-base RAW/DNG sibling exists (keeps the RAW)."""
    _require_dir(directory)
    _dry_run_banner(delete)
    with RichProgressReporter() as reporter:
        result = clean.clean_dng_jpg_pairs(directory, delete=delete, reporter=reporter)
    log_result(logger, result)
    _print_undo_hint(directory, result)


@app.command("convert")
def convert_raw(
    source: Path = typer.Argument(..., help="Source directory with RAW files."),
    dest: Path = typer.Argument(..., help="Destination directory for JPGs."),
    quality: int = typer.Option(95, "--quality", min=1, max=100, help="JPG quality."),
    skip_existing: bool = typer.Option(
        False, "--skip-existing", help="Skip RAWs whose JPG already exists."
    ),
) -> None:
    """Convert RAW files to JPG (mirrors the source tree; never deletes RAWs)."""
    _require_dir(source)
    with RichProgressReporter() as reporter:
        result = convert.convert_raw_to_jpg(
            source, dest, quality=quality, skip_existing=skip_existing, reporter=reporter
        )
    log_result(logger, result)


# --- Stats / dashboard command -------------------------------------------------

_STATS_DATE_FMT = "%Y-%m-%d %H:%M:%S"


def _fmt_stats_dt(value: object) -> str:
    from datetime import datetime

    return value.strftime(_STATS_DATE_FMT) if isinstance(value, datetime) else "never"


def _print_stats_summary(report: stats_core.LibraryReport) -> None:
    inv = report.inventory
    source_note = "content index" if report.source == "index" else "live scan"
    if not report.complete:
        source_note += ", incomplete — cancelled"
    console.print(
        f"[bold]{report.root}[/] — {inv.total_files:,} file(s), "
        f"{humanize.naturalsize(inv.total_bytes)} (source: {source_note})"
    )
    if inv.oldest_taken and inv.newest_taken:
        console.print(
            f"Date range: {inv.oldest_taken.strftime('%Y-%m-%d')} -> "
            f"{inv.newest_taken.strftime('%Y-%m-%d')}"
        )

    kind_table = Table(title="By kind")
    kind_table.add_column("Kind")
    kind_table.add_column("Files", justify="right")
    kind_table.add_column("Size", justify="right")
    for k in inv.by_kind:
        kind_table.add_row(k.kind, f"{k.count:,}", humanize.naturalsize(k.bytes))
    console.print(kind_table)

    if inv.by_year:
        year_table = Table(title="By year")
        year_table.add_column("Year")
        year_table.add_column("Files", justify="right")
        year_table.add_column("Size", justify="right")
        for y in inv.by_year:
            year_table.add_row(str(y.year), f"{y.count:,}", humanize.naturalsize(y.bytes))
        console.print(year_table)

    health = Table(title="Health")
    health.add_column("Check")
    health.add_column("Result")
    health.add_row(
        "Structure",
        f"{report.structure.misplaced_count:,} misplaced, "
        f"{report.structure.foreign_count:,} foreign file(s)",
    )
    health.add_row(
        "Dates",
        f"{report.dates.low_confidence_count:,} low-confidence, "
        f"{report.dates.suspicious_count:,} suspicious",
    )
    if report.storage.index_present:
        health.add_row(
            "Storage",
            f"last update {_fmt_stats_dt(report.storage.last_index_update)}, "
            f"last verify {_fmt_stats_dt(report.storage.last_verify)}, "
            f"{report.storage.never_verified_count:,} never verified",
        )
    else:
        health.add_row("Storage", "no content index")
    if report.duplicates.available:
        health.add_row(
            "Duplicates",
            f"{report.duplicates.group_count:,} group(s), "
            f"{humanize.naturalsize(report.duplicates.reclaimable_bytes)} reclaimable",
        )
    else:
        health.add_row("Duplicates", report.duplicates.note or "unavailable")
    console.print(health)

    if report.storage.index_stale:
        console.print(
            f"[yellow]Index may be stale[/] — {report.storage.pending_files:,} file(s) "
            "pending; run 'photorganizer index update'."
        )


@app.command()
def stats(
    root: Path = typer.Argument(..., help="Library root directory."),
    json_output: bool = typer.Option(False, "--json", help="Print the report as JSON."),
    output: Path | None = typer.Option(
        None, "--output", help="Write the report to a file (.json, else Markdown)."
    ),
) -> None:
    """Show library inventory and health: counts by year/type, structure/date/storage
    health, and a duplicate estimate. Prefers the content index (instant) when present.
    """
    _require_dir(root)
    # A live progress bar would corrupt --json's stdout (and clutter a piped --output-only
    # run), so it's only wired up for the human-readable Rich summary.
    if json_output:
        report = stats_core.generate_report(root)
    else:
        with RichProgressReporter() as reporter:
            report = stats_core.generate_report(root, progress=reporter)

    if output is not None:
        if output.suffix.lower() == ".json":
            stats_core.write_json_report(report, output)
        else:
            stats_core.write_markdown_report(report, output)
        console.print(f"Report written to {output}")

    if json_output:
        import json

        console.print_json(json.dumps(stats_core.report_to_dict(report)))
        return

    _print_stats_summary(report)


# --- Import command -----------------------------------------------------------

_IMPORT_LABELS: dict[str, str] = {
    "new": "New",
    "already_imported": "Already in library",
    "duplicate_in_source": "Duplicate on source",
}


def _print_import_plan(imp_plan: ImportPlan) -> None:
    counts = imp_plan.counts
    table = Table(title=f"{imp_plan.source}  ->  {imp_plan.library}")
    table.add_column("Class")
    table.add_column("Count", justify="right")
    table.add_column("Bytes", justify="right")
    for key in ("new", "already_imported", "duplicate_in_source"):
        table.add_row(
            _IMPORT_LABELS[key],
            str(counts[key]),
            humanize.naturalsize(sum(i.size for i in imp_plan.items if i.classification == key)),
        )
    console.print(table)

    if imp_plan.scan_failures:
        console.print(f"[yellow]{len(imp_plan.scan_failures)} file(s) could not be read:[/]")
        for path in imp_plan.scan_failures[:10]:
            console.print(f"  {path}")

    new_items = imp_plan.new_items
    if not new_items:
        console.print(
            "[green]Nothing new to import.[/]" if imp_plan.items else "[yellow]No supported "
            "photos or videos found in this source.[/]"
        )
        return

    preview = Table(title="New files (destination preview)")
    preview.add_column("Source")
    preview.add_column("Destination")
    preview.add_column("Taken")
    for item in new_items[:_DETAIL_LIMIT]:
        low_confidence = " (low confidence)" if item.date_source in ("filesystem", "now") else ""
        preview.add_row(
            item.source.name,
            f"{item.taken.year}/{item.taken.month:02d}/{item.dest.name}",
            f"{item.taken.strftime('%Y-%m-%d %H:%M:%S')}{low_confidence}",
        )
    console.print(preview)
    if len(new_items) > _DETAIL_LIMIT:
        console.print(f"  ... and {len(new_items) - _DETAIL_LIMIT} more")


def _log_import_result(result: ImportResult) -> None:
    logger.info(
        "Import summary: %d imported, %d already present, %d source duplicate(s), "
        "%d failed (%.1fs)",
        result.imported,
        result.skipped_already_present,
        result.skipped_source_duplicate,
        result.failed,
        result.duration_seconds,
    )
    if result.failed_files:
        console.print("[red]Failed:[/]")
        for f in result.failed_files[:20]:
            console.print(f"  {f.source}: {f.error}")
        if len(result.failed_files) > 20:
            console.print(f"  ... and {len(result.failed_files) - 20} more")


@app.command("import")
def import_(
    source: Path = typer.Argument(..., help="Source directory (phone, SD card, folder)."),
    library: Path = typer.Argument(..., help="Library root to import into."),
    execute_flag: bool = typer.Option(
        False, "--execute", help="Actually copy files. Without this, only the plan is shown."
    ),
    duplicates: DuplicatePolicy = typer.Option(
        DuplicatePolicy.RENAME, "--duplicates", help="How to handle name conflicts for new files."
    ),
    fast: bool = typer.Option(
        False,
        "--fast",
        help="Size+name heuristic instead of hashing every source file. Weaker guarantee.",
    ),
) -> None:
    """Import new media from <source> into <library>/YEAR/MM/.

    Copies, never moves or deletes anything on the source. Dry-run by default; pass
    --execute to copy.
    """
    _require_dir(source)
    _require_dir(library)

    try:
        with RichProgressReporter() as reporter:
            imp_plan = plan_import(
                source, library, duplicate_policy=duplicates, exact=not fast, progress=reporter
            )
    except ImportOverlapError as exc:
        console.print(f"[red]Error:[/] {exc}")
        raise typer.Exit(code=1) from exc

    _print_import_plan(imp_plan)

    if not execute_flag:
        console.print("[yellow]DRY RUN[/] — nothing copied. Pass [bold]--execute[/] to apply.")
        return

    if not imp_plan.new_items:
        return

    with RichProgressReporter() as reporter:
        result = execute_import(imp_plan, progress=reporter)
    _log_import_result(result)
    console.print(
        "[green]Source not modified[/] — safe to format after checking the result above."
    )
    if result.failed:
        raise typer.Exit(code=1)


# --- Index commands ---------------------------------------------------------

index_app = typer.Typer(help="Content index and integrity verification.")
app.add_typer(index_app, name="index")


@index_app.command("update")
def index_update(
    root: Path = typer.Argument(..., help="Library root directory."),
) -> None:
    """Build or update the content index (hash new/changed files)."""
    _require_dir(root)
    with RichProgressReporter() as reporter:
        result = update(root, progress=reporter)
    logger.info(
        "Index updated: %d added, %d changed, %d removed, %d failed (%.1fs)",
        result.added,
        result.updated,
        result.removed,
        result.failed,
        result.duration_seconds,
    )
    if result.failed_files:
        logger.warning("Failed files: %s", ", ".join(result.failed_files[:10]))


@index_app.command("verify")
def index_verify(
    root: Path = typer.Argument(..., help="Library root directory."),
    since_days: int | None = typer.Option(
        None, "--since", metavar="DAYS", help="Only verify files not checked within N days."
    ),
) -> None:
    """Verify indexed files against disk for bitrot detection."""
    from datetime import timedelta

    _require_dir(root)
    since = timedelta(days=since_days) if since_days else None
    with RichProgressReporter() as reporter:
        result = verify(root, since=since, progress=reporter)

    logger.info(
        "Verification: %d verified, %d corrupted, %d unreadable, %d skipped",
        result.verified,
        result.corrupted,
        result.unreadable,
        result.skipped,
    )

    if result.corrupted_files:
        console.print("[red]Corrupted files detected:[/]")
        for cf in result.corrupted_files[:20]:
            console.print(f"  {cf.relative_path}")
        if len(result.corrupted_files) > 20:
            console.print(f"  ... and {len(result.corrupted_files) - 20} more")
        raise typer.Exit(code=1)

    if result.unreadable_files:
        console.print("[yellow]Unreadable files:[/]")
        for uf in result.unreadable_files[:10]:
            console.print(f"  {uf}")
        if len(result.unreadable_files) > 10:
            console.print(f"  ... and {len(result.unreadable_files) - 10} more")


@index_app.command("status")
def index_status(root: Path = typer.Argument(..., help="Library root directory.")) -> None:
    """Show index status without hashing."""
    _require_dir(root)
    st = status(root)
    console.print(f"Total files: {st.total_files}")
    console.print(f"Indexed files: {st.indexed_files}")
    console.print(f"Pending (new/changed): {st.pending_new + st.pending_changed}")
    console.print(f"Missing from disk: {st.missing_files}")
    if st.last_update:
        console.print(f"Last update: {st.last_update.strftime('%Y-%m-%d %H:%M:%S')}")
    if st.last_verify:
        console.print(f"Last verify: {st.last_verify.strftime('%Y-%m-%d %H:%M:%S')}")


# --- Sync commands -----------------------------------------------------------

sync_app = typer.Typer(help="Compare and reconcile two library roots (drive-to-drive backups).")
app.add_typer(sync_app, name="sync")


class SyncModeArg(Enum):
    additive = "additive"
    mirror = "mirror"


class ResolveArg(Enum):
    keep_a = "keep-a"
    keep_b = "keep-b"


def _to_sync_mode(mode: SyncModeArg) -> SyncMode:
    return "mirror" if mode is SyncModeArg.mirror else "additive"


_DIFF_GROUPS: tuple[DiffStatus, ...] = (
    "missing_in_b",
    "missing_in_a",
    "mismatch",
    "corrupt_a",
    "corrupt_b",
)
_GROUP_LABELS: dict[DiffStatus, str] = {
    "missing_in_b": "Missing in B",
    "missing_in_a": "Missing in A",
    "mismatch": "Mismatch",
    "corrupt_a": "Corrupt in A",
    "corrupt_b": "Corrupt in B",
}
_DETAIL_LIMIT = 20

_PLAN_ACTIONS: tuple[SyncAction, ...] = (
    "copy",
    "overwrite",
    "quarantine",
    "needs_decision",
    "skip",
)
_ACTION_LABELS: dict[SyncAction, str] = {
    "copy": "Copy",
    "overwrite": "Overwrite",
    "quarantine": "Quarantine (from B)",
    "needs_decision": "Needs decision",
    "skip": "Skip",
}


def _entry_bytes(entry: DiffEntry) -> int:
    """The size of the present side (or ``entry.a`` when both sides exist)."""
    state = entry.a if entry.a is not None else entry.b
    return state.size if state is not None else 0


def _print_diff(diff: LibraryDiff, *, full: bool) -> None:
    summary = Table(title=f"{diff.root_a}  <->  {diff.root_b}")
    summary.add_column("Class")
    summary.add_column("Count", justify="right")
    summary.add_column("Bytes", justify="right")

    any_diff = False
    for group in _DIFF_GROUPS:
        entries = diff.by_status(group)
        if not entries:
            continue
        any_diff = True
        summary.add_row(
            _GROUP_LABELS[group],
            str(len(entries)),
            humanize.naturalsize(sum(_entry_bytes(e) for e in entries)),
        )
    identical = diff.by_status("identical")
    summary.add_row("Identical", str(len(identical)), humanize.naturalsize(sum(
        e.a.size for e in identical if e.a is not None
    )))
    console.print(summary)

    if diff.case_conflicts:
        console.print(
            f"[yellow]{len(diff.case_conflicts)} case conflict(s)[/] "
            "(paths differ only by letter case — copy is unsafe; rename manually):"
        )
        for conflict in diff.case_conflicts:
            console.print(f"  {' / '.join(conflict.variants)}")

    if not any_diff:
        console.print("[green]No differences.[/]")
        return

    for group in _DIFF_GROUPS:
        entries = diff.by_status(group)
        if not entries:
            continue
        shown = entries if full or len(entries) <= _DETAIL_LIMIT else entries[:_DETAIL_LIMIT]
        detail = Table(title=_GROUP_LABELS[group])
        detail.add_column("Path")
        detail.add_column("Size A", justify="right")
        detail.add_column("Size B", justify="right")
        for entry in shown:
            size_a = humanize.naturalsize(entry.a.size) if entry.a is not None else "—"
            size_b = humanize.naturalsize(entry.b.size) if entry.b is not None else "—"
            detail.add_row(entry.relative_path, size_a, size_b)
        console.print(detail)
        if not full and len(entries) > _DETAIL_LIMIT:
            remaining = len(entries) - _DETAIL_LIMIT
            console.print(f"  ... and {remaining} more (pass --full to list all)")


def _print_plan(sync_plan: SyncPlan) -> None:
    counts: dict[str, int] = {}
    bytes_by_action: dict[str, int] = {}
    for item in sync_plan.items:
        counts[item.action] = counts.get(item.action, 0) + 1
        bytes_by_action[item.action] = bytes_by_action.get(item.action, 0) + item.size

    table = Table(title=f"Sync plan ({sync_plan.mode})")
    table.add_column("Action")
    table.add_column("Count", justify="right")
    table.add_column("Bytes", justify="right")
    for action in _PLAN_ACTIONS:
        if counts.get(action):
            table.add_row(
                _ACTION_LABELS[action],
                str(counts[action]),
                humanize.naturalsize(bytes_by_action[action]),
            )
    console.print(table)
    console.print(f"Total to write: {humanize.naturalsize(sync_plan.total_copy_bytes)}")
    if sync_plan.case_conflicts:
        console.print(
            f"[yellow]{len(sync_plan.case_conflicts)} case conflict(s)[/] excluded from the "
            "plan — rename manually."
        )


def _log_sync_report(report: SyncReport) -> None:
    logger.info(
        "Sync summary: %d copied, %d overwritten, %d quarantined, %d skipped, "
        "%d needing decision, %d failed (%.1fs)",
        report.copied,
        report.overwritten,
        report.quarantined,
        report.skipped,
        report.needs_decision,
        report.failed,
        report.duration_seconds,
    )
    if report.quarantine_dir is not None:
        logger.info("Quarantined files moved to: %s", report.quarantine_dir)
        op_id = report.quarantine_dir.name
        library_root = report.quarantine_dir.parent.parent.parent
        console.print(
            f"[green]Quarantined {report.quarantined} file(s)[/] (operation [bold]{op_id}[/]). "
            f"Undo with: [bold]photorganizer undo {library_root} {op_id}[/]"
        )
    if report.failed_files:
        console.print("[red]Failed:[/]")
        for f in report.failed_files[:20]:
            console.print(f"  {f.relative_path}: {f.error}")
        if len(report.failed_files) > 20:
            console.print(f"  ... and {len(report.failed_files) - 20} more")


@sync_app.command("compare")
def sync_compare(
    root_a: Path = typer.Argument(..., help="First library root (e.g. primary drive)."),
    root_b: Path = typer.Argument(..., help="Second library root (e.g. backup drive)."),
    deep_verify: bool = typer.Option(
        False, "--deep-verify", help="Re-hash every file to also detect bitrot."
    ),
    full: bool = typer.Option(False, "--full", help="List every file in large groups."),
) -> None:
    """Diff two library roots by content. Never changes anything."""
    _require_dir(root_a)
    _require_dir(root_b)
    with RichProgressReporter() as reporter:
        diff = compare(root_a, root_b, deep_verify=deep_verify, progress=reporter)
    if not diff.complete:
        console.print("[red]Compare was cancelled; diff is incomplete.[/]")
        raise typer.Exit(code=1)
    _print_diff(diff, full=full)


@sync_app.command("run")
def sync_run(
    root_a: Path = typer.Argument(..., help="First library root."),
    root_b: Path = typer.Argument(..., help="Second library root."),
    mode: SyncModeArg = typer.Option(
        SyncModeArg.additive, "--mode", help="additive (default) or mirror."
    ),
    allow_delete: bool = typer.Option(
        False, "--allow-delete", help="Mirror mode only: quarantine B-only files."
    ),
    execute_flag: bool = typer.Option(
        False, "--execute", help="Actually write. Without this, only the plan is shown."
    ),
    resolve: ResolveArg | None = typer.Option(
        None, "--resolve", help="Apply keep-a/keep-b to every mismatched/corrupt file."
    ),
    deep_verify: bool = typer.Option(False, "--deep-verify", help="Re-hash to detect bitrot."),
    yes: bool = typer.Option(False, "--yes", help="Skip confirmation prompts (for scripts)."),
) -> None:
    """Reconcile two library roots. Dry-run by default; pass --execute to write."""
    _require_dir(root_a)
    _require_dir(root_b)

    with RichProgressReporter() as reporter:
        diff = compare(root_a, root_b, deep_verify=deep_verify, progress=reporter)
    if not diff.complete:
        console.print("[red]Compare was cancelled; aborting.[/]")
        raise typer.Exit(code=1)

    resolutions: dict[str, Resolution] = {}
    if resolve is not None:
        value: Resolution = "keep_a" if resolve is ResolveArg.keep_a else "keep_b"
        decidable = [
            e.relative_path
            for e in diff.entries
            if e.status in ("mismatch", "corrupt_a", "corrupt_b")
        ]
        if decidable and not yes:
            proceed = typer.confirm(
                f"Apply --resolve {resolve.value} to {len(decidable)} "
                "mismatched/corrupt file(s)?"
            )
            if not proceed:
                console.print("Aborted.")
                raise typer.Exit(code=1)
        resolutions = dict.fromkeys(decidable, value)

    sync_plan = plan(diff, _to_sync_mode(mode), allow_delete=allow_delete, resolutions=resolutions)
    _print_plan(sync_plan)

    if sync_plan.needs_decision:
        console.print(
            f"[yellow]{len(sync_plan.needs_decision)} file(s) need a decision[/] "
            "(mismatch/corruption) — resolve in the GUI, or pass "
            "--resolve keep-a|keep-b to apply one choice to all."
        )

    if not execute_flag:
        console.print("[yellow]DRY RUN[/] — nothing written. Pass [bold]--execute[/] to apply.")
        return

    if mode is SyncModeArg.mirror and allow_delete:
        quarantine_count = sum(1 for i in sync_plan.items if i.action == "quarantine")
        if quarantine_count and not yes:
            proceed = typer.confirm(
                f"This will quarantine {quarantine_count} file(s) that exist only on B "
                "(moved, never deleted). Continue?"
            )
            if not proceed:
                console.print("Aborted.")
                raise typer.Exit(code=1)

    with RichProgressReporter() as reporter:
        report = execute(sync_plan, progress=reporter)
    _log_sync_report(report)
    if report.failed:
        raise typer.Exit(code=1)


@sync_app.command("verify")
def sync_verify(
    root_a: Path = typer.Argument(..., help="First library root."),
    root_b: Path = typer.Argument(..., help="Second library root."),
    deep_verify: bool = typer.Option(False, "--deep-verify", help="Re-hash to detect bitrot."),
) -> None:
    """Exit 0 iff the two roots are content-identical."""
    _require_dir(root_a)
    _require_dir(root_b)

    with RichProgressReporter() as reporter:
        diff = compare(root_a, root_b, deep_verify=deep_verify, progress=reporter)
    if not diff.complete:
        console.print("[red]Compare was cancelled; cannot verify.[/]")
        raise typer.Exit(code=1)

    if diff.is_identical:
        identical = diff.by_status("identical")
        total_bytes = sum(_entry_bytes(e) for e in identical)
        console.print(
            f"[green]IDENTICAL[/]: {len(identical):,} files, "
            f"{humanize.naturalsize(total_bytes)} on both drives"
        )
        return

    counts = diff.counts
    corrupt = counts["corrupt_a"] + counts["corrupt_b"]
    parts: list[str] = []
    if counts["missing_in_b"]:
        parts.append(f"{counts['missing_in_b']} missing on B")
    if counts["missing_in_a"]:
        parts.append(f"{counts['missing_in_a']} missing on A")
    if counts["mismatch"]:
        parts.append(f"{counts['mismatch']} mismatch")
    if corrupt:
        parts.append(f"{corrupt} corrupt")
    if diff.case_conflicts:
        parts.append(f"{len(diff.case_conflicts)} case conflict(s)")
    console.print(f"[red]DIFFERENT[/]: {', '.join(parts)} — run 'sync compare' for details")
    raise typer.Exit(code=1)


# --- Trash / undo commands ---------------------------------------------------

trash_app = typer.Typer(help="Inspect and manage the trash (moved-not-deleted files).")
app.add_typer(trash_app, name="trash")


@trash_app.command("list")
def trash_list(root: Path = typer.Argument(..., help="Library root directory.")) -> None:
    """List trash operations, newest first."""
    _require_dir(root)
    operations = trash.list_operations(root)
    if not operations:
        console.print("No trash operations.")
        return
    table = Table(title=f"Trash — {root}")
    table.add_column("Operation")
    table.add_column("Kind")
    table.add_column("When")
    table.add_column("Files", justify="right")
    table.add_column("Size", justify="right")
    table.add_column("Status")
    for op in operations:
        table.add_row(
            op.operation_id,
            op.kind,
            op.created_at.strftime("%Y-%m-%d %H:%M:%S"),
            str(op.file_count),
            humanize.naturalsize(op.total_bytes),
            "complete" if op.finalized else "[yellow]incomplete[/]",
        )
    console.print(table)
    console.print(f"Total trash size: {humanize.naturalsize(trash.trash_size(root))}")


@trash_app.command("purge")
def trash_purge(
    root: Path = typer.Argument(..., help="Library root directory."),
    older_than: str = typer.Option("30d", "--older-than", help="e.g. '30d', '12h'."),
    yes: bool = typer.Option(False, "--yes", help="Skip the confirmation prompt."),
) -> None:
    """Permanently delete trash operations older than --older-than. Irreversible."""
    _require_dir(root)
    window = _parse_duration(older_than)
    if not yes:
        proceed = typer.confirm(
            f"Permanently delete all trash operations older than {older_than} under {root}? "
            "This cannot be undone."
        )
        if not proceed:
            console.print("Aborted.")
            raise typer.Exit(code=1)
    with RichProgressReporter() as reporter:
        report = trash.purge(root, older_than=window, reporter=reporter)
    console.print(
        f"Purged {report.purged_operations} operation(s), "
        f"freed {humanize.naturalsize(report.freed_bytes)}."
    )
    if report.failed:
        console.print(f"[red]Failed to purge:[/] {', '.join(report.failed)}")
        raise typer.Exit(code=1)


@app.command("undo")
def undo_cmd(
    root: Path = typer.Argument(..., help="Library root directory."),
    operation_id: str | None = typer.Argument(
        None, help="Operation to undo (default: the most recent)."
    ),
) -> None:
    """Restore every file from a trash operation to its original path."""
    _require_dir(root)
    try:
        report = trash.undo(root, operation_id)
    except trash.TrashOperationNotFoundError as exc:
        console.print(f"[red]Error:[/] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(
        f"Restored {report.restored} file(s) "
        f"({report.already_restored} already restored, {report.renamed} renamed on restore, "
        f"{report.failed} failed)."
    )
    if report.renamed:
        console.print(
            "[yellow]Some restores landed alongside a file already at the original path "
            "(suffixed ' (restored)').[/]"
        )
    if report.failed_files:
        console.print("[red]Failed:[/]")
        for f in report.failed_files[:20]:
            console.print(f"  {f}")
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
