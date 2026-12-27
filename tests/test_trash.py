"""Tests for the managed trash: crash-safety, undo, cross-filesystem moves (prompt 05)."""

from __future__ import annotations

import errno
import hashlib
import json
from pathlib import Path

import pytest

from photorganizer.core import clean, dedupe, trash


def _write(path: Path, data: bytes = b"hello") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


# --- begin/commit crash-safety -------------------------------------------------------


def test_begin_writes_intent_manifest_without_moving_anything(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.jpg", b"AAAA")
    b = _write(tmp_path / "b.jpg", b"BBBB")

    manifest = trash.begin(tmp_path, "dedupe", [a, b])

    # Simulated crash right after begin(): originals are untouched, manifest says so.
    assert a.read_bytes() == b"AAAA"
    assert b.read_bytes() == b"BBBB"
    assert not manifest.finalized
    assert all(f.status == "pending" for f in manifest.files)

    on_disk = json.loads(manifest.manifest_path.read_text())
    assert on_disk["finalized"] is False
    assert all(f["status"] == "pending" for f in on_disk["files"])


def test_commit_after_begin_moves_files_and_finalizes(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.jpg", b"AAAA")
    manifest = trash.begin(tmp_path, "dedupe", [a])

    result = trash.commit(manifest)

    assert not a.exists()
    assert result.finalized
    assert result.files[0].status == "trashed"
    assert result.files[0].trash_path is not None
    assert result.files[0].trash_path.read_bytes() == b"AAAA"


def test_resume_finishes_a_commit_interrupted_partway(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.jpg", b"AAAA")
    b = _write(tmp_path / "b.jpg", b"BBBB")
    manifest = trash.begin(tmp_path, "dedupe", [a, b])

    # Simulate a crash mid-commit: manually move just the first file and persist that,
    # as commit() would after processing one entry, then "restart".
    manifest.files[0].status = "trashed"
    assert manifest.files[0].trash_path is not None
    manifest.files[0].trash_path.parent.mkdir(parents=True, exist_ok=True)
    a.rename(manifest.files[0].trash_path)
    trash._write_manifest(manifest)

    assert not manifest.finalized
    resumed = trash.resume(tmp_path, manifest.operation_id)

    assert resumed.finalized
    assert not b.exists()
    assert all(f.status == "trashed" for f in resumed.files)


def test_commit_records_failure_without_aborting_the_batch(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.jpg", b"AAAA")
    missing = tmp_path / "missing.jpg"  # never created -> fails to trash

    manifest = trash.trash(tmp_path, "dedupe", [a, missing])

    by_path = {f.original_path: f for f in manifest.files}
    assert by_path[a].status == "trashed"
    assert by_path[missing].status == "failed"
    assert manifest.finalized


# --- trash() end-to-end + checksum passthrough ----------------------------------------


def test_trash_records_checksum_only_when_index_lookup_supplies_one(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.jpg", b"AAAA")
    b = _write(tmp_path / "b.jpg", b"BBBB")

    manifest = trash.trash(
        tmp_path,
        "dedupe",
        [a, b],
        index_lookup=lambda p: "deadbeef" if p.name == "a.jpg" else None,
    )

    by_name = {f.original_path.name: f for f in manifest.files}
    assert by_name["a.jpg"].checksum == "deadbeef"
    assert by_name["b.jpg"].checksum is None


def test_trash_of_empty_list_is_a_finalized_noop(tmp_path: Path) -> None:
    manifest = trash.trash(tmp_path, "dedupe", [])
    assert manifest.finalized
    assert manifest.files == []


# --- undo -------------------------------------------------------------------------------


def test_undo_restores_files_byte_identical(tmp_path: Path) -> None:
    a = _write(tmp_path / "sub" / "a.jpg", b"content-a")
    b = _write(tmp_path / "b.jpg", b"content-b")
    before = {a: a.read_bytes(), b: b.read_bytes()}

    manifest = trash.trash(tmp_path, "dedupe", [a, b])
    assert not a.exists() and not b.exists()

    report = trash.undo(tmp_path, manifest.operation_id)

    assert report.restored == 2
    assert report.failed == 0
    assert a.read_bytes() == before[a]
    assert b.read_bytes() == before[b]


def test_undo_defaults_to_most_recent_operation(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.jpg", b"AAAA")
    b = _write(tmp_path / "b.jpg", b"BBBB")
    trash.trash(tmp_path, "dedupe", [a])
    trash.trash(tmp_path, "clean-blur", [b])

    report = trash.undo(tmp_path)  # no operation_id -> most recent (clean-blur)

    assert report.restored == 1
    assert b.exists()
    assert not a.exists()


def test_undo_is_idempotent(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.jpg", b"AAAA")
    manifest = trash.trash(tmp_path, "dedupe", [a])

    first = trash.undo(tmp_path, manifest.operation_id)
    second = trash.undo(tmp_path, manifest.operation_id)

    assert first.restored == 1
    assert second.restored == 0
    assert second.already_restored == 1
    assert a.exists()


def test_undo_survives_a_simulated_restart(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.jpg", b"AAAA")
    manifest = trash.trash(tmp_path, "dedupe", [a])
    operation_id = manifest.operation_id
    del manifest  # nothing in memory; undo must read the manifest from disk

    report = trash.undo(tmp_path, operation_id)

    assert report.restored == 1
    assert a.exists()


def test_undo_occupied_path_restores_alongside_with_suffix(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.jpg", b"original")
    manifest = trash.trash(tmp_path, "dedupe", [a])
    assert not a.exists()

    # A new file has since taken the original path.
    _write(a, b"new-file-here")

    report = trash.undo(tmp_path, manifest.operation_id)

    assert report.restored == 1
    assert report.renamed == 1
    assert a.read_bytes() == b"new-file-here"  # untouched
    restored = tmp_path / "a (restored).jpg"
    assert restored.exists()
    assert restored.read_bytes() == b"original"


def test_undo_unknown_operation_raises(tmp_path: Path) -> None:
    with pytest.raises(trash.TrashOperationNotFoundError):
        trash.undo(tmp_path, "does-not-exist")


def test_two_operations_with_colliding_relative_paths_stay_distinct(tmp_path: Path) -> None:
    first = _write(tmp_path / "dup.jpg", b"first-content")
    manifest1 = trash.trash(tmp_path, "dedupe", [first])

    second = _write(tmp_path / "dup.jpg", b"second-content")
    manifest2 = trash.trash(tmp_path, "dedupe", [second])

    assert manifest1.operation_id != manifest2.operation_id

    # Both were trashed, so "dup.jpg" is free again: op1's undo lands directly on it.
    report1 = trash.undo(tmp_path, manifest1.operation_id)
    assert report1.renamed == 0
    assert (tmp_path / "dup.jpg").read_bytes() == b"first-content"

    # op2's undo now finds "dup.jpg" occupied (by op1's restored file) and renames.
    report2 = trash.undo(tmp_path, manifest2.operation_id)
    assert report2.restored == 1
    assert report2.renamed == 1
    assert (tmp_path / "dup.jpg").read_bytes() == b"first-content"
    assert (tmp_path / "dup (restored).jpg").read_bytes() == b"second-content"


# --- list_operations / purge -------------------------------------------------------------


def test_list_operations_empty_when_no_trash(tmp_path: Path) -> None:
    assert trash.list_operations(tmp_path) == []


def test_list_operations_sorted_newest_first(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.jpg")
    b = _write(tmp_path / "b.jpg")
    m1 = trash.trash(tmp_path, "dedupe", [a])
    m2 = trash.trash(tmp_path, "clean-blur", [b])

    ops = trash.list_operations(tmp_path)

    assert [o.operation_id for o in ops] == [m2.operation_id, m1.operation_id]
    assert ops[0].file_count == 1
    assert ops[0].finalized is True


def test_purge_removes_only_operations_older_than_retention(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    a = _write(tmp_path / "a.jpg")
    b = _write(tmp_path / "b.jpg")
    old_manifest = trash.trash(tmp_path, "dedupe", [a])
    new_manifest = trash.trash(tmp_path, "clean-blur", [b])

    # Backdate the old operation's manifest so it falls outside the retention window.
    old_manifest.created_at = datetime.now(UTC) - timedelta(days=40)
    trash._write_manifest(old_manifest)

    report = trash.purge(tmp_path, older_than=timedelta(days=30))

    assert report.purged_operations == 1
    remaining = {o.operation_id for o in trash.list_operations(tmp_path)}
    assert remaining == {new_manifest.operation_id}
    assert not old_manifest.operation_dir.exists()


def test_purge_never_runs_without_explicit_older_than(tmp_path: Path) -> None:
    # purge() has no default retention — a caller must always choose one explicitly.
    import inspect

    sig = inspect.signature(trash.purge)
    assert sig.parameters["older_than"].default is inspect.Parameter.empty


def test_trash_size_sums_all_operations(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.jpg", b"1234")
    b = _write(tmp_path / "b.jpg", b"12345678")
    trash.trash(tmp_path, "dedupe", [a])
    trash.trash(tmp_path, "clean-blur", [b])

    assert trash.trash_size(tmp_path) == 12


# --- cross-filesystem fallback ------------------------------------------------------------


def test_cross_filesystem_move_falls_back_to_copy_verify_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = _write(tmp_path / "a.jpg", b"cross-fs-content")
    original_rename = Path.rename

    def _fake_rename(self: Path, target: str | Path) -> Path:
        if self == a:
            raise OSError(errno.EXDEV, "cross-device link")
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", _fake_rename)

    manifest = trash.trash(tmp_path, "dedupe", [a])

    assert not a.exists()
    entry = manifest.files[0]
    assert entry.status == "trashed"
    assert entry.trash_path is not None
    assert entry.trash_path.read_bytes() == b"cross-fs-content"

    # Undo must also fall back across the (still-mocked) filesystem boundary.
    report = trash.undo(tmp_path, manifest.operation_id)
    assert report.restored == 1
    assert a.read_bytes() == b"cross-fs-content"


# --- OS backend --------------------------------------------------------------------------


def test_os_backend_sends_via_send2trash_and_cannot_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []
    monkeypatch.setattr("send2trash.send2trash", lambda p: sent.append(p))
    a = _write(tmp_path / "a.jpg", b"AAAA")

    manifest = trash.trash(tmp_path, "dedupe", [a], backend="os")

    assert sent == [str(a)]
    assert manifest.files[0].status == "trashed"
    assert manifest.files[0].trash_path is None

    report = trash.undo(tmp_path, manifest.operation_id)
    assert report.failed == 1
    assert report.restored == 0


# --- exclusion from scanning --------------------------------------------------------------


def test_dedupe_scan_excludes_photorganizer_trash_dir(tmp_path: Path) -> None:
    _write(tmp_path / "a.jpg", b"X" * 4096)
    dup = _write(tmp_path / "b.jpg", b"X" * 4096)

    manifest = trash.trash(tmp_path, "dedupe", [dup])
    assert manifest.files[0].trash_path is not None

    # A second identical file dropped in fresh must not be "grouped" with the trashed
    # copy sitting under .photorganizer/trash — that directory is excluded from scanning.
    groups = dedupe.Dedupe(tmp_path).find()
    assert groups == []


def test_clean_iter_files_excludes_photorganizer_dir(tmp_path: Path) -> None:
    _write(tmp_path / ".photorganizer" / "trash" / "op" / "ghost.jpg", b"not-a-real-scan-hit")
    real = _write(tmp_path / "real.jpg", b"real-content")

    found = clean._iter_files(tmp_path, {".jpg"})

    assert found == [real]


# --- Portability and crash recovery --------------------------------------------------------


def _remount(tmp_path: Path) -> tuple[Path, Path]:
    """A library with one trashed photo, whose drive comes back under another path."""
    old = tmp_path / "TOSHIBA EXT"
    _write(old / "2024" / "a.jpg", b"AAAA")
    trash.trash(old, "clean-blur", [old / "2024" / "a.jpg"])
    new = tmp_path / "TOSHIBA EXT1"
    old.rename(new)
    return old, new


def test_undo_works_after_the_drive_is_mounted_elsewhere(tmp_path: Path) -> None:
    _old, new = _remount(tmp_path)
    assert trash.undo(new).restored == 1
    assert (new / "2024" / "a.jpg").read_bytes() == b"AAAA"


def test_v1_manifest_with_absolute_paths_is_rebased(tmp_path: Path) -> None:
    old, new = _remount(tmp_path)
    [op] = trash.list_operations(new)
    manifest_path = new / ".photorganizer" / "trash" / op.operation_id / "manifest.json"
    data = json.loads(manifest_path.read_text())
    data["schema_version"] = 1
    op_dir = f"{old}/.photorganizer/trash/{op.operation_id}"
    data["files"][0]["original_path"] = f"{old}/2024/a.jpg"
    data["files"][0]["trash_path"] = f"{op_dir}/2024/a.jpg"
    # An older version gave up on this file for good when undo ran at the wrong mount point.
    data["files"][0]["status"] = "failed"
    manifest_path.write_text(json.dumps(data))

    assert trash.undo(new, op.operation_id).restored == 1
    assert (new / "2024" / "a.jpg").read_bytes() == b"AAAA"
    assert not old.exists()


def test_failed_undo_can_be_retried(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.jpg", b"AAAA")
    manifest = trash.trash(tmp_path, "dedupe", [a])
    trashed = manifest.files[0].trash_path
    assert trashed is not None
    hidden = trashed.rename(tmp_path / "elsewhere")
    assert trash.undo(tmp_path, manifest.operation_id).failed == 1

    hidden.rename(trashed)
    assert trash.undo(tmp_path, manifest.operation_id).restored == 1
    assert a.read_bytes() == b"AAAA"


def test_crash_between_move_and_manifest_write_is_recovered(tmp_path: Path) -> None:
    a, b = _write(tmp_path / "a.jpg", b"AAAA"), _write(tmp_path / "b.jpg", b"BBBB")
    manifest = trash.begin(tmp_path, "dedupe", [a, b])
    target = manifest.files[0].trash_path
    assert target is not None
    a.rename(target)  # the process died here; the manifest still says "pending"

    report = trash.undo(tmp_path, manifest.operation_id)
    assert report.restored == 1
    assert a.read_bytes() == b"AAAA"
    assert b.read_bytes() == b"BBBB"


def test_crash_during_undo_is_recovered(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.jpg", b"AAAA")
    manifest = trash.trash(tmp_path, "dedupe", [a])
    trashed = manifest.files[0].trash_path
    assert trashed is not None
    trashed.rename(a)  # restored, but the manifest still says "trashed"

    report = trash.undo(tmp_path, manifest.operation_id)
    assert (report.already_restored, report.failed) == (1, 0)


def test_manifest_is_not_rewritten_for_every_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = [_write(tmp_path / f"{i}.jpg", str(i).encode()) for i in range(50)]
    writes = 0
    real = trash._write_manifest

    def counting(manifest: trash.TrashManifest) -> None:
        nonlocal writes
        writes += 1
        real(manifest)

    monkeypatch.setattr(trash, "_write_manifest", counting)
    manifest = trash.trash(tmp_path, "dedupe", files)
    assert all(f.status == "trashed" for f in manifest.files)
    assert writes <= 3


def test_session_collects_files_into_one_operation(tmp_path: Path) -> None:
    a, b = _write(tmp_path / "a.jpg", b"AAAA"), _write(tmp_path / "b.jpg", b"BBBB")
    with trash.TrashSession(tmp_path, "sync-overwrite") as session:
        assert session.operation_id is None
        assert trash.list_operations(tmp_path) == []  # nothing on disk until it is needed
        session.send(a)
        session.send(b, checksum="beef")
    [op] = trash.list_operations(tmp_path)
    assert (op.file_count, op.finalized) == (2, True)
    assert trash.undo(tmp_path).restored == 2


def test_session_survives_a_crash_before_it_is_finalized(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.jpg", b"AAAA")
    session = trash.TrashSession(tmp_path, "sync-overwrite")
    session.send(a)  # never closed
    assert not a.exists()

    assert trash.undo(tmp_path).restored == 1
    assert a.read_bytes() == b"AAAA"


def test_deleted_files_ignores_superseded_and_restored_ones(tmp_path: Path) -> None:
    names = ("cleaned", "deduped", "replaced", "restored", "unknown")
    paths = {n: _write(tmp_path / f"{n}.jpg", n.encode()) for n in names}
    trash.trash(tmp_path, "clean-blur", [paths["cleaned"]], index_lookup=lambda _p: "c1")
    trash.trash(tmp_path, "dedupe", [paths["deduped"]], index_lookup=lambda _p: "c2")
    trash.trash(tmp_path, "sync-overwrite", [paths["replaced"]], index_lookup=lambda _p: "c3")
    undone = trash.trash(tmp_path, "clean-blur", [paths["restored"]], index_lookup=lambda _p: "c4")
    trash.undo(tmp_path, undone.operation_id)
    trash.trash(tmp_path, "clean-blur", [paths["unknown"]])

    assert trash.deleted_files(tmp_path) == {
        ("cleaned.jpg", "c1"),
        ("deduped.jpg", "c2"),
        ("unknown.jpg", hashlib.blake2b(b"unknown", digest_size=32).hexdigest()),
    }
