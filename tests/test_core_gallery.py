"""Tests for the gallery browsing model (prompt 08's `core/gallery.py`)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from PIL import Image

from photorganizer.core import gallery
from photorganizer.models import MediaKind


def _jpeg(path: Path, *, color: tuple[int, int, int] = (10, 20, 30)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (32, 32), color=color).save(path, "JPEG", quality=90)
    return path


@pytest.fixture
def library(tmp_path: Path) -> Path:
    """A small multi-year/month library with mixed image/RAW/video and loose files."""
    root = tmp_path / "library"
    _jpeg(root / "2022" / "05" / "a.jpg")
    _jpeg(root / "2022" / "05" / "b.jpg")
    _jpeg(root / "2023" / "01" / "c.jpg")
    (root / "2023" / "01" / "d.cr2").parent.mkdir(parents=True, exist_ok=True)
    (root / "2023" / "01" / "d.cr2").write_bytes(b"stub-raw")
    (root / "2023" / "07" / "e.mp4").parent.mkdir(parents=True, exist_ok=True)
    (root / "2023" / "07" / "e.mp4").write_bytes(b"stub-video")
    # Loose files that don't sit in a YEAR/MM shape.
    _jpeg(root / "loose.jpg")
    (root / "nested" / "not_year_month.jpg").parent.mkdir(parents=True, exist_ok=True)
    _jpeg(root / "nested" / "not_year_month.jpg")
    return root


# --- build_tree --------------------------------------------------------------------------


def test_build_tree_counts_years_and_months(library: Path) -> None:
    tree = gallery.build_tree(library)

    assert tree.total_count == 7
    assert tree.unorganized_count == 2

    by_year = {y.year: y for y in tree.years}
    assert by_year[2022].count == 2
    assert by_year[2023].count == 3

    months_2023 = {m.month: m.count for m in by_year[2023].months}
    assert months_2023 == {1: 2, 7: 1}


def test_build_tree_years_sorted_descending(library: Path) -> None:
    tree = gallery.build_tree(library)
    years = [y.year for y in tree.years]
    assert years == sorted(years, reverse=True)


def test_build_tree_missing_root_raises(tmp_path: Path) -> None:
    with pytest.raises(gallery.LibraryNotFoundError):
        gallery.build_tree(tmp_path / "does-not-exist")


def test_build_tree_empty_library(tmp_path: Path) -> None:
    root = tmp_path / "empty"
    root.mkdir()
    tree = gallery.build_tree(root)
    assert tree.total_count == 0
    assert tree.unorganized_count == 0
    assert tree.years == []


# --- build_entries -------------------------------------------------------------------------


def test_build_entries_all_matches_everything(library: Path) -> None:
    entries = gallery.build_entries(library, gallery.GalleryNode.all())
    assert len(entries) == 7


def test_build_entries_year_scopes_to_that_year(library: Path) -> None:
    entries = gallery.build_entries(library, gallery.GalleryNode.for_year(2023))
    assert {e.path.name for e in entries} == {"c.jpg", "d.cr2", "e.mp4"}


def test_build_entries_month_scopes_to_that_month(library: Path) -> None:
    entries = gallery.build_entries(library, gallery.GalleryNode.for_month(2022, 5))
    assert {e.path.name for e in entries} == {"a.jpg", "b.jpg"}


def test_build_entries_unorganized_captures_loose_files(library: Path) -> None:
    entries = gallery.build_entries(library, gallery.GalleryNode.unorganized())
    assert {e.path.name for e in entries} == {"loose.jpg", "not_year_month.jpg"}


def test_build_entries_resolves_dates(library: Path) -> None:
    entries = gallery.build_entries(library, gallery.GalleryNode.for_month(2022, 5))
    assert all(e.taken is not None for e in entries)
    assert all(e.date_source is not None for e in entries)


def test_build_entries_missing_root_raises(tmp_path: Path) -> None:
    with pytest.raises(gallery.LibraryNotFoundError):
        gallery.build_entries(tmp_path / "gone", gallery.GalleryNode.all())


def test_build_entries_cancellation_stops_early(library: Path) -> None:
    calls = {"n": 0}

    def is_cancelled() -> bool:
        calls["n"] += 1
        return calls["n"] > 1  # allow one file through, then stop

    entries = gallery.build_entries(library, gallery.GalleryNode.all(), is_cancelled=is_cancelled)
    assert len(entries) < 7


def test_build_entries_kind_classification(library: Path) -> None:
    entries = gallery.build_entries(library, gallery.GalleryNode.for_year(2023))
    by_name = {e.path.name: e.kind for e in entries}
    assert by_name["c.jpg"] is MediaKind.IMAGE
    assert by_name["d.cr2"] is MediaKind.RAW
    assert by_name["e.mp4"] is MediaKind.VIDEO


# --- filter_entries / sort_entries -----------------------------------------------------------


def test_filter_entries_by_kind(library: Path) -> None:
    entries = gallery.build_entries(library, gallery.GalleryNode.for_year(2023))
    only_raw = gallery.filter_entries(entries, kind=MediaKind.RAW)
    assert [e.path.name for e in only_raw] == ["d.cr2"]


def test_filter_entries_by_name_contains_case_insensitive(library: Path) -> None:
    entries = gallery.build_entries(library, gallery.GalleryNode.all())
    matches = gallery.filter_entries(entries, name_contains="LOOSE")
    assert [e.path.name for e in matches] == ["loose.jpg"]


def test_filter_entries_no_filters_returns_everything(library: Path) -> None:
    entries = gallery.build_entries(library, gallery.GalleryNode.all())
    assert gallery.filter_entries(entries) == entries


def test_sort_entries_by_filename() -> None:
    entries = [
        gallery.GalleryEntry(Path("b.jpg"), MediaKind.IMAGE, 1, None, None),
        gallery.GalleryEntry(Path("a.jpg"), MediaKind.IMAGE, 1, None, None),
    ]
    sorted_entries = gallery.sort_entries(entries, "filename")
    assert [e.path.name for e in sorted_entries] == ["a.jpg", "b.jpg"]


def test_sort_entries_by_taken_date_undated_last() -> None:
    dated = gallery.GalleryEntry(
        Path("dated.jpg"), MediaKind.IMAGE, 1, datetime(2020, 1, 1), "exif"
    )
    undated = gallery.GalleryEntry(Path("undated.jpg"), MediaKind.IMAGE, 1, None, None)
    newer = gallery.GalleryEntry(
        Path("newer.jpg"), MediaKind.IMAGE, 1, datetime(2021, 1, 1), "exif"
    )

    sorted_entries = gallery.sort_entries([undated, newer, dated], "taken")
    assert [e.path.name for e in sorted_entries] == ["dated.jpg", "newer.jpg", "undated.jpg"]


# --- GalleryNode ----------------------------------------------------------------------------


def test_gallery_node_factories_and_equality() -> None:
    assert gallery.GalleryNode.all() == gallery.GalleryNode(kind="all")
    assert gallery.GalleryNode.for_year(2023) == gallery.GalleryNode(kind="year", year=2023)
    assert gallery.GalleryNode.for_month(2023, 7) == gallery.GalleryNode(
        kind="month", year=2023, month=7
    )
    assert gallery.GalleryNode.unorganized() == gallery.GalleryNode(kind="unorganized")
    # Hashable, so usable as e.g. a dict key / Qt item data round trip.
    hash(gallery.GalleryNode.all())
