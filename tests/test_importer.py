"""Tests for the import wizard (plan_import / execute_import)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from photorganizer.core import index
from photorganizer.core.importer import (
    ImportOverlapError,
    execute_import,
    plan_import,
)
from photorganizer.events import CallbackProgressReporter
from photorganizer.models import DuplicatePolicy

# --- Helpers ---------------------------------------------------------------------------


def make_tree(root: Path, files: dict[str, bytes]) -> Path:
    """Create a directory tree from {relative_path: content}."""
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return root


def tree_digests(root: Path) -> dict[str, bytes]:
    """Independently re-hash every file under root (never trusts the index)."""
    result: dict[str, bytes] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        if Path(dirpath) == root:
            dirnames[:] = [d for d in dirnames if d != ".photorganizer"]
        for name in filenames:
            path = Path(dirpath) / name
            rel = path.relative_to(root).as_posix()
            result[rel] = hashlib.blake2b(path.read_bytes(), digest_size=32).digest()
    return result


class FlagToken:
    """Cancellation token flipped externally (e.g. from a progress callback)."""

    def __init__(self) -> None:
        self.cancelled = False

    def is_cancelled(self) -> bool:
        return self.cancelled


@pytest.fixture
def seeded_library(tmp_path: Path) -> Path:
    """A library that already contains one photo, indexed."""
    lib = make_tree(tmp_path / "library", {"2021/07/vacation.jpg": b"already-here-bytes"})
    index.update(lib)
    return lib


# --- plan_import: classification ---------------------------------------------------------


def test_new_file_classified_new(tmp_path: Path, seeded_library: Path) -> None:
    source = make_tree(tmp_path / "card", {"DCIM/new_photo.jpg": b"brand-new-content"})
    plan = plan_import(source, seeded_library)

    assert plan.counts == {"new": 1, "already_imported": 0, "duplicate_in_source": 0}
    item = plan.items[0]
    assert item.classification == "new"
    assert item.source == source / "DCIM" / "new_photo.jpg"
    assert item.dest.parent == seeded_library / str(item.taken.year) / f"{item.taken.month:02d}"


def test_already_imported_detected_under_different_filename(
    tmp_path: Path, seeded_library: Path
) -> None:
    """The killer feature: same bytes, different name -> already_imported, not new."""
    source = make_tree(
        tmp_path / "card", {"whatsapp_export_12345.jpg": b"already-here-bytes"}
    )
    plan = plan_import(source, seeded_library)

    assert plan.counts["already_imported"] == 1
    assert plan.counts["new"] == 0
    assert plan.items[0].classification == "already_imported"


def test_reimporting_same_card_imports_zero(tmp_path: Path, seeded_library: Path) -> None:
    source = make_tree(tmp_path / "card", {"DCIM/photo.jpg": b"fresh-off-the-card"})

    plan1 = plan_import(source, seeded_library)
    report1 = execute_import(plan1)
    assert report1.imported == 1

    plan2 = plan_import(source, seeded_library)
    report2 = execute_import(plan2)
    assert report2.imported == 0
    assert report2.skipped_already_present == 1


def test_duplicate_within_source_imports_one(tmp_path: Path, seeded_library: Path) -> None:
    source = make_tree(
        tmp_path / "card",
        {
            "DCIM/IMG_001.jpg": b"burst-duplicate-content",
            "DCIM/IMG_001_copy.jpg": b"burst-duplicate-content",
        },
    )
    plan = plan_import(source, seeded_library)

    assert plan.counts == {"new": 1, "already_imported": 0, "duplicate_in_source": 1}
    report = execute_import(plan)
    assert report.imported == 1
    assert report.skipped_source_duplicate == 1


def test_zero_supported_files_is_friendly_empty_state(tmp_path: Path, seeded_library: Path) -> None:
    source = tmp_path / "card"
    (source / "DCIM").mkdir(parents=True)
    (source / "DCIM" / "readme.txt").write_text("not a photo")

    plan = plan_import(source, seeded_library)
    assert plan.items == []
    assert plan.new_items == []

    report = execute_import(plan)
    assert report.imported == 0
    assert report.failed == 0


# --- Destination resolution / duplicate policy --------------------------------------------


def test_rename_collision_same_month_different_content(tmp_path: Path) -> None:
    from datetime import datetime

    same_month = datetime(2022, 3, 10, 12, 0, 0).timestamp()

    lib = tmp_path / "library"
    lib.mkdir()
    # Existing library file that a new source file's name will collide with.
    make_tree(lib, {"2022/03/a.jpg": b"existing-library-content"})
    index.update(lib)

    source = make_tree(tmp_path / "card", {"a.jpg": b"different-content-same-name"})
    os.utime(source / "a.jpg", (same_month, same_month))

    plan = plan_import(source, lib, duplicate_policy=DuplicatePolicy.RENAME)

    item = plan.items[0]
    assert item.classification == "new"
    assert item.dest.parent == lib / "2022" / "03"
    assert item.dest.name == "a_1.jpg"

    report = execute_import(plan)
    assert report.imported == 1
    assert (lib / "2022" / "03" / "a_1.jpg").read_bytes() == b"different-content-same-name"
    # Original untouched.
    assert (lib / "2022" / "03" / "a.jpg").read_bytes() == b"existing-library-content"


# --- Execution safety --------------------------------------------------------------------


def test_source_untouched_after_import(tmp_path: Path, seeded_library: Path) -> None:
    source = make_tree(
        tmp_path / "card",
        {"DCIM/one.jpg": b"one-content", "DCIM/two.jpg": b"two-content"},
    )
    before = tree_digests(source)

    plan = plan_import(source, seeded_library)
    execute_import(plan)

    after = tree_digests(source)
    assert before == after


def test_verify_after_copy_lands_correct_bytes(tmp_path: Path, seeded_library: Path) -> None:
    source = make_tree(tmp_path / "card", {"DCIM/photo.jpg": b"pixel-perfect-bytes"})
    plan = plan_import(source, seeded_library)
    item = plan.items[0]

    execute_import(plan)

    assert item.dest.read_bytes() == b"pixel-perfect-bytes"
    assert not list(seeded_library.rglob("*.pimport-tmp"))


def test_dest_index_updated_as_files_land(tmp_path: Path, seeded_library: Path) -> None:
    source = make_tree(tmp_path / "card", {"DCIM/photo.jpg": b"index-me-once"})
    execute_import(plan_import(source, seeded_library))

    report = index.update(seeded_library)
    assert report.added == 0
    assert report.updated == 0


def test_unreadable_file_fails_per_file_and_continues(tmp_path: Path, seeded_library: Path) -> None:
    source = make_tree(
        tmp_path / "card",
        {"DCIM/readable.jpg": b"fine-content", "DCIM/locked.jpg": b"cant-read-me"},
    )
    plan = plan_import(source, seeded_library)

    (source / "DCIM" / "locked.jpg").chmod(0)
    try:
        report = execute_import(plan)
    finally:
        (source / "DCIM" / "locked.jpg").chmod(0o644)

    assert report.imported == 1
    assert report.failed == 1
    assert report.failed_files[0].source == source / "DCIM" / "locked.jpg"


def test_cancellation_leaves_no_partial_files_and_rerun_completes(
    tmp_path: Path, seeded_library: Path
) -> None:
    source = make_tree(
        tmp_path / "card",
        {f"f{i}.jpg": bytes([i]) * 4096 for i in range(4)},
    )
    plan = plan_import(source, seeded_library)

    token = FlagToken()
    copied: list[Path] = []

    def on_file(path: Path, size: int) -> None:
        copied.append(path)
        token.cancelled = True

    report = execute_import(
        plan, progress=CallbackProgressReporter(on_file=on_file), is_cancelled=token
    )
    assert report.cancelled
    assert report.imported == 1
    assert not list(seeded_library.rglob("*.pimport-tmp"))

    plan2 = plan_import(source, seeded_library)
    report2 = execute_import(plan2)
    assert report2.imported == 3


def test_stale_tmp_files_cleaned_on_next_run(tmp_path: Path, seeded_library: Path) -> None:
    stale = seeded_library / ("half_copied.jpg.pimport-tmp")
    stale.write_bytes(b"partial-garbage")

    source = make_tree(tmp_path / "card", {"photo.jpg": b"fresh-content"})
    execute_import(plan_import(source, seeded_library))
    assert not stale.exists()


# --- Overlap refusal -----------------------------------------------------------------------


def test_overlap_refused_when_source_is_library(tmp_path: Path, seeded_library: Path) -> None:
    with pytest.raises(ImportOverlapError, match="overlap"):
        plan_import(seeded_library, seeded_library)


def test_overlap_refused_when_source_is_inside_library(
    tmp_path: Path, seeded_library: Path
) -> None:
    nested = seeded_library / "2021"
    with pytest.raises(ImportOverlapError, match="overlap"):
        plan_import(nested, seeded_library)


def test_overlap_refused_when_library_is_inside_source(tmp_path: Path) -> None:
    source = tmp_path / "card"
    library = source / "nested_library"
    library.mkdir(parents=True)
    with pytest.raises(ImportOverlapError, match="overlap"):
        plan_import(source, library)


# --- Fast mode -----------------------------------------------------------------------------


def test_fast_mode_matches_by_size_and_name(tmp_path: Path) -> None:
    same_size_a = b"A" * 20
    same_size_b = b"B" * 20
    lib = make_tree(tmp_path / "library", {"2021/07/vacation.jpg": same_size_a})
    index.update(lib)

    # Same size + same filename as the library file, but different content —
    # fast mode's weaker guarantee reads this as already imported.
    source = make_tree(tmp_path / "card", {"vacation.jpg": same_size_b})

    plan = plan_import(source, lib, exact=False)
    assert plan.items[0].classification == "already_imported"


def test_fast_mode_still_copies_and_verifies_correctly(
    tmp_path: Path, seeded_library: Path
) -> None:
    source = make_tree(tmp_path / "card", {"DCIM/new_one.jpg": b"genuinely-new-bytes"})
    plan = plan_import(source, seeded_library, exact=False)
    assert plan.items[0].digest is None

    report = execute_import(plan)
    assert report.imported == 1
    assert plan.items[0].dest.read_bytes() == b"genuinely-new-bytes"
