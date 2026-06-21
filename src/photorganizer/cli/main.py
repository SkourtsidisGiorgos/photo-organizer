"""Typer command-line interface wrapping :mod:`photorganizer.core`.

Subcommands map 1:1 to core operations. Destructive commands default to dry-run / no-delete
and print a clear banner; pass the documented flag to actually modify files. Logging is
configured once here with a rich handler; the core itself never prints.
"""

from __future__ import annotations

import logging
from pathlib import Path

import typer
from rich.console import Console

from photorganizer import __version__
from photorganizer.cli.progress import RichProgressReporter, log_result
from photorganizer.core import clean, convert
from photorganizer.core.dedupe import Dedupe
from photorganizer.core.organizer import DiskSpaceError, Organizer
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


@app.command()
def version() -> None:
    """Print the installed version."""
    console.print(f"photorganizer {__version__}")


@app.command()
def organize(
    source: Path = typer.Argument(..., help="Source directory containing photos."),
    dest: Path = typer.Argument(..., help="Destination root for YEAR/MM folders."),
    move: bool = typer.Option(False, "--move/--copy", help="Move files instead of copying."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without writing."),
    duplicates: DuplicatePolicy = typer.Option(
        DuplicatePolicy.SKIP, "--duplicates", help="How to handle name conflicts."
    ),
) -> None:
    """Sort media into <dest>/YEAR/MM/ by capture date."""
    _require_dir(source)
    organizer = Organizer(
        source, dest, move_files=move, dry_run=dry_run, duplicate_policy=duplicates
    )
    plan = organizer.plan()
    console.print(f"Planned {len(plan)} file(s).")
    if dry_run:
        console.print("[yellow]DRY RUN[/] — no files will be written.")
    try:
        with RichProgressReporter() as reporter:
            result = organizer.execute(plan, reporter)
    except DiskSpaceError as exc:
        console.print(f"[red]Error:[/] {exc}")
        raise typer.Exit(code=1) from exc
    log_result(logger, result)


@app.command()
def dedupe(
    directory: Path = typer.Argument(..., help="Directory to scan for duplicates."),
    delete: bool = typer.Option(False, "--delete", help="Actually delete duplicates."),
    workers: int | None = typer.Option(None, "--workers", help="Parallel hashing workers."),
    min_size: int = typer.Option(1024, "--min-size", help="Ignore files smaller than this."),
    confidence: float = typer.Option(0.95, "--confidence", help="Confidence threshold."),
    max_verify: int = typer.Option(1000, "--max-verify", help="Max files to content-verify."),
) -> None:
    """Find and (with --delete) remove byte-identical duplicate files."""
    _require_dir(directory)
    _dry_run_banner(delete)
    engine = Dedupe(
        directory,
        min_size=min_size,
        confidence_threshold=confidence,
        max_verify=max_verify,
        workers=workers,
    )
    groups = engine.find()
    console.print(f"Found {len(groups)} duplicate group(s).")
    with RichProgressReporter() as reporter:
        result = engine.apply(groups, delete=delete, reporter=reporter)
    log_result(logger, result)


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


if __name__ == "__main__":
    app()
