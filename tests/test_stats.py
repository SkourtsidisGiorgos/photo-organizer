"""Tests for the library dashboard/health report (prompt 07)."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from photorganizer.core import index as index_module
from photorganizer.core import stats


@pytest.fixture
def seeded_library(make_jpeg: callable, tmp_path: Path) -> Path:
    """A small library with planted problems: no-EXIF file, misplaced file, duplicate pair.

    Structure (all under ``tmp_path``):
        2020/05/correct.jpg      -- EXIF 2020-05-01, correctly placed
        2020/05/misplaced.jpg    -- EXIF 2019-03-01, but sits in the 2020/05 folder
        2020/05/noexif.jpg       -- no EXIF -> filesystem date (low confidence)
        2020/05/dup_a.jpg        -- byte-identical to dup_b.jpg (duplicate pair)
        2020/05/dup_b.jpg
        notes.txt                -- foreign (unsupported) file
    """
    lib = tmp_path
    make_jpeg(lib / "2020" / "05" / "correct.jpg", dt=datetime(2020, 5, 1), color=(10, 10, 10))
    make_jpeg(lib / "2020" / "05" / "misplaced.jpg", dt=datetime(2019, 3, 1), color=(20, 20, 20))
    make_jpeg(lib / "2020" / "05" / "noexif.jpg", dt=None, color=(30, 30, 30))

    dup_a = lib / "2020" / "05" / "dup_a.jpg"
    make_jpeg(dup_a, dt=datetime(2020, 5, 2), color=(40, 40, 40))
    dup_b = lib / "2020" / "05" / "dup_b.jpg"
    dup_b.write_bytes(dup_a.read_bytes())

    (lib / "notes.txt").write_text("not a photo")
    return lib


def test_no_index_uses_live_scan(seeded_library: Path) -> None:
    """Without an index, generate_report falls back to a live scan and says so."""
    report = stats.generate_report(seeded_library)

    assert report.source == "scan"
    assert report.complete is True
    assert report.inventory.total_files == 5  # 5 supported files; notes.txt excluded
    assert not report.duplicates.available
    assert report.duplicates.note is not None
    assert report.storage.index_present is False


def test_index_backed_report_flags_planted_problems(seeded_library: Path) -> None:
    """With an index built, the report is index-backed and flags every planted problem."""
    index_module.update(seeded_library)
    report = stats.generate_report(seeded_library)

    assert report.source == "index"
    assert report.inventory.total_files == 5
    assert report.inventory.total_bytes > 0

    # Misplaced: only misplaced.jpg and noexif.jpg don't belong in 2020/05 given their
    # resolved dates (noexif.jpg's filesystem mtime is "now", not May 2020).
    assert report.structure.misplaced_count == 2
    assert "2020/05/misplaced.jpg" in report.structure.misplaced_examples
    assert "2020/05/noexif.jpg" in report.structure.misplaced_examples

    # Foreign file: notes.txt.
    assert report.structure.foreign_count == 1
    assert report.structure.foreign_examples == ["notes.txt"]

    # No-EXIF file -> filesystem date source, counted as low-confidence.
    assert report.dates.by_source.get("filesystem") == 1
    assert report.dates.by_source.get("exif") == 4
    assert report.dates.low_confidence_count == 1
    assert "2020/05/noexif.jpg" in report.dates.low_confidence_examples
    assert report.dates.unresolved_count == 0

    # Duplicate pair: one group, one reclaimable duplicate.
    assert report.duplicates.available is True
    assert report.duplicates.group_count == 1
    assert report.duplicates.duplicate_file_count == 1
    assert report.duplicates.reclaimable_bytes > 0

    # Storage health: index freshly built, nothing pending, never verified.
    assert report.storage.index_present is True
    assert report.storage.index_stale is False
    assert report.storage.pending_files == 0
    assert report.storage.never_verified_count == 5
    assert report.storage.last_index_update is not None

    # Inventory: 2019's misplaced file and 2020's three correctly-dated files each get
    # their own year bucket from the file's *actual* (resolved) date, not its folder;
    # noexif.jpg's filesystem-mtime date lands in whatever year "now" is.
    years = {y.year: y.count for y in report.inventory.by_year}
    assert years[2019] == 1
    assert years[2020] == 3
    assert sum(years.values()) == 5
    assert report.inventory.oldest_taken is not None
    assert report.inventory.oldest_taken.year == 2019


def test_by_kind_and_suffix_breakdown(seeded_library: Path) -> None:
    index_module.update(seeded_library)
    report = stats.generate_report(seeded_library)

    assert len(report.inventory.by_kind) == 1
    assert report.inventory.by_kind[0].kind == "image"
    assert report.inventory.by_kind[0].count == 5

    assert len(report.inventory.by_suffix) == 1
    assert report.inventory.by_suffix[0].suffix == ".jpg"
    assert report.inventory.by_suffix[0].count == 5


def test_month_breakdown_has_all_twelve_months_as_gaps(seeded_library: Path) -> None:
    index_module.update(seeded_library)
    report = stats.generate_report(seeded_library)

    year_2020 = next(y for y in report.inventory.by_year if y.year == 2020)
    assert len(year_2020.months) == 12
    assert [m.month for m in year_2020.months] == list(range(1, 13))
    may = year_2020.months[4]
    assert may.count == 3
    jan = year_2020.months[0]
    assert jan.count == 0


def test_suspicious_dates_excluded_from_range_but_flagged(
    make_jpeg: callable, tmp_path: Path
) -> None:
    """A bad-EXIF (pre-1990) date doesn't skew the range, but is flagged in date health."""
    make_jpeg(tmp_path / "2020" / "01" / "normal.jpg", dt=datetime(2020, 1, 1))
    make_jpeg(tmp_path / "1975" / "01" / "bad_exif.jpg", dt=datetime(1975, 1, 1))
    index_module.update(tmp_path)

    report = stats.generate_report(tmp_path)

    assert report.inventory.oldest_taken is not None
    assert report.inventory.oldest_taken.year == 2020  # 1975 excluded from the range
    assert report.dates.suspicious_count == 1
    assert "1975/01/bad_exif.jpg" in report.dates.suspicious_examples
    # Suspicious files are also excluded from the year/month breakdown entirely.
    assert all(y.year != 1975 for y in report.inventory.by_year)
    # ...and from the misplaced-files check (we can't judge placement against a bad date).
    assert "1975/01/bad_exif.jpg" not in report.structure.misplaced_examples


def test_empty_library(tmp_path: Path) -> None:
    report = stats.generate_report(tmp_path)

    assert report.inventory.total_files == 0
    assert report.inventory.by_year == []
    assert report.inventory.oldest_taken is None
    assert report.structure.misplaced_count == 0
    assert report.structure.foreign_count == 0


def test_json_round_trip(seeded_library: Path) -> None:
    index_module.update(seeded_library)
    report = stats.generate_report(seeded_library)

    data = stats.report_to_dict(report)
    # Must be plain-JSON-serializable (no datetimes, bytes, etc. left over).
    text = json.dumps(data)
    reloaded = stats.report_from_dict(json.loads(text))

    assert reloaded == report


def test_write_json_report_round_trips_via_disk(seeded_library: Path, tmp_path: Path) -> None:
    index_module.update(seeded_library)
    report = stats.generate_report(seeded_library)

    out = tmp_path / "out" / "report.json"
    stats.write_json_report(report, out)

    reloaded = stats.report_from_dict(json.loads(out.read_text(encoding="utf-8")))
    assert reloaded == report


def test_write_markdown_report_is_readable(seeded_library: Path, tmp_path: Path) -> None:
    index_module.update(seeded_library)
    report = stats.generate_report(seeded_library)

    out = tmp_path / "out" / "report.md"
    stats.write_markdown_report(report, out)

    text = out.read_text(encoding="utf-8")
    assert text.startswith("# Library report")
    assert "## Inventory" in text
    assert "## Structure health" in text
    assert "## Date health" in text
    assert "## Storage health" in text
    assert "## Duplicate estimate" in text


def test_generate_report_does_not_write_anything(seeded_library: Path) -> None:
    """generate_report is pure computation — it must never touch the filesystem."""
    before = {p: p.stat().st_mtime_ns for p in seeded_library.rglob("*") if p.is_file()}
    stats.generate_report(seeded_library)
    after = {p: p.stat().st_mtime_ns for p in seeded_library.rglob("*") if p.is_file()}
    assert before == after
    # And no index/state directory was created as a side effect.
    assert not (seeded_library / ".photorganizer").exists()


def test_misplaced_is_judged_by_the_template_in_use(make_jpeg: callable, tmp_path: Path) -> None:
    make_jpeg(tmp_path / "2020/May/right.jpg", dt=datetime(2020, 5, 1))
    make_jpeg(tmp_path / "2020/05/wrong.jpg", dt=datetime(2020, 5, 1))

    report = stats.generate_report(tmp_path, template="{year}/{month_name}")

    assert report.structure.misplaced_examples == ["2020/05/wrong.jpg"]


def test_files_deleted_since_the_index_make_it_stale(seeded_library: Path) -> None:
    index_module.update(seeded_library)
    assert not stats.generate_report(seeded_library).storage.index_stale
    (seeded_library / "2020/05/dup_b.jpg").unlink()
    report = stats.generate_report(seeded_library)
    assert (report.storage.pending_files, report.storage.index_stale) == (1, True)


def test_albums_screenshots_and_chats_are_not_misplaced(
    make_jpeg: callable, tmp_path: Path
) -> None:
    for name in (
        "2020/05/Rome/a.jpg",
        "Screenshots/2020/05/b.jpg",
        "Chats/Viber/2020/c.jpg",
        "2020/06/Rome/other month.jpg",
    ):
        make_jpeg(tmp_path / name, dt=datetime(2020, 5, 1))

    report = stats.generate_report(tmp_path)

    assert report.structure.misplaced_examples == ["2020/06/Rome/other month.jpg"]
