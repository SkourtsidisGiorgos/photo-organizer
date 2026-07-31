"""CLI tests for `photorganizer dedupe --interactive` (prompt 06)."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from photorganizer.cli import main
from photorganizer.core import dates

runner = CliRunner()


@pytest.fixture(autouse=True)
def _no_exiftool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)


def _seed_group(tmp_path: Path) -> tuple[Path, Path]:
    a = tmp_path / "a.jpg"
    b = tmp_path / "b.jpg"
    a.write_bytes(b"Z" * 4096)
    b.write_bytes(b"Z" * 4096)
    return a, b


def test_interactive_without_tty_falls_back_with_warning(tmp_path: Path) -> None:
    _seed_group(tmp_path)

    # CliRunner's stdin is never a TTY, so this exercises the fallback path directly.
    result = runner.invoke(main.app, ["dedupe", str(tmp_path), "--delete", "--interactive"])

    assert result.exit_code == 0
    assert "not a terminal" in result.output
    remaining = list(tmp_path.glob("*.jpg"))
    assert len(remaining) == 1  # automatic keep-rule still ran


def test_interactive_prompts_and_honors_chosen_keeper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = _seed_group(tmp_path)
    monkeypatch.setattr(main, "_stdin_is_tty", lambda: True)

    # Files tie on mtime, so the group is ordered by path: a.jpg is index 0, b.jpg is
    # index 1. Scripted input "1" overrides the auto-suggested keeper (index 0) and keeps
    # b.jpg instead.
    result = runner.invoke(
        main.app,
        ["dedupe", str(tmp_path), "--delete", "--interactive"],
        input="1\n",
    )

    assert result.exit_code == 0
    assert "Group 1 of 1" in result.output
    assert "[0]" in result.output and "[1]" in result.output
    assert not a.exists()
    assert b.exists()


def test_interactive_default_accepts_suggested_keeper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = _seed_group(tmp_path)
    monkeypatch.setattr(main, "_stdin_is_tty", lambda: True)

    # Empty input line -> accept the default (suggested keeper, index 0 = a.jpg).
    result = runner.invoke(
        main.app,
        ["dedupe", str(tmp_path), "--delete", "--interactive"],
        input="\n",
    )

    assert result.exit_code == 0
    assert a.exists()
    assert not b.exists()


def test_interactive_dry_run_deletes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = _seed_group(tmp_path)
    monkeypatch.setattr(main, "_stdin_is_tty", lambda: True)

    result = runner.invoke(
        main.app,
        ["dedupe", str(tmp_path), "--interactive"],
        input="0\n",
    )

    assert result.exit_code == 0
    assert "DRY RUN" in result.output
    assert a.exists() and b.exists()
