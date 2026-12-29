"""Typer command-line interface wrapping :mod:`photorganizer.core`.

Subcommands map 1:1 to core operations. Destructive commands default to dry-run / no-delete
and print a clear banner; pass the documented flag to actually modify files. Logging is
configured once here with a rich handler; the core itself never prints.
"""

from __future__ import annotations

import logging
import re
import shlex
import sqlite3
import sys
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any

import humanize
import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from typer.core import TyperGroup

from photorganizer import __version__, desktop
from photorganizer.cli.progress import RichProgressReporter, log_result
from photorganizer.core import (
    care,
    clean,
    convert,
    disks,
    history,
    phone,
    phone_space,
    plugged,
    similar,
    templates,
    trash,
)
from photorganizer.core import stats as stats_core
from photorganizer.core.dedupe import Dedupe, GroupSelection, ReviewGroup, apply_review
from photorganizer.core.fileops import InsufficientSpaceError
from photorganizer.core.importer import (
    ImportOverlapError,
    ImportPlan,
    ImportResult,
    execute_import,
    is_source_fully_imported,
    plan_import,
)
from photorganizer.core.index import index_exists, status, update, verify
from photorganizer.core.library import find_on_drives, find_root
from photorganizer.core.organizer import DiskSpaceError, Organizer
from photorganizer.core.scan import describe_types
from photorganizer.core.sync import (
    DeletionPolicy,
    DiffEntry,
    DiffStatus,
    Layout,
    LibraryDiff,
    Resolution,
    RiskyPlanError,
    SyncAction,
    SyncMode,
    SyncPlan,
    SyncReport,
    SyncRootError,
    compare,
    execute,
    plan,
)
from photorganizer.logging_setup import configure_logging
from photorganizer.models import DuplicatePolicy, OperationResult


class _ExplainErrors(TyperGroup):
    """Report a drive or index problem in one line instead of a page of traceback."""

    def invoke(self, ctx: Any) -> Any:
        try:
            return super().invoke(ctx)
        except BrokenPipeError:  # e.g. "| head": not a problem, and nobody left to tell
            raise
        except (OSError, sqlite3.Error) as exc:
            logger.debug("Command failed", exc_info=True)  # the log file keeps the details
            console.print(f"[red]Error:[/] {escape(str(exc))}")
            raise typer.Exit(code=1) from exc


app = typer.Typer(
    cls=_ExplainErrors,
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


def _print_paths(title: str, paths: Sequence[object], limit: int = 20) -> None:
    """Print a heading and up to ``limit`` indented lines, saying how many were left out."""
    console.print(title)
    for path in paths[:limit]:
        console.print(f"  {escape(str(path))}")
    if len(paths) > limit:
        console.print(f"  ... and {len(paths) - limit} more")


def _dry_run_banner(delete: bool) -> None:
    if not delete:
        console.print(
            "[yellow]DRY RUN[/] — nothing will be deleted. Pass [bold]--delete[/] to apply."
        )


def _print_undo_hint(root: Path, result: OperationResult) -> None:
    """After a delete run, print the trash operation id and the exact undo command."""
    if result.operation_id:
        console.print(
            f"[green]Moved {result.processed} file(s) to trash[/] "
            f"(operation [bold]{result.operation_id}[/]). "
            f"Undo with: [bold]photorganizer undo {shlex.quote(str(root))} "
            f"{result.operation_id}[/]"
        )


def _print_replaced_hint(root: Path, result: OperationResult) -> None:
    """After a run that replaced files, say where the old versions are."""
    if result.operation_id:
        console.print(
            f"[green]Replaced files are in the trash[/] (operation "
            f"[bold]{result.operation_id}[/]). Undo with: "
            f"[bold]photorganizer undo {shlex.quote(str(root))} {result.operation_id}[/]"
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
        console.print(f"[red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc

    plan = organizer.plan()
    console.print(f"Planned {len(plan)} file(s).")
    low_confidence = sum(1 for m in plan if m.date_source in _LOW_CONFIDENCE_DATE_SOURCES)
    if low_confidence:
        console.print(
            f"[yellow]{low_confidence} file(s) will be dated from filesystem time — "
            "verify before executing.[/]"
        )
    left_behind = organizer.left_behind(plan)
    if left_behind:
        console.print(
            f"[yellow]{len(left_behind)} file(s) are not photos or videos and stay where they "
            f"are:[/] {describe_types(left_behind)}"
        )
    if dry_run:
        console.print("[yellow]DRY RUN[/] — no files will be written.")
    try:
        with RichProgressReporter() as reporter:
            result = organizer.execute(plan, reporter)
    except DiskSpaceError as exc:
        console.print(f"[red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc
    log_result(logger, result)
    _print_replaced_hint(dest, result)
    if result.failed:
        _print_paths(f"[red]{result.failed} file(s) failed:[/]", result.failed_files)
        raise typer.Exit(code=1)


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
            console.print(
                f"  \\[{idx}] {escape(str(member.path))} — "
                f"{humanize.naturalsize(member.size)}{marker}"
            )
        raw = typer.prompt("Keeper index", default=str(group.suggested_keeper), show_default=True)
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
    max_verify: int | None = typer.Option(
        None, "--max-verify", help="Stop after content-checking this many files (default: all)."
    ),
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
    if engine.unchecked:
        console.print(
            f"[yellow]{engine.unchecked} possible duplicate(s) were not checked[/] because of "
            "--max-verify."
        )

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
    if result.failed:
        raise typer.Exit(code=1)


@app.command("clean-blur")
def clean_blur(
    directory: Path = typer.Argument(..., help="Directory to scan."),
    threshold: float = typer.Option(100.0, "--threshold", help="Higher = finds more photos."),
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
    if result.failed:
        raise typer.Exit(code=1)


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
    if result.failed:
        raise typer.Exit(code=1)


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
    if result.failed:
        raise typer.Exit(code=1)


@app.command("convert")
def convert_raw(
    source: Path = typer.Argument(..., help="Source directory with RAW files."),
    dest: Path = typer.Argument(..., help="Destination directory for JPGs."),
    quality: int = typer.Option(95, "--quality", min=1, max=100, help="JPG quality."),
    overwrite: bool = typer.Option(
        False,
        "--overwrite/--skip-existing",
        help="What to do when the JPG already exists: replace it (the old one goes to the "
        "trash) or skip that RAW (default).",
    ),
) -> None:
    """Convert RAW files to JPG (mirrors the source tree; never deletes RAWs)."""
    _require_dir(source)
    with RichProgressReporter() as reporter:
        result = convert.convert_raw_to_jpg(
            source, dest, quality=quality, overwrite=overwrite, reporter=reporter
        )
    log_result(logger, result)
    if result.skipped:
        console.print(
            f"[yellow]{result.skipped} RAW file(s) already had a JPG[/] — left untouched. Pass "
            "[bold]--overwrite[/] to convert them anyway."
        )
    _print_replaced_hint(dest, result)
    if result.failed:
        raise typer.Exit(code=1)


# --- Stats / dashboard command -------------------------------------------------

_STATS_DATE_FMT = "%Y-%m-%d %H:%M:%S"


def _fmt_stats_dt(value: object) -> str:
    from datetime import datetime

    # Stored in UTC; shown on the user's clock.
    if not isinstance(value, datetime):
        return "never"
    return value.astimezone().strftime(_STATS_DATE_FMT)


def _print_stats_summary(report: stats_core.LibraryReport) -> None:
    inv = report.inventory
    source_note = "content index" if report.source == "index" else "live scan"
    if not report.complete:
        source_note += ", incomplete — cancelled"
    console.print(
        f"[bold]{escape(report.root)}[/] — {inv.total_files:,} file(s), "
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
        f"{report.structure.foreign_count:,} not a photo or video",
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
    template: str = typer.Option(
        templates.DEFAULT_TEMPLATE,
        "--template",
        help="The folder template you organize with; files in other folders count as misplaced.",
    ),
) -> None:
    """Show library inventory and health: counts by year/type, structure/date/storage
    health, and a duplicate estimate. Prefers the content index (instant) when present.
    """
    _require_dir(root)
    try:
        templates.validate_template(template)
    except templates.TemplateError as exc:
        console.print(f"[red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc
    # A live progress bar would corrupt --json's stdout (and clutter a piped --output-only
    # run), so it's only wired up for the human-readable Rich summary.
    if json_output:
        report = stats_core.generate_report(root, template=template)
    else:
        with RichProgressReporter() as reporter:
            report = stats_core.generate_report(root, template=template, progress=reporter)

    if output is not None:
        if output.suffix.lower() == ".json":
            stats_core.write_json_report(report, output)
        else:
            stats_core.write_markdown_report(report, output)
        # On stderr with --json, where stdout is for the data alone.
        note = Console(stderr=True) if json_output else console
        note.print(f"Report written to {escape(str(output))}")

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
    table = Table(title=escape(f"{imp_plan.source}  ->  {imp_plan.library}"))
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
        _print_paths(
            f"[red]{len(imp_plan.scan_failures)} file(s)/folder(s) could not be read:[/]",
            imp_plan.scan_failures,
            limit=10,
        )
    if imp_plan.unsupported:
        _print_paths(
            f"[yellow]{len(imp_plan.unsupported)} file(s) are not photos or videos and will NOT "
            f"be imported[/] ({describe_types(imp_plan.unsupported)}):",
            imp_plan.unsupported,
            limit=10,
        )

    new_items = imp_plan.new_items
    if not new_items:
        console.print(
            "[green]Nothing new to import.[/]"
            if imp_plan.items
            else "[yellow]No supported photos or videos found in this source.[/]"
        )
        return

    preview = Table(title="New files (destination preview)")
    preview.add_column("Source")
    preview.add_column("Destination")
    preview.add_column("Taken")
    for item in new_items[:_DETAIL_LIMIT]:
        low_confidence = " (low confidence)" if item.date_source in ("filesystem", "now") else ""
        preview.add_row(
            escape(item.source.name),
            escape(item.dest.relative_to(imp_plan.library).as_posix()),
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
        _print_paths("[red]Failed:[/]", [f"{f.source}: {f.error}" for f in result.failed_files])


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
    template: str = typer.Option(
        templates.DEFAULT_TEMPLATE, "--template", help="Destination folder template."
    ),
    pair_companions: bool = typer.Option(
        True,
        "--pair-companions/--no-pair-companions",
        help="Give RAW+JPG and Live Photo pairs the same folder and name (default: on).",
    ),
) -> None:
    """Import new media from <source> into <library>/<template>/ (default: YEAR/MM).

    Copies, never moves or deletes anything on the source. Dry-run by default; pass
    --execute to copy.
    """
    _require_dir(source)
    _require_dir(library)

    try:
        with RichProgressReporter() as reporter:
            imp_plan = plan_import(
                source,
                library,
                duplicate_policy=duplicates,
                exact=not fast,
                template=template,
                pair_companions=pair_companions,
                progress=reporter,
            )
    except (ImportOverlapError, templates.TemplateError, OSError) as exc:
        console.print(f"[red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc

    _print_import_plan(imp_plan)

    if not execute_flag:
        console.print("[yellow]DRY RUN[/] — nothing copied. Pass [bold]--execute[/] to apply.")
        return

    try:
        with RichProgressReporter() as reporter:
            result = execute_import(imp_plan, progress=reporter)
    except InsufficientSpaceError as exc:
        console.print(f"[red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc
    _log_import_result(result)
    if result.operation_id:
        console.print(
            f"[green]Replaced files are in the trash[/] (operation [bold]{result.operation_id}[/])."
        )
    if is_source_fully_imported(imp_plan, result):
        console.print(
            "[green]Everything on the source is in the library, verified by checksum.[/] "
            "Sync your backup drive before formatting the source."
        )
    else:
        reasons = []
        if result.failed:
            reasons.append(f"{result.failed} file(s) failed to copy")
        if imp_plan.left_behind:
            reasons.append(f"{len(imp_plan.left_behind)} file(s) were not imported (see above)")
        if fast:
            reasons.append("--fast only compared names and sizes")
        console.print(
            f"[bold red]Do NOT format the source yet:[/] {'; '.join(reasons) or 'incomplete'}."
        )
    if result.failed:
        raise typer.Exit(code=1)


def _check_groups(keys: Sequence[str]) -> None:
    known = [g.key for g in phone.GROUPS]
    if unknown := [key for key in keys if key not in known]:
        console.print(
            f"[red]Error:[/] no group called {escape(', '.join(unknown))}. "
            f"Choose from: {', '.join(known)}."
        )
        raise typer.Exit(code=1)


def _first_phone() -> phone.Phone:
    phones = phone.find_phones()
    if not phones:
        console.print(
            "No phone found. Connect it by USB, unlock it, and choose “File transfer” on it."
        )
        raise typer.Exit(code=1)
    return phones[0]


@app.command("import-phone")
def import_phone(
    library: Path = typer.Argument(..., help="Library root to import into."),
    only: list[str] = typer.Option(
        [],
        "--only",
        metavar="GROUP",
        help="Import just this group, such as camera or whatsapp. Can be repeated. "
        "Default: camera, gopro and screenshots.",
    ),
    execute_flag: bool = typer.Option(
        False, "--execute", help="Actually copy files. Without this, only what is new is shown."
    ),
    again: bool = typer.Option(
        False,
        "--again",
        help="Also copy files that were imported before, even if you deleted them since.",
    ),
    template: str = typer.Option(
        templates.DEFAULT_TEMPLATE, "--template", help="Destination folder template."
    ),
) -> None:
    """Import new photos and videos straight from a phone connected by USB.

    The phone is only read. Dry-run by default; pass --execute to copy.
    """
    _require_dir(library)
    _check_groups(only)
    chosen = only or [group.key for group in phone.GROUPS if group.suggested]
    device = _first_phone()
    with RichProgressReporter() as reporter:
        scan = phone.scan_phone(device, library, again=again, reporter=reporter)
    table = Table(title=escape(scan.phone.name))
    for column in ("Group", "New files", "Size", "Imported before", "Import"):
        table.add_column(column)
    for found in scan.groups:
        table.add_row(
            f"{found.group.label} ({found.group.key})",
            f"{len(found.new):,}",
            humanize.naturalsize(found.new_bytes),
            f"{found.imported_before:,}",
            "yes" if found.group.key in chosen and found.new else "—",
        )
    console.print(table)
    if not any(g.new for g in scan.groups if g.group.key in chosen):
        console.print("[green]Nothing new to import.[/]")
        return
    if not execute_flag:
        console.print("[yellow]DRY RUN[/] — nothing copied. Pass [bold]--execute[/] to apply.")
        return
    try:
        with RichProgressReporter() as reporter:
            result = phone.import_from_phone(scan, chosen, template=template, reporter=reporter)
    except (templates.TemplateError, InsufficientSpaceError) as exc:
        console.print(f"[red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc
    for path, why in sorted(result.failed.items()):
        console.print(f"[red]Not imported:[/] {escape(path)} ({escape(why)})")
    console.print(
        f"{result.imported:,} imported, {result.already_in_library:,} were already in the library, "
        f"{len(result.failed):,} failed."
    )
    if result.stopped:
        console.print(f"[red]{escape(result.stopped)}[/]")
    if result.failed or result.stopped:
        raise typer.Exit(code=1)


@app.command("free-phone-space")
def free_phone_space(
    library: Path = typer.Argument(..., help="Library root the phone was imported into."),
    other: Path = typer.Argument(..., help="The same library on the other drive."),
    only: list[str] = typer.Option(
        [], "--only", metavar="GROUP", help="Just this group, such as camera. Can be repeated."
    ),
    keep_days: int = typer.Option(
        30, "--keep-days", min=0, help="Leave files from this many last days on the phone."
    ),
    execute_flag: bool = typer.Option(
        False, "--execute", help="Actually delete. Without this, only what would go is shown."
    ),
    yes: bool = typer.Option(False, "--yes", help="Skip the confirmation prompt."),
) -> None:
    """Delete photos from the phone that are safely on both drives.

    Both copies of every file are read back from the drives first. Deleting from a phone can't be
    undone. Dry-run by default; pass --execute to delete.
    """
    _require_dir(library)
    _require_dir(other)
    _check_groups(only)
    try:
        with RichProgressReporter() as reporter:
            found = phone_space.find_backed_up(
                _first_phone(), library, other, keep_days=keep_days, reporter=reporter
            )
    except ValueError as exc:
        console.print(f"[red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc
    groups = [g for g in found.groups if not only or g.group.key in only]
    table = Table(title=escape(found.phone.name))
    for column in ("Group", "On both drives", "Size"):
        table.add_column(column)
    for group in groups:
        table.add_row(
            f"{group.group.label} ({group.group.key})",
            f"{len(group.files):,}",
            humanize.naturalsize(group.total_bytes),
        )
    console.print(table)
    for reason, count in found.kept.most_common():
        console.print(f"{count:,} file(s) stay on the phone: {escape(reason)}")
    count = sum(len(g.files) for g in groups)
    if not count:
        console.print("[green]Nothing to delete.[/]")
        return
    if not execute_flag:
        console.print("[yellow]DRY RUN[/] — nothing deleted. Pass [bold]--execute[/] to apply.")
        return
    if not yes and not typer.confirm(
        f"Delete {count:,} file(s) from {found.phone.name}? This can't be undone."
    ):
        console.print("Aborted.")
        raise typer.Exit(code=1)
    with RichProgressReporter() as reporter:
        result = phone_space.free_space(found, [g.group.key for g in groups], reporter=reporter)
    for path, why in sorted(result.kept.items()):
        console.print(f"[yellow]Kept:[/] {escape(path)} ({escape(why)})")
    console.print(
        f"{result.deleted:,} deleted from the phone, {humanize.naturalsize(result.freed_bytes)} "
        f"freed, {len(result.kept):,} kept."
    )
    if result.stopped:
        console.print(f"[red]{escape(result.stopped)}[/]")
    if result.kept or result.stopped:
        raise typer.Exit(code=1)


@app.command("drives")
def drives_command(
    roots: list[Path] = typer.Argument(
        None, help="Library roots. Default: the libraries on all connected drives."
    ),
) -> None:
    """Show when the drives were last synced and checked, and how healthy they are."""
    found = roots or find_on_drives(disks.external_drives())
    for closed in plugged.closed_drives():
        text = f"{closed.name} is connected, but not open. The app's Backup page can open it."
        console.print(f"[yellow]{escape(text)}[/]")
    if not found:
        console.print("No library found on a connected drive. Pass its folder.")
        raise typer.Exit(code=1)
    facts = []
    for root in found:
        _require_dir(root)
        facts.append(care.look_at(root))
    now = datetime.now(UTC)
    table = Table()
    for column in ("Drive", "Files", "Last backup", "All files checked", "Condition"):
        table.add_column(column)
    for drive in facts:
        table.add_row(
            escape(f"{drive.name} ({drive.root})"),
            f"{drive.files:,}",
            care.in_words(drive.synced_at, now) if drive.synced_at else "not on record",
            care.in_words(drive.checked_at, now) if drive.checked_at else "—",
            escape(drive.health.text),
        )
    console.print(table)
    due = care.reminders(facts, now=now)
    for reminder in due:
        console.print(f"[{'red' if reminder.urgent else 'yellow'}]{escape(reminder.text)}[/]")
    if any(reminder.urgent for reminder in due):
        raise typer.Exit(code=1)


@app.command("history")
def history_command(
    roots: list[Path] = typer.Argument(
        None, help="Library roots. Default: the libraries on all connected drives."
    ),
    limit: int = typer.Option(20, "--limit", "-n", min=1, help="How many lines to show."),
) -> None:
    """Show what was done with the photos, newest first."""
    found = roots or find_on_drives(disks.external_drives())
    if not found:
        console.print("No library found on a connected drive. Pass its folder.")
        raise typer.Exit(code=1)
    for root in found:
        _require_dir(root)
    events = history.read(*found)
    for event in events[:limit]:
        when = event.at.astimezone().strftime("%Y-%m-%d %H:%M")
        text = escape(f"{when}  {event.text}")
        console.print(f"[yellow]{text}[/]" if event.problem else text, soft_wrap=True)
    if len(events) > limit:
        console.print(f"{len(events) - limit:,} older line(s). Use --limit to see more.")
    if not events:
        console.print("Nothing here yet.")


@app.command("eject")
def eject(
    roots: list[Path] = typer.Argument(
        None, help="Folders on the drives. Default: all connected drives with a library."
    ),
) -> None:
    """Close drives and stop them, so they can be unplugged. Says what still uses them."""
    if not plugged.available():
        console.print("[red]Error:[/] This works only on Linux. Use the file manager instead.")
        raise typer.Exit(code=1)
    found = roots or find_on_drives(disks.external_drives())
    if not found:
        console.print("No library found on a connected drive. Pass its folder.")
        raise typer.Exit(code=1)
    results = [plugged.take_out(root.resolve()) for root in found]
    for result in results:
        if result.safe:
            console.print(f"[green]You can unplug {escape(result.name)} now.[/]")
            continue
        used_by = f" It is used by {', and by '.join(result.users)}." if result.users else ""
        text = f"Don't unplug {result.name} yet. {result.problem}{used_by}"
        console.print(f"[red]{escape(text)}[/]")
    if not all(result.safe for result in results):
        raise typer.Exit(code=1)


@app.command("similar")
def similar_command(
    root: Path = typer.Argument(..., help="Library root, or a folder in it."),
) -> None:
    """List photos that look alike: copies in other sizes, and series of one view.

    Only lists them. To compare and delete them, use Clean, then Similar photos, in the app.
    """
    _require_dir(root)
    with RichProgressReporter() as reporter:
        report = similar.find_similar(find_root(root) or root, within=root, reporter=reporter)
    for number, group in enumerate(report.groups, start=1):
        console.print(f"[bold]Group {number}[/]: {group.note}")
        for member in group.members:
            size = f"{member.dimensions[0]}x{member.dimensions[1]}" if member.dimensions else "?"
            text = f"  {member.path} ({size}, {humanize.naturalsize(member.size)})"
            console.print(escape(text), soft_wrap=True)
    console.print(f"{len(report.groups):,} group(s) in {report.pictures:,} picture(s).")
    if report.unreadable:
        console.print(f"[yellow]{report.unreadable:,} picture(s) could not be read.[/]")


@app.command("menu-icon")
def menu_icon(
    remove_flag: bool = typer.Option(False, "--remove", help="Take the icon out of the menu."),
) -> None:
    """Add the app to the applications menu of a Linux desktop."""
    if remove_flag:
        console.print("Removed." if desktop.remove_from_menu() else "There was no icon.")
        return
    try:
        entry = desktop.add_to_menu()
    except OSError as exc:
        console.print(f"[red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc
    console.print(f"Added “Photo Organizer” to the applications menu ({escape(str(entry))}).")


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
        "Index updated: %d added, %d changed, %d moved, %d removed, %d failed (%.1fs)",
        result.added,
        result.updated,
        result.moved,
        result.removed,
        result.failed,
        result.duration_seconds,
    )
    unreadable = [f"{d}/" for d in result.unreadable_dirs] + result.failed_files
    if unreadable:
        _print_paths("[red]Could not be read (NOT protected by the index):[/]", unreadable)
        raise typer.Exit(code=1)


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
    if not index_exists(root):
        console.print(
            f"[red]Nothing was checked:[/] there are no recorded checksums for "
            f"{escape(str(root))} yet. Run [bold]photorganizer index update[/] first."
        )
        raise typer.Exit(code=1)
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
        _print_paths(
            "[red]Corrupted files detected:[/]", [c.relative_path for c in result.corrupted_files]
        )
    if result.unreadable_files:
        _print_paths("[red]Missing or unreadable files:[/]", result.unreadable_files)
    if result.corrupted_files or result.unreadable_files:
        raise typer.Exit(code=1)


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
        console.print(f"Last update: {_fmt_stats_dt(st.last_update)}")
    if st.last_verify:
        console.print(f"Last verify: {_fmt_stats_dt(st.last_verify)}")


# --- Sync commands -----------------------------------------------------------

sync_app = typer.Typer(help="Compare and reconcile two library roots (drive-to-drive backups).")
app.add_typer(sync_app, name="sync")


class SyncModeArg(Enum):
    additive = "additive"
    mirror = "mirror"


class ResolveArg(Enum):
    keep_a = "keep-a"
    keep_b = "keep-b"


class DeletedArg(Enum):
    ignore = "ignore"
    apply = "apply"
    restore = "restore"


def _to_sync_mode(mode: SyncModeArg) -> SyncMode:
    return "mirror" if mode is SyncModeArg.mirror else "additive"


_DIFF_GROUPS: tuple[DiffStatus, ...] = (
    "missing_in_b",
    "missing_in_a",
    "mismatch",
    "corrupt_a",
    "corrupt_b",
    "unreadable",
    "moved",
    "deleted_in_a",
    "deleted_in_b",
)
_GROUP_LABELS: dict[DiffStatus, str] = {
    "missing_in_b": "Missing in B",
    "missing_in_a": "Missing in A",
    "mismatch": "Mismatch",
    "corrupt_a": "Corrupt in A",
    "corrupt_b": "Corrupt in B",
    "unreadable": "Unreadable",
    "moved": "In a different folder",
    "deleted_in_a": "Deleted from A",
    "deleted_in_b": "Deleted from B",
}
_DETAIL_LIMIT = 20

_PLAN_ACTIONS: tuple[SyncAction, ...] = (
    "copy",
    "overwrite",
    "move",
    "quarantine",
    "needs_decision",
    "skip",
)
_ACTION_LABELS: dict[SyncAction, str] = {
    "copy": "Copy",
    "overwrite": "Overwrite",
    "move": "Rename in place",
    "quarantine": "Move to trash",
    "needs_decision": "Needs decision",
    "skip": "Skip",
}


def _entry_bytes(entry: DiffEntry) -> int:
    """The size of the present side (or ``entry.a`` when both sides exist)."""
    state = entry.a if entry.a is not None else entry.b
    return state.size if state is not None else 0


def _print_diff(diff: LibraryDiff, *, full: bool) -> None:
    summary = Table(title=escape(f"{diff.root_a}  <->  {diff.root_b}"))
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
    summary.add_row(
        "Identical",
        str(len(identical)),
        humanize.naturalsize(sum(e.a.size for e in identical if e.a is not None)),
    )
    console.print(summary)

    if diff.case_conflicts:
        console.print(
            f"[yellow]{len(diff.case_conflicts)} case conflict(s)[/] "
            "(paths differ only by letter case — copy is unsafe; rename manually):"
        )
        for conflict in diff.case_conflicts:
            console.print(f"  {escape(' / '.join(conflict.variants))}")

    unreadable_dirs = [
        f"{root / folder}/"
        for root, folders in (
            (diff.root_a, diff.unreadable_dirs_a),
            (diff.root_b, diff.unreadable_dirs_b),
        )
        for folder in folders
    ]
    if unreadable_dirs:
        _print_paths(
            f"[red]{len(unreadable_dirs)} folder(s) could not be read[/] — their contents are "
            f"unknown, not missing:",
            unreadable_dirs,
        )

    if diff.is_identical:
        console.print("[green]No differences.[/]")
    if not any_diff:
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
            path = entry.relative_path
            if entry.path_in_b is not None:
                path = f"{path}  (on B: {entry.path_in_b})"
            elif entry.unreadable_on:
                path = f"{path}  (on {' and '.join(entry.unreadable_on)})"
            detail.add_row(escape(path), size_a, size_b)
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
        "Sync summary: %d copied, %d overwritten, %d renamed, %d moved to trash, %d skipped, "
        "%d needing decision, %d failed (%.1fs)",
        report.copied,
        report.overwritten,
        report.moved,
        report.quarantined,
        report.skipped,
        report.needs_decision,
        report.failed,
        report.duration_seconds,
    )
    for library_root, op_id in report.trash_operations:
        what = "Removed files" if op_id.endswith("quarantine") else "Previous versions"
        console.print(
            f"[green]{what} are in the trash[/] (operation [bold]{op_id}[/]). "
            f"Undo with: [bold]photorganizer undo {shlex.quote(str(library_root))} {op_id}[/]"
        )
    if report.failed_files:
        _print_paths(
            "[red]Failed:[/]", [f"{f.relative_path}: {f.error}" for f in report.failed_files]
        )
    if report.unreadable:
        console.print(
            f"[red]{report.unreadable} file(s) could not be read[/] and are not backed up by "
            f"this sync — run 'sync compare' for the list."
        )


def _compare_or_exit(root_a: Path, root_b: Path, *, deep_verify: bool) -> LibraryDiff:
    """Run compare(), turning expected problems into a message and exit code 1."""
    _require_dir(root_a)
    _require_dir(root_b)
    try:
        with RichProgressReporter() as reporter:
            diff = compare(root_a, root_b, deep_verify=deep_verify, progress=reporter)
    except (SyncRootError, OSError) as exc:
        console.print(f"[red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc
    if not diff.complete:
        console.print("[red]Compare was cancelled; the result is incomplete.[/]")
        raise typer.Exit(code=1)
    return diff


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
    _print_diff(_compare_or_exit(root_a, root_b, deep_verify=deep_verify), full=full)


@sync_app.command("run")
def sync_run(
    root_a: Path = typer.Argument(..., help="First library root."),
    root_b: Path = typer.Argument(..., help="Second library root."),
    mode: SyncModeArg = typer.Option(
        SyncModeArg.additive, "--mode", help="additive (default) or mirror."
    ),
    allow_delete: bool = typer.Option(
        False, "--allow-delete", help="Mirror mode only: move B-only files to B's trash."
    ),
    execute_flag: bool = typer.Option(
        False, "--execute", help="Actually write. Without this, only the plan is shown."
    ),
    resolve: ResolveArg | None = typer.Option(
        None, "--resolve", help="Apply keep-a/keep-b to every mismatched/corrupt file."
    ),
    layout: ResolveArg | None = typer.Option(
        None,
        "--layout",
        help="Files both drives have in different folders: rename to match A's or B's layout.",
    ),
    deleted: DeletedArg = typer.Option(
        DeletedArg.ignore,
        "--deleted",
        help="Additive mode: files you cleaned/deduplicated on one drive — leave them (ignore), "
        "remove them from the other drive too (apply), or copy them back (restore).",
    ),
    deep_verify: bool = typer.Option(False, "--deep-verify", help="Re-hash to detect bitrot."),
    yes: bool = typer.Option(False, "--yes", help="Skip confirmation prompts (for scripts)."),
    force: bool = typer.Option(
        False,
        "--force",
        help="Run even if the plan looks like a mistake (mass removal, swapped drives, ...).",
    ),
) -> None:
    """Reconcile two library roots. Dry-run by default; pass --execute to write."""
    diff = _compare_or_exit(root_a, root_b, deep_verify=deep_verify)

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
                f"Apply --resolve {resolve.value} to {len(decidable)} mismatched/corrupt file(s)?"
            )
            if not proceed:
                console.print("Aborted.")
                raise typer.Exit(code=1)
        resolutions = dict.fromkeys(decidable, value)

    chosen_layout: Layout | None = None
    if layout is not None:
        chosen_layout = "keep_a" if layout is ResolveArg.keep_a else "keep_b"
    deletions: DeletionPolicy | None = None
    if deleted is not DeletedArg.ignore:
        deletions = "apply" if deleted is DeletedArg.apply else "restore"
    sync_plan = plan(
        diff,
        _to_sync_mode(mode),
        allow_delete=allow_delete,
        resolutions=resolutions,
        layout=chosen_layout,
        deletions=deletions,
    )
    _print_plan(sync_plan)

    moved = diff.counts["moved"]
    if moved and mode is SyncModeArg.additive and layout is None:
        console.print(
            f"[yellow]{moved} file(s) are on both drives but in different folders[/] — left as "
            "they are. Pass --layout keep-a|keep-b to match one drive's folders."
        )
    deleted_count = diff.counts["deleted_in_a"] + diff.counts["deleted_in_b"]
    if deleted_count and mode is SyncModeArg.additive and deletions is None:
        console.print(
            f"[yellow]{deleted_count} file(s) were deleted on one drive only[/] — left as they "
            "are. Pass --deleted apply|restore to decide."
        )
    unreadable = diff.counts["unreadable"] + len(diff.unreadable_dirs_a + diff.unreadable_dirs_b)
    if unreadable:
        console.print(
            f"[red]{unreadable} file(s)/folder(s) could not be read[/] and will not be synced — "
            "run 'sync compare' for the list, and consider checking the disk."
        )
    for risk in sync_plan.risks:
        console.print(f"[bold red]WARNING:[/] {escape(risk)}")

    if sync_plan.needs_decision:
        console.print(
            f"[yellow]{len(sync_plan.needs_decision)} file(s) need a decision[/] "
            "(mismatch/corruption) — resolve in the GUI, or pass "
            "--resolve keep-a|keep-b to apply one choice to all."
        )

    if not execute_flag:
        console.print("[yellow]DRY RUN[/] — nothing written. Pass [bold]--execute[/] to apply.")
        return

    if sync_plan.risks and not force:
        console.print(
            "[red]Nothing was done.[/] If this is really what you want, repeat with "
            "[bold]--force[/]."
        )
        raise typer.Exit(code=1)

    quarantine_count = sum(1 for i in sync_plan.items if i.action == "quarantine")
    if quarantine_count and not yes:
        proceed = typer.confirm(
            f"This will move {quarantine_count} file(s) that exist on only one drive to that "
            "drive's trash (undoable). Continue?"
        )
        if not proceed:
            console.print("Aborted.")
            raise typer.Exit(code=1)

    try:
        with RichProgressReporter() as reporter:
            report = execute(sync_plan, accept_risks=force, progress=reporter)
    except (SyncRootError, RiskyPlanError, InsufficientSpaceError, OSError) as exc:
        console.print(f"[red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc
    _log_sync_report(report)
    if report.failed or report.cancelled or unreadable:
        raise typer.Exit(code=1)


@sync_app.command("verify")
def sync_verify(
    root_a: Path = typer.Argument(..., help="First library root."),
    root_b: Path = typer.Argument(..., help="Second library root."),
    deep_verify: bool = typer.Option(False, "--deep-verify", help="Re-hash to detect bitrot."),
) -> None:
    """Check that both roots hold the same files. Exits 0 only if they do.

    Goes by the checksum recorded for each file, and reads only new or changed files. A file
    that went bad on the disk looks unchanged: add --deep-verify to read everything and find it.
    """
    diff = _compare_or_exit(root_a, root_b, deep_verify=deep_verify)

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
    unreadable = counts["unreadable"] + len(diff.unreadable_dirs_a + diff.unreadable_dirs_b)
    if unreadable:
        parts.append(f"{unreadable} unreadable")
    if counts["moved"]:
        parts.append(f"{counts['moved']} in a different folder")
    if counts["deleted_in_a"]:
        parts.append(f"{counts['deleted_in_a']} deleted from A")
    if counts["deleted_in_b"]:
        parts.append(f"{counts['deleted_in_b']} deleted from B")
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
    table = Table(title=escape(f"Trash — {root}"))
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
            _fmt_stats_dt(op.created_at),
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
        console.print(f"[red]Error:[/] {escape(str(exc))}")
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
        _print_paths("[red]Failed:[/]", report.failed_files)
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
