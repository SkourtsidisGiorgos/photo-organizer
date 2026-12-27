"""Tests for the unified duplicate engine (prompt 04) and interactive review (prompt 06)."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import pytest

from photorganizer.core.dedupe import (
    Dedupe,
    GroupSelection,
    MemberInfo,
    ReviewGroup,
    _parse_base_and_sequence,
    apply_review,
    choose_keeper,
)


def _write(path: Path, data: bytes, *, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


# Content large enough to clear the default 1024-byte min-size floor.
_BLOB_A = b"A" * 4096
_BLOB_B = b"B" * 4096


def test_exact_duplicates_grouped_and_kept_oldest(tmp_path: Path) -> None:
    _write(tmp_path / "first.jpg", _BLOB_A, mtime=1000)
    _write(tmp_path / "copy.jpg", _BLOB_A, mtime=2000)

    groups = Dedupe(tmp_path).find()

    assert len(groups) == 1
    group = groups[0]
    assert group.keep.path.name == "first.jpg"  # oldest mtime kept
    assert [d.path.name for d in group.duplicates] == ["copy.jpg"]


def test_unique_files_not_grouped(tmp_path: Path) -> None:
    _write(tmp_path / "a.jpg", _BLOB_A)
    _write(tmp_path / "b.jpg", _BLOB_B)

    assert Dedupe(tmp_path).find() == []


def test_same_size_different_content_not_duplicates(tmp_path: Path) -> None:
    # Same byte length, different content -> must NOT be grouped (content hash differs).
    _write(tmp_path / "x.jpg", b"X" * 4096)
    _write(tmp_path / "y.jpg", b"Y" * 4096)

    assert Dedupe(tmp_path).find() == []


def test_burst_sequence_with_distinct_content_protected(tmp_path: Path) -> None:
    # The legacy bug: IMG_0001/0002 collapse to one base_name and, when equal size, were
    # deleted without reading content. Distinct content must keep them all.
    _write(tmp_path / "IMG_0001.jpg", b"1" * 4096, mtime=1000)
    _write(tmp_path / "IMG_0002.jpg", b"2" * 4096, mtime=1001)
    _write(tmp_path / "IMG_0003.jpg", b"3" * 4096, mtime=1002)

    groups = Dedupe(tmp_path).find()

    assert groups == []
    assert (tmp_path / "IMG_0001.jpg").exists()


def test_hard_links_not_treated_as_duplicates(tmp_path: Path) -> None:
    original = _write(tmp_path / "orig.jpg", _BLOB_A)
    link = tmp_path / "hardlink.jpg"
    os.link(original, link)  # same inode

    groups = Dedupe(tmp_path).find()

    assert groups == []  # one inode -> one logical file, no duplicate


def test_apply_dry_run_deletes_nothing(tmp_path: Path) -> None:
    _write(tmp_path / "a.jpg", _BLOB_A, mtime=1000)
    dup = _write(tmp_path / "b.jpg", _BLOB_A, mtime=2000)

    engine = Dedupe(tmp_path)
    result = engine.apply(engine.find(), delete=False)

    assert dup.exists()
    assert result.processed == 1  # reported as "would delete"


def test_apply_delete_removes_duplicates_keeps_one(tmp_path: Path) -> None:
    keep = _write(tmp_path / "a.jpg", _BLOB_A, mtime=1000)
    dup1 = _write(tmp_path / "b.jpg", _BLOB_A, mtime=2000)
    dup2 = _write(tmp_path / "c.jpg", _BLOB_A, mtime=3000)

    engine = Dedupe(tmp_path)
    result = engine.apply(engine.find(), delete=True)

    assert keep.exists()
    assert not dup1.exists() and not dup2.exists()
    assert result.processed == 2
    assert result.total_bytes == 2 * len(_BLOB_A)


def test_min_size_floor_skips_tiny_files(tmp_path: Path) -> None:
    _write(tmp_path / "a.jpg", b"tiny")
    _write(tmp_path / "b.jpg", b"tiny")

    assert Dedupe(tmp_path, min_size=1024).find() == []


def test_parse_base_and_sequence() -> None:
    assert _parse_base_and_sequence("photo_2.jpg") == ("photo.jpg", 2)
    assert _parse_base_and_sequence("photo (3).jpg") == ("photo.jpg", 3)
    assert _parse_base_and_sequence("plain.jpg") == ("plain.jpg", 0)


# --- Interactive review (prompt 06) ---------------------------------------------------


def test_enrich_attaches_metadata_without_touching_files(tmp_path: Path) -> None:
    keep = _write(tmp_path / "a.jpg", _BLOB_A, mtime=1000)
    dup = _write(tmp_path / "b.jpg", _BLOB_A, mtime=2000)

    engine = Dedupe(tmp_path)
    groups = engine.find()
    review = engine.enrich(groups)

    assert len(review) == 1
    group = review[0]
    assert [m.path for m in group.members] == [keep, dup]
    assert group.suggested_keeper == 0
    assert all(m.size == len(_BLOB_A) for m in group.members)
    # Not real JPEGs, so dimensions can't be read — must degrade gracefully, not raise.
    assert all(m.dimensions is None for m in group.members)
    assert all(m.taken is not None and m.date_source for m in group.members)
    # Enrichment is read-only.
    assert keep.exists() and dup.exists()


def _fake_review_group(sizes: list[int]) -> ReviewGroup:
    """Build a `ReviewGroup` with synthetic members, without touching disk."""
    members = [
        MemberInfo(
            path=Path(f"f{i}.jpg"),
            size=size,
            dimensions=None,
            taken=datetime(2020, 1, 1 + i),
            date_source="now",
        )
        for i, size in enumerate(sizes)
    ]
    return ReviewGroup(members=members, suggested_keeper=0, confidence=1.0)


def test_group_selection_default_keeps_only_suggested() -> None:
    group = _fake_review_group([10, 10, 10])

    selection = GroupSelection.default_for(group)

    assert selection.kept == {0}
    assert [m.path.name for m in selection.to_delete(group)] == ["f1.jpg", "f2.jpg"]


def test_group_selection_empty_means_keep_all() -> None:
    group = _fake_review_group([10, 10, 10])
    selection = GroupSelection(kept=set())
    assert selection.to_delete(group) == []


def test_choose_keeper_bulk_strategies() -> None:
    group = ReviewGroup(
        members=[
            MemberInfo(
                path=Path("small_old.jpg"),
                size=10,
                dimensions=None,
                taken=datetime(2019, 1, 1),
                date_source="exif",
            ),
            MemberInfo(
                path=Path("large_new.jpg"),
                size=1000,
                dimensions=None,
                taken=datetime(2023, 1, 1),
                date_source="exif",
            ),
        ],
        suggested_keeper=0,
        confidence=1.0,
    )
    assert choose_keeper(group, "suggested") == 0
    assert choose_keeper(group, "oldest") == 0
    assert choose_keeper(group, "newest") == 1
    assert choose_keeper(group, "largest") == 1


def test_apply_review_deletes_exactly_the_non_kept_members(tmp_path: Path) -> None:
    keep = _write(tmp_path / "a.jpg", _BLOB_A, mtime=1000)
    dup1 = _write(tmp_path / "b.jpg", _BLOB_A, mtime=2000)
    dup2 = _write(tmp_path / "c.jpg", _BLOB_A, mtime=3000)

    engine = Dedupe(tmp_path)
    review = engine.enrich(engine.find())
    assert len(review) == 1

    # Override the keeper: keep dup2 (index 2) instead of the auto-suggested keep (index 0).
    selection = GroupSelection.keeping_only(2)
    result = apply_review(tmp_path, review, [selection], delete=True)

    assert not keep.exists()
    assert not dup1.exists()
    assert dup2.exists()
    assert result.processed == 2
    assert result.operation_id is not None


def test_apply_review_dry_run_deletes_nothing(tmp_path: Path) -> None:
    keep = _write(tmp_path / "a.jpg", _BLOB_A, mtime=1000)
    dup = _write(tmp_path / "b.jpg", _BLOB_A, mtime=2000)

    engine = Dedupe(tmp_path)
    review = engine.enrich(engine.find())
    selection = GroupSelection.default_for(review[0])

    result = apply_review(tmp_path, review, [selection], delete=False)

    assert keep.exists() and dup.exists()
    assert result.processed == 1
    assert result.operation_id is None


def test_apply_review_keep_all_skips_group_entirely(tmp_path: Path) -> None:
    keep = _write(tmp_path / "a.jpg", _BLOB_A, mtime=1000)
    dup = _write(tmp_path / "b.jpg", _BLOB_A, mtime=2000)

    engine = Dedupe(tmp_path)
    review = engine.enrich(engine.find())
    selection = GroupSelection(kept=set())  # user unchecked every member

    result = apply_review(tmp_path, review, [selection], delete=True)

    assert keep.exists() and dup.exists()
    assert result.processed == 0
    assert result.operation_id is None


def test_apply_review_undo_restores_exactly_the_trashed_files(tmp_path: Path) -> None:
    from photorganizer.core import trash

    keep = _write(tmp_path / "a.jpg", _BLOB_A, mtime=1000)
    dup1 = _write(tmp_path / "b.jpg", _BLOB_A, mtime=2000)
    dup2 = _write(tmp_path / "c.jpg", _BLOB_A, mtime=3000)

    engine = Dedupe(tmp_path)
    review = engine.enrich(engine.find())
    selection = GroupSelection.default_for(review[0])  # keeps "a.jpg", deletes b/c

    result = apply_review(tmp_path, review, [selection], delete=True)
    assert not dup1.exists() and not dup2.exists()
    assert result.operation_id is not None

    undo_report = trash.undo(tmp_path, result.operation_id)

    assert keep.exists()
    assert dup1.exists()
    assert dup2.exists()
    assert undo_report.restored == 2
    assert undo_report.failed == 0
    assert _parse_base_and_sequence("plain.jpg") == ("plain.jpg", 0)


def test_only_photos_and_videos_are_considered(tmp_path: Path) -> None:
    for name in ("p/LICENSE", "q/LICENSE", "p/a.xmp", "q/a.xmp"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_bytes(b"x" * 4096)
    assert Dedupe(tmp_path).find() == []


def test_every_duplicate_is_found_by_default(tmp_path: Path) -> None:
    for i in range(600):
        data = i.to_bytes(4, "big") * (300 + i)  # each pair has its own size
        (tmp_path / f"{i}_a.jpg").write_bytes(data)
        (tmp_path / f"{i}_b.jpg").write_bytes(data)
    engine = Dedupe(tmp_path)
    assert len(engine.find()) == 600
    assert engine.unchecked == 0


def test_reaching_the_verify_limit_is_not_silent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    for i in range(5):
        for side in "ab":
            (tmp_path / f"{i}_{side}.jpg").write_bytes(bytes([i]) * (2000 + i))
    engine = Dedupe(tmp_path, max_verify=4)
    assert len(engine.find()) == 2
    assert engine.unchecked == 6
    assert "6 possible duplicates were not checked" in caplog.text


@pytest.mark.parametrize("change", ["gone", "edited"])
def test_apply_review_keeps_a_group_whose_keeper_has_changed(tmp_path: Path, change: str) -> None:
    """The scan is a snapshot: by the time of the click the kept file may be gone."""
    keep = _write(tmp_path / "a.jpg", _BLOB_A, mtime=1000)
    dup = _write(tmp_path / "b.jpg", _BLOB_A, mtime=2000)
    engine = Dedupe(tmp_path)
    review = engine.enrich(engine.find())
    if change == "gone":
        keep.unlink()
    else:
        keep.write_bytes(b"cropped")

    result = apply_review(tmp_path, review, [GroupSelection.default_for(review[0])], delete=True)
    assert dup.exists()
    assert result.processed == 0


def test_find_stops_when_cancelled(tmp_path: Path) -> None:
    for size in (2000, 3000, 4000):
        for name in "ab":
            _write(tmp_path / f"{name}{size}.jpg", b"x" * size)

    class _Cancelled:
        def is_cancelled(self) -> bool:
            return True

    engine = Dedupe(tmp_path)
    assert len(engine.find()) == 3
    assert engine.find(is_cancelled=_Cancelled()) == []
    assert engine.enrich(engine.find(), is_cancelled=_Cancelled()) == []
