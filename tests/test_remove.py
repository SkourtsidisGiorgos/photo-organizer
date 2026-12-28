"""Deleting chosen files from a library and from its copy on the other drive."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from photorganizer.core import index, remove, sync, trash


@pytest.fixture
def drives(tmp_path: Path) -> tuple[Path, Path]:
    """Two drives with the same five chat pictures and one photo."""
    a, b = tmp_path / "a", tmp_path / "b"
    for i in range(5):
        path = a / "Chats" / "WhatsApp" / "2026" / f"IMG-2026010{i + 1}-WA000{i}.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"forwarded {i}".encode())
    (a / "2026" / "01").mkdir(parents=True)
    (a / "2026" / "01" / "family.jpg").write_bytes(b"keep me")
    shutil.copytree(a, b)
    return a, b


def _names(root: Path) -> list[str]:
    return sorted(
        p.name for p in root.rglob("*") if p.is_file() and ".photorganizer" not in p.parts
    )


def _chats(root: Path) -> list[Path]:
    return sorted((root / "Chats").rglob("*.jpg"))


@pytest.mark.parametrize("indexed", [True, False])
def test_deletes_the_chosen_files_from_both_drives(
    drives: tuple[Path, Path], indexed: bool
) -> None:
    a, b = drives
    if indexed:
        index.update(a)
        index.update(b)
    chosen = _chats(a)[:3]

    report = remove.delete_selected(a, chosen, other_root=b)

    assert report.library.deleted == chosen
    assert report.other is not None
    assert report.other.deleted == [b / p.relative_to(a) for p in chosen]
    assert _names(a) == _names(b)
    assert len(_names(a)) == 3
    assert "family.jpg" in _names(b)


def test_undo_brings_the_files_back_on_both_drives(drives: tuple[Path, Path]) -> None:
    a, b = drives
    before = _names(a)
    report = remove.delete_selected(a, _chats(a), other_root=b)

    restored = remove.undo(report)

    assert (restored.restored, restored.failed) == (10, 0)
    assert _names(a) == _names(b) == before
    index.update(a)
    index.update(b)
    assert sync.compare(a, b).is_identical


def test_another_file_with_that_name_on_the_other_drive_is_kept(
    drives: tuple[Path, Path],
) -> None:
    a, b = drives
    same, different, absent = _chats(a)[:3]
    (b / different.relative_to(a)).write_bytes(b"something else")
    (b / absent.relative_to(a)).unlink()

    report = remove.delete_selected(a, [same, different, absent], other_root=b)

    assert report.other is not None
    assert report.other.deleted == [b / same.relative_to(a)]
    assert report.different_on_other == [different.relative_to(a).as_posix()]
    assert report.not_on_other == [absent.relative_to(a).as_posix()]
    assert (b / different.relative_to(a)).read_bytes() == b"something else"


def test_a_file_that_changed_on_the_other_drive_since_its_index_is_kept(
    drives: tuple[Path, Path],
) -> None:
    a, b = drives
    index.update(a)
    index.update(b)
    chosen = _chats(a)[0]
    (b / chosen.relative_to(a)).write_bytes(b"edited afterwards")

    report = remove.delete_selected(a, [chosen], other_root=b)

    assert report.different_on_other == [chosen.relative_to(a).as_posix()]
    assert (b / chosen.relative_to(a)).exists()


def test_what_could_not_be_deleted_here_is_not_deleted_there(
    drives: tuple[Path, Path],
) -> None:
    a, b = drives
    kept, gone = _chats(a)[:2]
    gone.unlink()  # vanished after the user chose it

    report = remove.delete_selected(a, [kept, gone], other_root=b)

    assert report.library.failed == [gone]
    assert (b / gone.relative_to(a)).exists()
    assert not (b / kept.relative_to(a)).exists()


def test_a_file_stuck_on_this_drive_stays_on_the_other_one(drives: tuple[Path, Path]) -> None:
    a, b = drives
    stuck, free = a / "2026" / "01" / "family.jpg", _chats(a)[0]
    stuck.parent.chmod(0o555)  # readable, but nothing can be moved out of this folder
    try:
        report = remove.delete_selected(a, [stuck, free], other_root=b)
    finally:
        stuck.parent.chmod(0o755)

    assert report.library.failed == [stuck]
    assert (b / "2026" / "01" / "family.jpg").exists()
    assert not (b / free.relative_to(a)).exists()


def test_with_the_other_drive_unplugged_the_next_sync_repeats_the_deletion(
    drives: tuple[Path, Path], tmp_path: Path
) -> None:
    a, b = drives
    chosen = _chats(a)[:2]
    unplugged = tmp_path / "unplugged"
    b.rename(unplugged)

    report = remove.delete_selected(a, chosen, other_root=b)

    assert report.other is None
    assert not b.exists()  # nothing may be created at the place of a missing drive
    unplugged.rename(b)
    diff = sync.compare(a, b)
    found = sorted(e.relative_path for e in diff.by_status("deleted_in_a"))
    assert found == [p.relative_to(a).as_posix() for p in chosen]
    sync.execute(sync.plan(diff, "additive", deletions="apply"))
    assert _names(a) == _names(b)
    assert len(_names(b)) == 4


def test_a_deletion_on_both_drives_is_not_undone_by_sync(drives: tuple[Path, Path]) -> None:
    a, b = drives
    remove.delete_selected(a, _chats(a)[:2], other_root=b)

    diff = sync.compare(a, b)

    assert diff.is_identical
    assert len(trash.deleted_files(a)) == len(trash.deleted_files(b)) == 2


def test_overlapping_folders_are_refused(drives: tuple[Path, Path]) -> None:
    a, _b = drives
    for other in (a, a / "Chats", a.parent):
        with pytest.raises(ValueError, match="must not be the same"):
            remove.delete_selected(a, _chats(a), other_root=other)
    assert len(_chats(a)) == 5


def test_undo_reports_a_drive_that_is_gone(drives: tuple[Path, Path], tmp_path: Path) -> None:
    a, b = drives
    report = remove.delete_selected(a, _chats(a)[:2], other_root=b)
    b.rename(tmp_path / "unplugged")

    restored = remove.undo(report)

    assert (restored.restored, restored.failed) == (2, 2)
    assert len(_chats(a)) == 5


def _keep_first(a: Path) -> tuple[Path, Path, dict[Path, list[Path]]]:
    kept, gone = _chats(a)[:2]
    return kept, gone, {gone: [kept]}


@pytest.mark.parametrize("indexed", [True, False])
def test_a_file_goes_on_the_other_drive_if_the_kept_one_is_there(
    drives: tuple[Path, Path], indexed: bool
) -> None:
    a, b = drives
    if indexed:
        index.update(a)
        index.update(b)
    _kept, gone, favour = _keep_first(a)
    report = remove.delete_selected(a, [gone], other_root=b, kept=favour)
    assert report.needed_on_other == []
    assert gone.name not in _names(a) + _names(b)


@pytest.mark.parametrize("change", ["missing", "different"])
def test_a_file_stays_on_the_other_drive_if_the_kept_one_is_not_there(
    drives: tuple[Path, Path], change: str
) -> None:
    a, b = drives
    kept, gone, favour = _keep_first(a)
    there = b / kept.relative_to(a)
    if change == "missing":
        there.unlink()
    else:
        there.write_bytes(b"something else")
    report = remove.delete_selected(a, [gone], other_root=b, kept=favour)
    assert report.needed_on_other == [gone.relative_to(a).as_posix()]
    assert gone.name not in _names(a)
    assert gone.name in _names(b)
    assert "1 kept on the other drive because the one you keep is not there" in report.describe()


def test_one_kept_file_on_the_other_drive_is_enough(drives: tuple[Path, Path]) -> None:
    a, b = drives
    first, second, gone = _chats(a)[:3]
    (b / first.relative_to(a)).unlink()
    remove.delete_selected(a, [gone], other_root=b, kept={gone: [first, second]})
    assert gone.name not in _names(b)
