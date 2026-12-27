"""Tests for the drive-to-drive sync engine (compare / plan / execute / verify)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from photorganizer.core import index, sync
from photorganizer.core.fileops import InsufficientSpaceError
from photorganizer.core.sync import (
    LibraryDiff,
    Resolution,
    compare,
    execute,
    plan,
    verify_identical,
)
from photorganizer.events import CallbackProgressReporter

# --- Helpers ---------------------------------------------------------------------------


def make_lib(root: Path, files: dict[str, bytes]) -> Path:
    """Create a library tree from {relative_path: content}."""
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return root


def tree_digests(root: Path) -> dict[str, bytes]:
    """Independently re-hash every media file under root (never trusts the index)."""
    result: dict[str, bytes] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        if Path(dirpath) == root:
            dirnames[:] = [d for d in dirnames if d != ".photorganizer"]
        for name in filenames:
            path = Path(dirpath) / name
            rel = path.relative_to(root).as_posix()
            result[rel] = hashlib.blake2b(path.read_bytes(), digest_size=32).digest()
    return result


def corrupt_in_place(path: Path) -> None:
    """Flip the file's bytes while preserving size and mtime — simulated bitrot."""
    stat = path.stat()
    original = path.read_bytes()
    path.write_bytes(bytes(b ^ 0xFF for b in original))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))


class FlagToken:
    """Cancellation token flipped externally (e.g. from a progress callback)."""

    def __init__(self) -> None:
        self.cancelled = False

    def is_cancelled(self) -> bool:
        return self.cancelled


@pytest.fixture
def two_libs(tmp_path: Path) -> tuple[Path, Path]:
    """Two libraries with every difference class the diff table names.

    - common.jpg        identical everywhere
    - only_a.jpg        missing_in_b
    - sub/only_b.jpg    missing_in_a
    - diverged.jpg      mismatch (different content both sides)
    """
    a = make_lib(
        tmp_path / "drive_a",
        {
            "common.jpg": b"same-bytes-everywhere",
            "only_a.jpg": b"a-exclusive-content",
            "diverged.jpg": b"version-from-drive-A",
        },
    )
    b = make_lib(
        tmp_path / "drive_b",
        {
            "common.jpg": b"same-bytes-everywhere",
            "sub/only_b.jpg": b"b-exclusive-content",
            "diverged.jpg": b"version-from-drive-B!",
        },
    )
    return a, b


# --- Compare -----------------------------------------------------------------------------


def test_compare_classifies_all_cases(two_libs: tuple[Path, Path]) -> None:
    a, b = two_libs
    diff = compare(a, b)

    by_path = {e.relative_path: e.status for e in diff.entries}
    assert by_path == {
        "common.jpg": "identical",
        "only_a.jpg": "missing_in_b",
        "sub/only_b.jpg": "missing_in_a",
        "diverged.jpg": "mismatch",
    }
    assert diff.complete
    assert not diff.is_identical
    assert diff.counts["identical"] == 1
    assert diff.counts["mismatch"] == 1


def test_compare_carries_metadata(two_libs: tuple[Path, Path]) -> None:
    """The diff has sizes/hashes/mtimes so plan() never re-reads disks."""
    a, b = two_libs
    diff = compare(a, b)

    entry = next(e for e in diff.entries if e.relative_path == "only_a.jpg")
    assert entry.a is not None
    assert entry.b is None
    assert entry.a.size == len(b"a-exclusive-content")
    assert entry.a.digest == tree_digests(a)["only_a.jpg"]
    assert entry.a.mtime_ns == (a / "only_a.jpg").stat().st_mtime_ns


def test_compare_detects_corruption_with_deep_verify(tmp_path: Path) -> None:
    """Bitrot (same size+mtime, changed bytes) classifies as corrupt_a/corrupt_b."""
    a = make_lib(tmp_path / "a", {"photo.jpg": b"precious-memory-bytes"})
    b = make_lib(tmp_path / "b", {"photo.jpg": b"precious-memory-bytes"})
    index.update(a)
    index.update(b)

    corrupt_in_place(a / "photo.jpg")

    diff = compare(a, b, deep_verify=True)
    entry = diff.entries[0]
    assert entry.status == "corrupt_a"
    # The corrupt side's state carries the *actual* on-disk digest.
    assert entry.a is not None and entry.b is not None
    assert entry.a.digest == tree_digests(a)["photo.jpg"]
    assert entry.a.digest != entry.b.digest


def test_compare_without_deep_verify_misses_corruption(tmp_path: Path) -> None:
    """Documents the trade-off: no deep_verify -> stale digest -> 'identical'."""
    a = make_lib(tmp_path / "a", {"photo.jpg": b"precious-memory-bytes"})
    b = make_lib(tmp_path / "b", {"photo.jpg": b"precious-memory-bytes"})
    index.update(a)
    index.update(b)
    corrupt_in_place(a / "photo.jpg")

    diff = compare(a, b)
    assert diff.entries[0].status == "identical"


def test_compare_refreshes_stale_indexes(two_libs: tuple[Path, Path]) -> None:
    """compare() must update() both sides — stale indexes silently lie."""
    a, b = two_libs
    compare(a, b)  # builds indexes

    (a / "new_arrival.jpg").write_bytes(b"added-after-first-compare")

    diff = compare(a, b)
    by_path = {e.relative_path: e.status for e in diff.entries}
    assert by_path["new_arrival.jpg"] == "missing_in_b"


def test_compare_excludes_photorganizer_dir(two_libs: tuple[Path, Path]) -> None:
    a, b = two_libs
    diff = compare(a, b)
    assert all(not e.relative_path.startswith(".photorganizer") for e in diff.entries)


def test_case_conflict_detected_not_clobbered(tmp_path: Path) -> None:
    a = make_lib(tmp_path / "a", {"IMG_1.JPG": b"uppercase-version"})
    b = make_lib(tmp_path / "b", {"img_1.jpg": b"lowercase-version"})

    diff = compare(a, b)
    assert len(diff.case_conflicts) == 1
    conflict = diff.case_conflicts[0]
    assert conflict.variants == ("IMG_1.JPG", "img_1.jpg")
    assert conflict.in_a == ("IMG_1.JPG",)
    assert conflict.in_b == ("img_1.jpg",)

    # Conflicted paths are excluded from the plan in both modes.
    for mode in ("additive", "mirror"):
        p = plan(diff, mode)  # type: ignore[arg-type]
        assert p.items == []
        assert p.case_conflicts == diff.case_conflicts

    execute(plan(diff))
    assert not (b / "IMG_1.JPG").exists()
    assert not (a / "img_1.jpg").exists()


# --- Additive mode -----------------------------------------------------------------------


def test_additive_yields_union_both_drives(two_libs: tuple[Path, Path]) -> None:
    a, b = two_libs
    diff = compare(a, b)
    report = execute(plan(diff, "additive"))

    assert report.copied == 2
    assert report.failed == 0
    assert (b / "only_a.jpg").read_bytes() == b"a-exclusive-content"
    assert (a / "sub" / "only_b.jpg").read_bytes() == b"b-exclusive-content"
    # Mismatch untouched, reported for decision.
    assert report.needs_decision == 1
    assert (a / "diverged.jpg").read_bytes() == b"version-from-drive-A"
    assert (b / "diverged.jpg").read_bytes() == b"version-from-drive-B!"


def test_additive_resolutions_keep_a_keep_b(tmp_path: Path) -> None:
    a = make_lib(tmp_path / "a", {"x.jpg": b"AAAA-version", "y.jpg": b"a-side-y"})
    b = make_lib(tmp_path / "b", {"x.jpg": b"BBBB-version", "y.jpg": b"b-side-yy"})

    diff = compare(a, b)
    resolutions: dict[str, Resolution] = {"x.jpg": "keep_a", "y.jpg": "keep_b"}
    report = execute(plan(diff, "additive", resolutions=resolutions))

    assert report.overwritten == 2
    assert (b / "x.jpg").read_bytes() == b"AAAA-version"
    assert (a / "y.jpg").read_bytes() == b"b-side-yy"
    assert verify_identical(a, b).is_identical


def test_plan_rejects_unknown_resolution_paths(two_libs: tuple[Path, Path]) -> None:
    a, b = two_libs
    diff = compare(a, b)
    with pytest.raises(ValueError, match="unknown paths"):
        plan(diff, resolutions={"nope.jpg": "keep_a"})


def test_plan_rejects_incomplete_diff(two_libs: tuple[Path, Path]) -> None:
    a, b = two_libs
    diff = LibraryDiff(root_a=a, root_b=b, complete=False)
    with pytest.raises(ValueError, match="incomplete"):
        plan(diff)


# --- Mirror mode ---------------------------------------------------------------------------


def test_mirror_makes_b_identical_and_quarantines(two_libs: tuple[Path, Path]) -> None:
    a, b = two_libs
    diff = compare(a, b)
    report = execute(plan(diff, "mirror", allow_delete=True))

    assert report.copied == 1  # only_a.jpg -> B
    assert report.overwritten == 1  # diverged.jpg on B
    assert report.quarantined == 1  # sub/only_b.jpg
    assert report.failed == 0

    # B-only file quarantined, never hard-deleted.
    assert not (b / "sub" / "only_b.jpg").exists()
    assert report.quarantine_dir is not None
    quarantined = report.quarantine_dir / "sub" / "only_b.jpg"
    assert quarantined.read_bytes() == b"b-exclusive-content"
    assert ".photorganizer" in quarantined.parts

    # Trees now byte-identical — proven by independent re-hashing, not the index.
    assert tree_digests(a) == tree_digests(b)
    assert verify_identical(a, b).is_identical


def test_mirror_without_allow_delete_keeps_b_only(two_libs: tuple[Path, Path]) -> None:
    a, b = two_libs
    report = execute(plan(compare(a, b), "mirror", allow_delete=False))

    assert report.quarantined == 0
    assert (b / "sub" / "only_b.jpg").exists()


def test_mirror_auto_repairs_corrupt_b_from_a(tmp_path: Path) -> None:
    a = make_lib(tmp_path / "a", {"photo.jpg": b"the-good-bytes"})
    b = make_lib(tmp_path / "b", {"photo.jpg": b"the-good-bytes"})
    index.update(a)
    index.update(b)
    corrupt_in_place(b / "photo.jpg")

    diff = compare(a, b, deep_verify=True)
    assert diff.entries[0].status == "corrupt_b"

    report = execute(plan(diff, "mirror"))
    assert report.overwritten == 1
    assert (b / "photo.jpg").read_bytes() == b"the-good-bytes"


# --- Corruption repair ------------------------------------------------------------------------


def test_corrupt_a_repaired_only_via_explicit_resolution(tmp_path: Path) -> None:
    a = make_lib(tmp_path / "a", {"photo.jpg": b"the-good-bytes"})
    b = make_lib(tmp_path / "b", {"photo.jpg": b"the-good-bytes"})
    index.update(a)
    index.update(b)
    corrupt_in_place(a / "photo.jpg")

    # Without a resolution nothing is written — in either mode.
    for mode in ("additive", "mirror"):
        diff = compare(a, b, deep_verify=True)
        report = execute(plan(diff, mode))  # type: ignore[arg-type]
        assert report.needs_decision == 1
        assert report.copied == report.overwritten == 0
        assert (a / "photo.jpg").read_bytes() != b"the-good-bytes"

    # Explicit keep_b repairs A from B; repaired hash matches B's.
    diff = compare(a, b, deep_verify=True)
    report = execute(plan(diff, "additive", resolutions={"photo.jpg": "keep_b"}))
    assert report.overwritten == 1
    assert tree_digests(a)["photo.jpg"] == tree_digests(b)["photo.jpg"]
    assert (a / "photo.jpg").read_bytes() == b"the-good-bytes"


# --- Execution safety -----------------------------------------------------------------------


def test_copy_verify_failure_leaves_destination_untouched(two_libs: tuple[Path, Path]) -> None:
    """Source changes after compare -> digest check fails -> dest original intact."""
    a, b = two_libs
    p = plan(compare(a, b), "mirror")  # will overwrite diverged.jpg on B

    # Tamper with the source after planning.
    (a / "diverged.jpg").write_bytes(b"tampered-post-compare")

    report = execute(p)
    failed_paths = [f.relative_path for f in report.failed_files]
    assert "diverged.jpg" in failed_paths
    # Original destination bytes untouched, no temp litter.
    assert (b / "diverged.jpg").read_bytes() == b"version-from-drive-B!"
    assert not list(b.rglob(f"*{sync._TMP_SUFFIX}"))


def test_cancellation_leaves_no_partial_files_and_rerun_completes(tmp_path: Path) -> None:
    a = make_lib(
        tmp_path / "a",
        {f"f{i}.jpg": bytes([i]) * 4096 for i in range(4)},
    )
    b = make_lib(tmp_path / "b", {})
    b.mkdir(exist_ok=True)

    token = FlagToken()
    copied: list[Path] = []

    def on_file(path: Path, size: int) -> None:
        copied.append(path)
        token.cancelled = True  # cancel after the first completed file

    p = plan(compare(a, b), "additive")
    report = execute(
        p,
        progress=CallbackProgressReporter(on_file=on_file),
        is_cancelled=token,
    )

    assert report.cancelled
    assert report.copied == 1
    # No partial files anywhere: every present file is complete, no temp litter.
    assert not list(b.rglob(f"*{sync._TMP_SUFFIX}"))
    for rel, digest in tree_digests(b).items():
        assert digest == tree_digests(a)[rel]

    # Re-running compare+plan+execute finishes the sync.
    report2 = execute(plan(compare(a, b), "additive"))
    assert report2.copied == 3
    assert verify_identical(a, b).is_identical


def test_stale_tmp_files_cleaned_on_next_run(two_libs: tuple[Path, Path]) -> None:
    a, b = two_libs
    stale = b / ("half_copied.jpg" + sync._TMP_SUFFIX)
    stale.write_bytes(b"partial-garbage")

    execute(plan(compare(a, b), "additive"))
    assert not stale.exists()


def test_insufficient_space_fails_before_writing(
    two_libs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = two_libs
    p = plan(compare(a, b), "additive")

    class FakeUsage:
        total = 100
        used = 99
        free = 1

    monkeypatch.setattr("shutil.disk_usage", lambda _root: FakeUsage())

    with pytest.raises(InsufficientSpaceError, match="Not enough free space"):
        execute(p)
    # Nothing was written.
    assert not (b / "only_a.jpg").exists()


def test_unreadable_source_fails_per_file_and_continues(tmp_path: Path) -> None:
    a = make_lib(tmp_path / "a", {"readable.jpg": b"fine-content", "locked.jpg": b"cant-read-me"})
    b = make_lib(tmp_path / "b", {})
    b.mkdir(exist_ok=True)

    p = plan(compare(a, b), "additive")
    (a / "locked.jpg").chmod(0)
    try:
        report = execute(p)
    finally:
        (a / "locked.jpg").chmod(0o644)

    assert report.failed == 1
    assert report.failed_files[0].relative_path == "locked.jpg"
    assert report.copied == 1
    assert (b / "readable.jpg").read_bytes() == b"fine-content"


def test_zero_byte_source_reported_and_skipped(tmp_path: Path) -> None:
    a = make_lib(tmp_path / "a", {"empty.jpg": b"", "real.jpg": b"real-content"})
    b = make_lib(tmp_path / "b", {})
    b.mkdir(exist_ok=True)

    p = plan(compare(a, b), "additive")
    zero_items = [i for i in p.items if i.relative_path == "empty.jpg"]
    assert zero_items[0].action == "skip"

    report = execute(p)
    assert report.skipped == 1
    assert report.copied == 1
    assert not (b / "empty.jpg").exists()


def test_mtime_preserved_on_copy(tmp_path: Path) -> None:
    a = make_lib(tmp_path / "a", {"photo.jpg": b"dated-content"})
    b = make_lib(tmp_path / "b", {})
    b.mkdir(exist_ok=True)
    os.utime(a / "photo.jpg", ns=(1_600_000_000_000_000_000, 1_600_000_000_123_456_789))

    execute(plan(compare(a, b), "additive"))
    assert (b / "photo.jpg").stat().st_mtime_ns == 1_600_000_000_123_456_789


def test_dest_index_updated_as_files_land(two_libs: tuple[Path, Path]) -> None:
    """Post-sync update() re-hashes nothing — copies were indexed as they landed."""
    a, b = two_libs
    execute(plan(compare(a, b), "additive"))

    for root in (a, b):
        report = index.update(root)
        assert report.added == 0
        assert report.updated == 0


# --- verify_identical -----------------------------------------------------------------------


def test_verify_identical_reports_differences(two_libs: tuple[Path, Path]) -> None:
    a, b = two_libs
    report = verify_identical(a, b)

    assert not report.is_identical
    assert report.missing_in_b == ["only_a.jpg"]
    assert report.missing_in_a == ["sub/only_b.jpg"]
    assert report.mismatched == ["diverged.jpg"]
    assert report.identical == 1


def test_verify_identical_clean_after_mirror(two_libs: tuple[Path, Path]) -> None:
    a, b = two_libs
    execute(plan(compare(a, b), "mirror", allow_delete=True))

    report = verify_identical(a, b)
    assert report.is_identical
    assert report.identical == 3
    # And prove it independently, without trusting any index.
    assert tree_digests(a) == tree_digests(b)


def test_verify_identical_deep_flags_corruption(tmp_path: Path) -> None:
    a = make_lib(tmp_path / "a", {"photo.jpg": b"the-good-bytes"})
    b = make_lib(tmp_path / "b", {"photo.jpg": b"the-good-bytes"})
    index.update(a)
    index.update(b)
    corrupt_in_place(b / "photo.jpg")

    report = verify_identical(a, b, deep_verify=True)
    assert not report.is_identical
    assert report.corrupt_b == ["photo.jpg"]
