"""CLI tests for `photorganizer import` (prompt 04)."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from photorganizer.cli.main import app
from photorganizer.core import index

runner = CliRunner()


def _seeded_library(tmp_path: Path) -> Path:
    lib = tmp_path / "library"
    (lib / "2021" / "07").mkdir(parents=True)
    (lib / "2021" / "07" / "vacation.jpg").write_bytes(b"already-here-bytes")
    index.update(lib)
    return lib


def test_import_help() -> None:
    result = runner.invoke(app, ["import", "--help"])
    assert result.exit_code == 0
    assert "source" in result.output.lower()


def test_dry_run_shows_plan_and_writes_nothing(tmp_path: Path) -> None:
    lib = _seeded_library(tmp_path)
    source = tmp_path / "card"
    source.mkdir()
    (source / "new_photo.jpg").write_bytes(b"brand-new-content")
    (source / "renamed_dup.jpg").write_bytes(b"already-here-bytes")  # same as library, diff name

    result = runner.invoke(app, ["import", str(source), str(lib)])

    assert result.exit_code == 0
    assert "DRY RUN" in result.output
    assert "New" in result.output
    assert "Already in library" in result.output
    # Nothing copied.
    assert not any(lib.rglob("new_photo.jpg"))


def test_execute_copies_new_and_skips_already_imported(tmp_path: Path) -> None:
    lib = _seeded_library(tmp_path)
    source = tmp_path / "card"
    source.mkdir()
    (source / "new_photo.jpg").write_bytes(b"brand-new-content")
    (source / "renamed_dup.jpg").write_bytes(b"already-here-bytes")

    result = runner.invoke(app, ["import", str(source), str(lib), "--execute"])

    assert result.exit_code == 0
    assert "Source not modified" in " ".join(result.output.split())  # it can be wrapped
    landed = list(lib.rglob("new_photo.jpg"))
    assert len(landed) == 1
    assert landed[0].read_bytes() == b"brand-new-content"
    # The renamed duplicate did not get copied under its source name.
    assert not any(lib.rglob("renamed_dup.jpg"))
    # Source is untouched.
    assert (source / "new_photo.jpg").read_bytes() == b"brand-new-content"


def test_reimporting_same_source_imports_zero(tmp_path: Path) -> None:
    lib = _seeded_library(tmp_path)
    source = tmp_path / "card"
    source.mkdir()
    (source / "photo.jpg").write_bytes(b"fresh-off-the-card")

    runner.invoke(app, ["import", str(source), str(lib), "--execute"])
    result = runner.invoke(app, ["import", str(source), str(lib), "--execute"])

    assert result.exit_code == 0
    assert "Nothing new to import" in result.output


def test_overlap_refused(tmp_path: Path) -> None:
    lib = _seeded_library(tmp_path)
    result = runner.invoke(app, ["import", str(lib), str(lib)])
    assert result.exit_code == 1
    assert "overlap" in result.output.lower()


def test_zero_supported_files_is_friendly(tmp_path: Path) -> None:
    lib = _seeded_library(tmp_path)
    source = tmp_path / "card"
    source.mkdir()
    (source / "readme.txt").write_text("not a photo")

    result = runner.invoke(app, ["import", str(source), str(lib)])
    assert result.exit_code == 0
    assert "No supported" in result.output


def test_unreadable_source_file_skipped_without_aborting_the_scan(tmp_path: Path) -> None:
    """A file that can't even be hashed during planning is reported, not fatal."""
    lib = _seeded_library(tmp_path)
    source = tmp_path / "card"
    source.mkdir()
    (source / "readable.jpg").write_bytes(b"fine-content")
    (source / "locked.jpg").write_bytes(b"cant-read-me")

    (source / "locked.jpg").chmod(0)
    try:
        result = runner.invoke(app, ["import", str(source), str(lib), "--execute"])
    finally:
        (source / "locked.jpg").chmod(0o644)

    assert result.exit_code == 0
    assert "could not be read" in result.output.lower()
    assert any(lib.rglob("readable.jpg"))
