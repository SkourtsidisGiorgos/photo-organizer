"""Sync must never lose the good copy: unreadable files, wrong folders, stale plans.

Each test here is a way an earlier version either destroyed a good copy or claimed that two
drives were identical when they weren't.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest

from photorganizer.core import disks, fileops, index, library, sync, trash
from photorganizer.core.sync import (
    RiskyPlanError,
    SyncRootError,
    compare,
    execute,
    plan,
    verify_identical,
)
from photorganizer.events import CallbackProgressReporter
from test_sync import corrupt_in_place, make_lib, tree_digests

pytestmark = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores file permissions"
)


@pytest.fixture
def lock() -> Iterator[object]:
    """Make paths unreadable, and readable again afterwards so tmp_path can be cleaned."""
    locked: list[tuple[Path, int]] = []

    def _lock(path: Path) -> Path:
        locked.append((path, path.stat().st_mode))
        path.chmod(0)
        return path

    yield _lock
    for path, mode in reversed(locked):
        if path.exists():
            path.chmod(mode)


def _libs(tmp_path: Path, a: dict[str, bytes], b: dict[str, bytes]) -> tuple[Path, Path]:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    return make_lib(tmp_path / "a", a), make_lib(tmp_path / "b", b)


def _trashed_bytes(root: Path) -> set[bytes]:
    return {
        f.trash_path.read_bytes()
        for op in trash.list_operations(root)
        for f in trash._load_manifest(root, op.operation_id).files
        if f.status == "trashed" and f.trash_path is not None
    }


# --- Unreadable is not missing, and not identical ----------------------------------------


def test_file_unreadable_on_a_never_costs_b_its_copy(tmp_path: Path, lock) -> None:
    a, b = _libs(tmp_path, {"x.jpg": b"good", "y.jpg": b"y"}, {"x.jpg": b"good", "y.jpg": b"y"})
    lock(a / "x.jpg")

    diff = compare(a, b)
    entry = next(e for e in diff.entries if e.relative_path == "x.jpg")
    assert (entry.status, entry.unreadable_on, entry.a) == ("unreadable", "A", None)
    assert not diff.is_identical

    report = execute(plan(diff, "mirror", allow_delete=True))
    assert report.quarantined == report.overwritten == 0
    assert report.unreadable == 1
    assert (b / "x.jpg").read_bytes() == b"good"


def test_folder_unreadable_on_a_never_costs_b_its_files(tmp_path: Path, lock) -> None:
    files = {f"{folder}/{i}.jpg": f"{folder}{i}".encode() for folder in "xy" for i in range(5)}
    a, b = _libs(tmp_path, files, files)
    before = tree_digests(b)
    index.update(a)
    lock(a / "x")

    diff = compare(a, b)
    assert diff.unreadable_dirs_a == ["x"]
    assert diff.counts["unreadable"] == 5
    assert diff.counts["missing_in_a"] == 0

    execute(plan(diff, "mirror", allow_delete=True))
    assert tree_digests(b) == before


def test_unreadable_folder_known_to_one_drive_blocks_identical(tmp_path: Path, lock) -> None:
    a, b = _libs(tmp_path, {"x.jpg": b"x", "new/n.jpg": b"n"}, {"x.jpg": b"x"})
    lock(a / "new")

    report = verify_identical(a, b)
    assert report.unreadable == ["new/"]
    assert not report.is_identical


def test_deep_verify_unreadable_file_is_not_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The index still holds a matching checksum, but the disk can no longer deliver it."""
    a, b = _libs(tmp_path, {"x.jpg": b"same"}, {"x.jpg": b"same"})
    index.update(a)
    index.update(b)
    real_hash = index._hash_file

    def failing_disk(path: Path, *args: object) -> bytes:
        if path == b / "x.jpg":
            raise OSError(5, "Input/output error")
        return real_hash(path, *args)

    monkeypatch.setattr(index, "_hash_file", failing_disk)

    assert verify_identical(a, b).is_identical  # shallow: trusts the index
    deep = verify_identical(a, b, deep_verify=True)
    assert deep.unreadable == ["x.jpg"]
    assert not deep.is_identical


def test_file_unreadable_on_both_drives_is_reported(tmp_path: Path, lock) -> None:
    a, b = _libs(tmp_path, {"x.jpg": b"same"}, {"x.jpg": b"same"})
    lock(a / "x.jpg")
    lock(b / "x.jpg")

    diff = compare(a, b)
    assert [(e.status, e.unreadable_on) for e in diff.entries] == [("unreadable", "AB")]
    assert not diff.is_identical


def test_unreadable_file_can_be_repaired_from_the_other_drive_on_request(
    tmp_path: Path, lock
) -> None:
    a, b = _libs(tmp_path, {"x.jpg": b"good"}, {"x.jpg": b"good"})
    lock(a / "x.jpg")
    diff = compare(a, b)

    report = execute(plan(diff, resolutions={"x.jpg": "keep_b"}))
    assert report.overwritten == 1
    assert (a / "x.jpg").read_bytes() == b"good"

    with pytest.raises(ValueError, match="no readable copy on A"):
        plan(diff, resolutions={"x.jpg": "keep_a"})


def test_unlistable_root_is_an_error_not_an_empty_library(tmp_path: Path, lock) -> None:
    a, b = _libs(tmp_path, {"x.jpg": b"x"}, {"x.jpg": b"x"})
    index.update(a)
    library.identify(a)
    a.chmod(0o300)  # writable and enterable, but not listable
    try:
        with pytest.raises(PermissionError):
            compare(a, b)
    finally:
        a.chmod(0o755)


# --- Wrong folders -----------------------------------------------------------------------


def test_comparing_a_folder_with_itself_is_refused(tmp_path: Path) -> None:
    a = make_lib(tmp_path / "a", {"x.jpg": b"x"})
    (tmp_path / "alias").symlink_to(a)
    for other in (a, tmp_path / "alias"):
        with pytest.raises(SyncRootError, match="same folder"):
            compare(a, other)


def test_nested_and_missing_roots_are_refused(tmp_path: Path) -> None:
    a = make_lib(tmp_path / "a", {"sub/x.jpg": b"x"})
    for pair in ((a, a / "sub"), (a / "sub", a)):
        with pytest.raises(SyncRootError, match="inside the other"):
            compare(*pair)
    with pytest.raises(SyncRootError, match="drive connected"):
        compare(a, tmp_path / "unplugged")


def test_mirroring_an_empty_source_is_refused_until_accepted(tmp_path: Path) -> None:
    a, b = _libs(tmp_path, {}, {"1.jpg": b"1", "2.jpg": b"2"})
    p = plan(compare(a, b), "mirror", allow_delete=True)
    assert p.risks

    with pytest.raises(RiskyPlanError, match="2 of the 2 files"):
        execute(p)
    assert len(tree_digests(b)) == 2

    assert execute(p, accept_risks=True).quarantined == 2


def test_mass_removal_is_a_risk_but_ordinary_cleanup_is_not(tmp_path: Path) -> None:
    files = {f"{i}.jpg": str(i).encode() for i in range(100)}
    a, b = _libs(tmp_path, files, files)

    for i in range(5):
        (a / f"{i}.jpg").unlink()
    assert plan(compare(a, b), "mirror", allow_delete=True).risks == []

    for i in range(5, 40):
        (a / f"{i}.jpg").unlink()
    risks = plan(compare(a, b), "mirror", allow_delete=True).risks
    assert len(risks) == 1
    assert "40 of the 100 files" in risks[0]


def test_removals_are_a_risk_while_part_of_a_is_unreadable(tmp_path: Path, lock) -> None:
    files = {f"{i}.jpg": str(i).encode() for i in range(10)}
    a, b = _libs(tmp_path, files, {**files, "extra.jpg": b"extra"})
    lock(a / "0.jpg")
    risks = plan(compare(a, b), "mirror", allow_delete=True).risks
    assert len(risks) == 1
    assert "last good copy" in risks[0]


def test_mirror_with_swapped_mount_points_is_refused(tmp_path: Path) -> None:
    """Two drives with the same label can come back under each other's path."""
    original, backup = _libs(tmp_path, {"x.jpg": b"v1"}, {})
    execute(plan(compare(original, backup), "mirror"))
    (original / "x.jpg").write_bytes(b"v2, edited")

    parking = tmp_path / "parking"
    original.rename(parking)
    backup.rename(original)
    parking.rename(backup)

    p = plan(compare(original, backup), "mirror")
    with pytest.raises(RiskyPlanError, match="backwards"):
        execute(p)
    assert (backup / "x.jpg").read_bytes() == b"v2, edited"

    # The right way round still works without any ceremony.
    execute(plan(compare(backup, original), "mirror"))
    assert (original / "x.jpg").read_bytes() == b"v2, edited"


def test_drive_cloned_with_its_state_folder_gets_its_own_identity(tmp_path: Path) -> None:
    a, b = _libs(tmp_path, {}, {})
    (b / ".photorganizer").mkdir()
    library.identify(a)
    (b / ".photorganizer/library.json").write_bytes(
        (a / ".photorganizer/library.json").read_bytes()
    )
    id_a, id_b = library.identify_pair(a, b)
    assert id_a.library_id != id_b.library_id
    assert library.identify(b) == id_b


# --- Nothing is destroyed ----------------------------------------------------------------


@pytest.mark.parametrize("mode", ["mirror", "additive"])
def test_overwritten_versions_go_to_the_trash_and_can_be_undone(tmp_path: Path, mode) -> None:
    a, b = _libs(
        tmp_path, {"x.jpg": b"from A", "y.jpg": b"ya"}, {"x.jpg": b"edited on B", "y.jpg": b"yb"}
    )
    resolutions = {"x.jpg": "keep_a", "y.jpg": "keep_a"}
    report = execute(plan(compare(a, b), mode, resolutions=resolutions))

    assert report.overwritten == 2
    assert _trashed_bytes(b) == {b"edited on B", b"yb"}
    [(root, operation_id)] = report.trash_operations  # one operation, not one per file
    assert root == b

    trash.undo(root, operation_id)
    assert (b / "x (restored).jpg").read_bytes() == b"edited on B"
    assert (b / "x.jpg").read_bytes() == b"from A"


def test_explicit_resolution_wins_in_mirror_mode(tmp_path: Path) -> None:
    a, b = _libs(tmp_path, {"x.jpg": b"A", "y.jpg": b"A"}, {"x.jpg": b"B!", "y.jpg": b"B!"})
    execute(plan(compare(a, b), "mirror", resolutions={"x.jpg": "keep_b", "y.jpg": "skip"}))
    assert (a / "x.jpg").read_bytes() == (b / "x.jpg").read_bytes() == b"B!"
    assert (b / "y.jpg").read_bytes() == b"B!"


def test_file_that_appeared_after_compare_is_not_overwritten(tmp_path: Path) -> None:
    a, b = _libs(tmp_path, {"x.jpg": b"from A"}, {})
    p = plan(compare(a, b))
    (b / "x.jpg").write_bytes(b"saved here meanwhile")

    report = execute(p)
    assert report.failed == 1
    assert (b / "x.jpg").read_bytes() == b"saved here meanwhile"


def test_files_edited_after_compare_are_neither_overwritten_nor_removed(tmp_path: Path) -> None:
    a, b = _libs(tmp_path, {"x.jpg": b"A"}, {"x.jpg": b"B1", "only_b.jpg": b"b1", "k.jpg": b"k"})
    p = plan(compare(a, b), "mirror", allow_delete=True)
    (b / "x.jpg").write_bytes(b"B2 newer edit")
    (b / "only_b.jpg").write_bytes(b"b2 newer edit")

    report = execute(p, accept_risks=True)
    assert {f.relative_path for f in report.failed_files} == {"x.jpg", "only_b.jpg"}
    assert (b / "x.jpg").read_bytes() == b"B2 newer edit"
    assert (b / "only_b.jpg").read_bytes() == b"b2 newer edit"


def test_copy_is_checked_against_the_disk_not_the_write_buffer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = _libs(tmp_path, {"x.jpg": b"precious"}, {})
    p = plan(compare(a, b))
    events: list[str] = []
    real_hash = index._hash_file
    from photorganizer.core import fileops

    monkeypatch.setattr(fileops, "drop_page_cache", lambda _p: events.append("drop"))
    monkeypatch.setattr(
        index, "_hash_file", lambda *args: (events.append("hash"), real_hash(*args))[1]
    )
    assert execute(p).copied == 1
    assert events == ["drop", "hash"]


def test_removals_run_last_so_an_interrupted_mirror_only_added(tmp_path: Path) -> None:
    from photorganizer.events import CallbackProgressReporter

    keep = {f"k{i}.jpg": bytes([i]) for i in range(1, 5)}
    a, b = _libs(tmp_path, {**keep, "new.jpg": b"new"}, {**keep, "a_old.jpg": b"old"})

    class Token:
        stop = False

        def is_cancelled(self) -> bool:
            return self.stop

    token = Token()
    report = execute(
        plan(compare(a, b), "mirror", allow_delete=True),
        progress=CallbackProgressReporter(on_file=lambda *_: setattr(token, "stop", True)),
        is_cancelled=token,
    )
    assert report.cancelled
    assert (b / "new.jpg").exists()
    assert (b / "a_old.jpg").exists()


# --- Moved and deleted files --------------------------------------------------------------


def test_refoldered_photos_are_not_duplicated(tmp_path: Path) -> None:
    photos = {f"{i}.jpg": f"photo {i}".encode() for i in range(10)}
    a, b = _libs(tmp_path, {f"2024/05/{k}": v for k, v in photos.items()}, photos)

    diff = compare(a, b)
    assert diff.counts["moved"] == 10
    assert diff.counts["missing_in_a"] == diff.counts["missing_in_b"] == 0

    execute(plan(diff))  # nobody said which layout is right: leave both alone
    assert len(tree_digests(a)) == len(tree_digests(b)) == 10

    report = execute(plan(diff, layout="keep_a"))
    assert report.moved == 10
    assert report.total_bytes == 0  # renamed in place, not copied
    assert verify_identical(a, b).is_identical


def test_layout_can_follow_b_and_tidies_empty_folders(tmp_path: Path) -> None:
    a, b = _libs(tmp_path, {"old/deep/x.jpg": b"x"}, {"2024/x.jpg": b"x"})
    execute(plan(compare(a, b), layout="keep_b"))
    assert tree_digests(a).keys() == {"2024/x.jpg"}
    assert not (a / "old").exists()
    assert index.update(a).processed == 0  # the index followed the rename


def test_mirror_renames_instead_of_copying_and_trashing(tmp_path: Path) -> None:
    a, b = _libs(tmp_path, {"2024/x.jpg": b"x", "k.jpg": b"k"}, {"x.jpg": b"x", "k.jpg": b"k"})
    report = execute(plan(compare(a, b), "mirror", allow_delete=True))
    assert (report.moved, report.copied, report.quarantined) == (1, 0, 0)
    assert verify_identical(a, b).is_identical


def test_move_pairing_prefers_same_name_and_copies_the_surplus(tmp_path: Path) -> None:
    a, b = _libs(
        tmp_path,
        {"n/one.jpg": b"dup", "n/two.jpg": b"dup", "n/three.jpg": b"dup"},
        {"two.jpg": b"dup", "one.jpg": b"dup"},
    )
    diff = compare(a, b)
    moved = {e.relative_path: e.path_in_b for e in diff.by_status("moved")}
    assert moved == {"n/one.jpg": "one.jpg", "n/two.jpg": "two.jpg"}
    assert [e.relative_path for e in diff.by_status("missing_in_b")] == ["n/three.jpg"]


def _cleaned_on_a(tmp_path: Path) -> tuple[Path, Path]:
    files = {"blurry.jpg": b"blurry", "good.jpg": b"good"}
    a, b = _libs(tmp_path, files, files)
    index.update(a)
    trash.trash(a, "clean-blur", [a / "blurry.jpg"], index_lookup=index.digest_lookup(a))
    return a, b


def test_photo_cleaned_on_one_drive_does_not_come_back(tmp_path: Path) -> None:
    a, b = _cleaned_on_a(tmp_path)
    diff = compare(a, b)
    assert [e.relative_path for e in diff.by_status("deleted_in_a")] == ["blurry.jpg"]

    execute(plan(diff))
    assert not (a / "blurry.jpg").exists()
    assert (b / "blurry.jpg").exists()  # and is not removed behind the user's back either


def test_deletion_can_be_applied_or_restored(tmp_path: Path) -> None:
    a, b = _cleaned_on_a(tmp_path)
    diff = compare(a, b)
    report = execute(plan(diff, deletions="apply"))
    assert report.quarantined == 1
    assert _trashed_bytes(b) == {b"blurry"}
    assert verify_identical(a, b).is_identical

    trash.undo(b, report.trash_operations[0][1])
    execute(plan(compare(a, b), deletions="restore"))
    assert (a / "blurry.jpg").read_bytes() == b"blurry"
    assert verify_identical(a, b).is_identical


def test_deletion_is_remembered_after_the_trash_is_purged(tmp_path: Path) -> None:
    from datetime import timedelta

    a, b = _cleaned_on_a(tmp_path)
    trash.purge(a, older_than=timedelta(seconds=-1))
    assert trash.list_operations(a) == []
    assert compare(a, b).counts["deleted_in_a"] == 1

    # A different photo that happens to reuse the name is not the deleted one.
    (b / "blurry.jpg").write_bytes(b"another picture")
    assert compare(a, b).counts["missing_in_a"] == 1


# --- Everything is compared ----------------------------------------------------------------


def test_files_the_app_does_not_recognize_are_still_backed_up(tmp_path: Path) -> None:
    extras = {"live.HEIC": b"h", "clip.m4v": b"m", "IMG_1.xmp": b"x", "notes.txt": b"n"}
    a, b = _libs(tmp_path, {"p.jpg": b"p", **extras}, {"p.jpg": b"p"})
    assert not compare(a, b).is_identical
    execute(plan(compare(a, b)))
    assert tree_digests(a) == tree_digests(b)


def test_os_litter_is_not_compared(tmp_path: Path) -> None:
    a, b = _libs(
        tmp_path,
        {"p.jpg": b"p", "._p.jpg": b"mac", "Thumbs.db": b"win", "$RECYCLE.BIN/d.jpg": b"d"},
        {"p.jpg": b"p"},
    )
    assert compare(a, b).is_identical


def test_case_variants_present_on_both_drives_are_not_a_conflict(tmp_path: Path) -> None:
    files = {"IMG.JPG": b"1", "img.jpg": b"2"}
    a, b = _libs(tmp_path, files, files)
    assert verify_identical(a, b).is_identical


def test_synced_file_keeps_its_cached_capture_date(tmp_path: Path) -> None:
    a, b = _libs(tmp_path, {"x.jpg": b"x"}, {})
    execute(plan(compare(a, b)))
    with index.IndexDB(a) as da, index.IndexDB(b) as db:
        original, landed = da.get("x.jpg"), db.get("x.jpg")
    assert original is not None and landed is not None
    assert landed.taken_at == original.taken_at is not None
    assert landed.date_source == original.date_source


def test_corrupt_and_unreadable_statuses_do_not_mask_each_other(tmp_path: Path, lock) -> None:
    a, b = _libs(tmp_path, {"x.jpg": b"good"}, {"x.jpg": b"good"})
    index.update(a)
    index.update(b)
    corrupt_in_place(a / "x.jpg")
    lock(b / "x.jpg")
    # No good copy is reachable: nothing may be overwritten, whatever the mode.
    diff = compare(a, b, deep_verify=True)
    assert diff.counts["unreadable"] == 1
    for mode in ("additive", "mirror"):
        assert execute(plan(diff, mode, allow_delete=True)).overwritten == 0  # type: ignore[arg-type]


def test_tmp_suffix_is_known_to_the_scanner() -> None:
    from photorganizer.core import scan

    assert sync._TMP_SUFFIX in scan.TEMP_SUFFIXES


# --- Deliberately deleted, lost, or back again ---------------------------------------------


def _status(a: Path, b: Path, rel: str) -> str:
    return next(e.status for e in compare(a, b).entries if e.relative_path == rel)


@pytest.mark.parametrize("purged", [False, True])
def test_a_deleted_file_that_came_back_and_then_got_lost_is_missing(
    tmp_path: Path, purged: bool
) -> None:
    """Otherwise an old clean-up would explain away every later loss of the same photo."""
    a, b = _libs(tmp_path, {"x.jpg": b"x", "y.jpg": b"y"}, {"x.jpg": b"x", "y.jpg": b"y"})
    trash.trash(b, "clean-blur", [b / "x.jpg"])
    assert _status(a, b, "x.jpg") == "deleted_in_b"
    if purged:
        trash.purge(b, older_than=timedelta(0))
        assert _status(a, b, "x.jpg") == "deleted_in_b"

    execute(plan(compare(a, b), deletions="restore"))
    (b / "x.jpg").unlink()  # lost before anyone compared again
    assert _status(a, b, "x.jpg") == "missing_in_b"

    execute(plan(compare(a, b)))
    trash.trash(b, "clean-blur", [b / "x.jpg"])  # and deleting it once more still counts
    assert _status(a, b, "x.jpg") == "deleted_in_b"


def test_a_deleted_file_copied_back_by_hand_counts_as_back(tmp_path: Path) -> None:
    a, b = _libs(tmp_path, {"x.jpg": b"x", "y.jpg": b"y"}, {"x.jpg": b"x", "y.jpg": b"y"})
    trash.trash(b, "dedupe", [b / "x.jpg"])
    (b / "x.jpg").write_bytes(b"x")
    assert _status(a, b, "x.jpg") == "identical"
    (b / "x.jpg").unlink()
    assert _status(a, b, "x.jpg") == "missing_in_b"


@pytest.mark.parametrize("purged", [False, True])
def test_cleaning_before_the_first_index_is_remembered(tmp_path: Path, purged: bool) -> None:
    """Sync used to bring back everything that was cleaned up before the first compare."""
    a, b = _libs(tmp_path, {"x.jpg": b"x", "y.jpg": b"y"}, {"x.jpg": b"x", "y.jpg": b"y"})
    assert not index.index_exists(a)
    trash.trash(a, "clean-small", [a / "x.jpg"], index_lookup=index.digest_lookup(a))
    if purged:
        trash.purge(a, older_than=timedelta(0))

    execute(plan(compare(a, b)))

    assert not (a / "x.jpg").exists()
    assert (b / "x.jpg").exists()


def test_purge_only_ever_deletes_the_operation_it_looked_at(tmp_path: Path) -> None:
    for name in ("x", "y"):
        (tmp_path / name).write_bytes(name.encode())
    first = trash.trash(tmp_path, "clean-blur", [tmp_path / "x"])
    trash.trash(tmp_path, "clean-blur", [tmp_path / "y"])
    text = first.manifest_path.read_text()
    first.manifest_path.write_text(text.replace(first.operation_id, "."))
    assert {op.operation_id for op in trash.list_operations(tmp_path)} >= {first.operation_id}


# --- Both drives at once -------------------------------------------------------------------


@pytest.fixture
def two_disks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(disks, "on_same_disk", lambda _a, _b: False)


def test_drives_are_read_at_the_same_time(
    tmp_path: Path, two_disks: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = _libs(tmp_path, {"x.jpg": b"x"}, {"x.jpg": b"x"})
    meet = threading.Barrier(2, timeout=5)  # breaks if one is only read after the other
    real = index._hash_file

    def hash_file(path: Path, token: object = None) -> bytes:
        meet.wait()
        return real(path, token)  # type: ignore[arg-type]

    monkeypatch.setattr(index, "_hash_file", hash_file)
    assert compare(a, b, deep_verify=True).is_identical


def test_reading_both_at_once_finds_the_same_things(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock
) -> None:
    files_a = {"same.jpg": b"s", "a.jpg": b"a", "diff.jpg": b"1", "bad.jpg": b"good", "l.jpg": b"l"}
    files_b = {
        "same.jpg": b"s",
        "b.jpg": b"b",
        "diff.jpg": b"22",
        "bad.jpg": b"good",
        "l.jpg": b"l",
    }
    a, b = _libs(tmp_path, files_a, files_b)
    compare(a, b)
    corrupt_in_place(b / "bad.jpg")
    lock(a / "l.jpg")
    results = []
    for same_disk in (True, False):
        monkeypatch.setattr(disks, "on_same_disk", lambda _a, _b, same=same_disk: same)
        results.append(compare(a, b, deep_verify=True))
    one_by_one, together = results
    assert together.entries == one_by_one.entries
    assert together.counts["corrupt_b"] == together.counts["unreadable"] == 1


def test_progress_of_two_drives_is_one_bar(tmp_path: Path, two_disks: None) -> None:
    a, b = _libs(tmp_path, {"x": b"xx", "y": b"yyy"}, {"x": b"xx"})
    events: list[tuple[str, int, int]] = []
    compare(
        a,
        b,
        progress=CallbackProgressReporter(
            on_start=lambda n, size: events.append(("start", n, size)),
            on_file=lambda _p, size: events.append(("file", 1, size)),
            on_done=lambda r: events.append(("done", r.processed, r.total_bytes)),
        ),
    )
    assert events[0] == ("start", 3, 7)
    assert sorted(events[1:-1]) == [("file", 1, 2), ("file", 1, 2), ("file", 1, 3)]
    assert events[-1] == ("done", 3, 7)


@pytest.mark.parametrize("unplugged", ["a", "b"])
def test_failure_on_one_drive_stops_reading_the_other(
    tmp_path: Path, two_disks: None, monkeypatch: pytest.MonkeyPatch, unplugged: str
) -> None:
    a, b = _libs(tmp_path, {"x": b"x"}, {"x": b"x"})
    stopped = threading.Event()

    def update(root: Path, *, progress: object, is_cancelled: index.CancellableToken) -> object:
        if root.name == unplugged:
            raise OSError("the drive was unplugged")
        for _ in range(500):
            if is_cancelled.is_cancelled():
                stopped.set()
                return index.UpdateReport()
            time.sleep(0.01)
        return index.UpdateReport()

    monkeypatch.setattr(index, "update", update)
    with pytest.raises(OSError, match="unplugged"):
        compare(a, b)
    assert stopped.is_set()


def test_two_folders_on_one_disk_are_pointed_out(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    a, b = _libs(tmp_path, {}, {})
    messages: list[str] = []
    compare(a, b, progress=CallbackProgressReporter(on_log=lambda _l, m: messages.append(m)))
    assert any("on the same disk" in m for m in messages)


# --- Writing out many small files at once -----------------------------------------------------


def _watch_folders(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    written: list[Path] = []
    monkeypatch.setattr(fileops, "fsync_dir", written.append)
    return written


def test_folders_are_written_out_once_not_for_every_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = _libs(tmp_path, {f"2020/01/{i}.jpg": bytes([i]) for i in range(30)}, {})
    written = _watch_folders(monkeypatch)

    report = execute(plan(compare(a, b)))

    assert report.copied == 30
    assert sorted(set(written)) == [b, b / "2020", b / "2020" / "01"]
    assert len(written) < 10
    assert verify_identical(a, b).is_identical


def test_files_are_recorded_every_few_seconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = _libs(tmp_path, {f"{i}.jpg": bytes([i]) for i in range(5)}, {})
    monkeypatch.setattr(fileops, "_FLUSH_SECONDS", 0.0)
    recorded: list[int] = []

    def count(_path: Path, _size: int) -> None:
        with index.IndexDB(b) as db:
            recorded.append(len(db.get_all_entries()))

    execute(plan(compare(a, b)), progress=CallbackProgressReporter(on_file=count))
    assert recorded == [1, 2, 3, 4, 5]


def test_what_was_copied_before_a_cancel_is_recorded(tmp_path: Path) -> None:
    a, b = _libs(tmp_path, {f"{i}.jpg": bytes([i]) for i in range(9)}, {})
    done: list[Path] = []

    class Token:
        def is_cancelled(self) -> bool:
            return len(done) >= 4

    reporter = CallbackProgressReporter(on_file=lambda path, _size: done.append(path))
    sync_plan = plan(compare(a, b))
    report = execute(sync_plan, progress=reporter, is_cancelled=Token())

    assert report.cancelled
    with index.IndexDB(b) as db:
        assert len(db.get_all_entries()) == 4


def test_a_crash_before_recording_loses_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = _libs(tmp_path, {f"{i}.jpg": bytes([i]) for i in range(3)}, {})
    with monkeypatch.context() as patch:
        patch.setattr(fileops.LandedFiles, "flush", lambda self: None)
        execute(plan(compare(a, b)))
        with index.IndexDB(b) as db:
            assert db.get_all_entries() == []

    again = plan(compare(a, b))
    assert [i for i in again.items if i.action != "skip"] == []
    assert tree_digests(a) == tree_digests(b)


def test_overwriting_waits_until_earlier_copies_are_permanent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = _libs(tmp_path, {"new/1.jpg": b"1", "z.jpg": b"good"}, {"z.jpg": b"old!"})
    events: list[str] = []
    monkeypatch.setattr(fileops, "fsync_dir", lambda p: events.append(p.name))
    real = trash.TrashSession.send

    def send(self: trash.TrashSession, *args: object, **options: object) -> object:
        events.append("trash")
        return real(self, *args, **options)

    monkeypatch.setattr(trash.TrashSession, "send", send)
    report = execute(plan(compare(a, b), "mirror"))

    assert (report.copied, report.overwritten) == (1, 1)
    assert events.index("new") < events.index("trash")
