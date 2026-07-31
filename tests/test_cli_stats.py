"""CLI tests for `photorganizer stats` (prompt 07)."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from typer.testing import CliRunner

from photorganizer.cli.main import app
from photorganizer.core import index as index_module
from photorganizer.core import stats

runner = CliRunner()


def _seed(make_jpeg: callable, root: Path) -> None:
    make_jpeg(root / "2021" / "07" / "a.jpg", dt=datetime(2021, 7, 9))
    make_jpeg(root / "2021" / "07" / "b.jpg", dt=None)  # filesystem date -> low confidence


def test_stats_rich_summary(make_jpeg: callable, tmp_path: Path) -> None:
    _seed(make_jpeg, tmp_path)
    result = runner.invoke(app, ["stats", str(tmp_path)])

    assert result.exit_code == 0
    assert "By kind" in result.output
    assert "By year" in result.output
    assert "Health" in result.output
    assert "live scan" in result.output  # no index built yet


def test_stats_json_output_is_parseable(make_jpeg: callable, tmp_path: Path) -> None:
    _seed(make_jpeg, tmp_path)
    index_module.update(tmp_path)

    result = runner.invoke(app, ["stats", str(tmp_path), "--json"])
    assert result.exit_code == 0

    # Assert on stdout alone, not the merged `.output` — a log line on stdout would corrupt
    # real-world piping (e.g. `photorganizer stats . --json | jq`) even though `.output`
    # (which interleaves stdout+stderr) would still happen to parse in some orderings.
    data = json.loads(result.stdout)
    report = stats.report_from_dict(data)
    assert report.inventory.total_files == 2
    assert report.source == "index"


def test_stats_output_writes_markdown(make_jpeg: callable, tmp_path: Path) -> None:
    _seed(make_jpeg, tmp_path)
    out = tmp_path / "report.md"

    result = runner.invoke(app, ["stats", str(tmp_path), "--output", str(out)])

    assert result.exit_code == 0
    assert out.exists()
    text = out.read_text(encoding="utf-8")
    assert text.startswith("# Library report")


def test_stats_output_writes_json(make_jpeg: callable, tmp_path: Path) -> None:
    _seed(make_jpeg, tmp_path)
    out = tmp_path / "report.json"

    result = runner.invoke(app, ["stats", str(tmp_path), "--output", str(out)])

    assert result.exit_code == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    report = stats.report_from_dict(data)
    assert report.inventory.total_files == 2


def test_stats_requires_existing_directory(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    result = runner.invoke(app, ["stats", str(missing)])
    assert result.exit_code != 0
