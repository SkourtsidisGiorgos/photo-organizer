"""CLI tests for `photorganizer sync` (prompt 03): compare / run / verify."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from photorganizer.cli.main import app

runner = CliRunner()


def _two_libs(tmp_path: Path) -> tuple[Path, Path]:
    a = tmp_path / "a"
    b = tmp_path / "b"
    (a / "sub").mkdir(parents=True)
    (b / "sub").mkdir(parents=True)
    (a / "common.jpg").write_bytes(b"same-bytes-everywhere")
    (b / "common.jpg").write_bytes(b"same-bytes-everywhere")
    (a / "only_a.jpg").write_bytes(b"a-exclusive-content")
    (b / "sub" / "only_b.jpg").write_bytes(b"b-exclusive-content")
    (a / "diverged.jpg").write_bytes(b"version-from-drive-A")
    (b / "diverged.jpg").write_bytes(b"version-from-drive-B!")
    return a, b


def test_sync_help_lists_subcommands() -> None:
    result = runner.invoke(app, ["sync", "--help"])
    assert result.exit_code == 0
    for cmd in ("compare", "run", "verify"):
        assert cmd in result.output


def test_compare_shows_seeded_differences(tmp_path: Path) -> None:
    a, b = _two_libs(tmp_path)
    result = runner.invoke(app, ["sync", "compare", str(a), str(b)])

    assert result.exit_code == 0
    assert "Missing in B" in result.output
    assert "Missing in A" in result.output
    assert "Mismatch" in result.output
    assert "only_a.jpg" in result.output
    assert "sub/only_b.jpg" in result.output
    assert "diverged.jpg" in result.output
    # Compare never writes.
    assert not (b / "only_a.jpg").exists()
    assert not (a / "sub" / "only_b.jpg").exists()


def test_compare_identical_reports_no_differences(tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "x.jpg").write_bytes(b"same")
    (b / "x.jpg").write_bytes(b"same")

    result = runner.invoke(app, ["sync", "compare", str(a), str(b)])
    assert result.exit_code == 0
    assert "No differences" in result.output


def test_run_dry_run_writes_nothing(tmp_path: Path) -> None:
    a, b = _two_libs(tmp_path)
    result = runner.invoke(app, ["sync", "run", str(a), str(b)])

    assert result.exit_code == 0
    assert "DRY RUN" in result.output
    assert "need a decision" in result.output
    assert not (b / "only_a.jpg").exists()
    assert not (a / "sub" / "only_b.jpg").exists()


def test_run_execute_additive_copies_but_leaves_mismatch_pending(tmp_path: Path) -> None:
    a, b = _two_libs(tmp_path)
    result = runner.invoke(app, ["sync", "run", str(a), str(b), "--execute"])

    assert result.exit_code == 0
    assert (b / "only_a.jpg").read_bytes() == b"a-exclusive-content"
    assert (a / "sub" / "only_b.jpg").read_bytes() == b"b-exclusive-content"
    # Mismatch untouched without a resolution.
    assert (a / "diverged.jpg").read_bytes() == b"version-from-drive-A"
    assert (b / "diverged.jpg").read_bytes() == b"version-from-drive-B!"


def test_run_execute_with_resolve_keep_a_reconciles_mismatch(tmp_path: Path) -> None:
    a, b = _two_libs(tmp_path)
    result = runner.invoke(
        app,
        ["sync", "run", str(a), str(b), "--execute", "--resolve", "keep-a", "--yes"],
    )

    assert result.exit_code == 0
    assert (b / "diverged.jpg").read_bytes() == b"version-from-drive-A"


def test_run_mirror_allow_delete_requires_confirmation(tmp_path: Path) -> None:
    a, b = _two_libs(tmp_path)
    result = runner.invoke(
        app,
        ["sync", "run", str(a), str(b), "--mode", "mirror", "--allow-delete", "--execute"],
        input="n\n",
    )
    assert result.exit_code != 0
    assert (b / "sub" / "only_b.jpg").exists()  # declined -> nothing quarantined


def test_run_mirror_allow_delete_yes_skips_prompt(tmp_path: Path) -> None:
    a, b = _two_libs(tmp_path)
    result = runner.invoke(
        app,
        [
            "sync",
            "run",
            str(a),
            str(b),
            "--mode",
            "mirror",
            "--allow-delete",
            "--execute",
            "--yes",
        ],
    )
    assert result.exit_code == 0
    assert not (b / "sub" / "only_b.jpg").exists()
    assert (b / "diverged.jpg").read_bytes() == b"version-from-drive-A"  # mirror auto-resolves


def test_verify_reports_different_and_nonzero_exit(tmp_path: Path) -> None:
    a, b = _two_libs(tmp_path)
    result = runner.invoke(app, ["sync", "verify", str(a), str(b)])

    assert result.exit_code == 1
    assert "DIFFERENT" in result.output


def test_verify_reports_identical_after_full_reconciliation(tmp_path: Path) -> None:
    a, b = _two_libs(tmp_path)
    runner.invoke(
        app,
        ["sync", "run", str(a), str(b), "--mode", "mirror", "--allow-delete", "--execute", "--yes"],
    )

    result = runner.invoke(app, ["sync", "verify", str(a), str(b)])
    assert result.exit_code == 0
    assert "IDENTICAL" in result.output
