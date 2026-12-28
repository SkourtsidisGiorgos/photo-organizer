"""Import: whoever wipes the card afterwards must be told the truth about what was copied."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from photorganizer.core import fileops, index, trash
from photorganizer.core.fileops import InsufficientSpaceError
from photorganizer.core.importer import (
    ImportPlan,
    ImportResult,
    execute_import,
    is_source_fully_imported,
    plan_import,
)
from photorganizer.core.templates import TemplateError
from photorganizer.models import DuplicatePolicy

_WHEN = 1_625_830_000  # 2021-07-09


def _file(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (_WHEN, _WHEN))
    return path


@pytest.fixture
def card(tmp_path: Path) -> Path:
    (tmp_path / "card").mkdir()
    return tmp_path / "card"


@pytest.fixture
def lib(tmp_path: Path) -> Path:
    (tmp_path / "lib").mkdir()
    return tmp_path / "lib"


def _run(card: Path, lib: Path, **kwargs: object) -> tuple[ImportPlan, ImportResult]:
    plan = plan_import(card, lib, **kwargs)  # type: ignore[arg-type]
    return plan, execute_import(plan)


def _photos(lib: Path) -> dict[str, bytes]:
    return {
        p.relative_to(lib).as_posix(): p.read_bytes()
        for p in lib.rglob("*")
        if p.is_file() and ".photorganizer" not in p.parts
    }


# --- Is it safe to format the card? --------------------------------------------------------


def test_complete_import_is_safe(card: Path, lib: Path) -> None:
    _file(card / "a.jpg", b"a")
    _file(card / "copy of a.jpg", b"a")
    _file(card / ".DS_Store", b"litter")
    assert is_source_fully_imported(*_run(card, lib))
    assert is_source_fully_imported(*_run(card, lib))  # and again, with nothing new


def test_phone_formats_are_imported(card: Path, lib: Path) -> None:
    for name in ("a.HEIC", "b.webp", "c.m4v", "d.3gp", "e.CR3", "f.MTS", "g.tif"):
        _file(card / name, name.encode())
    plan, result = _run(card, lib)
    assert result.imported == 7
    assert is_source_fully_imported(plan, result)


def test_unknown_files_are_listed_and_make_formatting_unsafe(card: Path, lib: Path) -> None:
    _file(card / "a.jpg", b"a")
    memo = _file(card / "memo.m4a", b"voice memo")
    plan, result = _run(card, lib)
    assert plan.left_behind == [memo]
    assert result.failed == 0
    assert not is_source_fully_imported(plan, result)


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores file permissions"
)
def test_unreadable_folder_on_the_card_is_not_ignored(card: Path, lib: Path) -> None:
    _file(card / "a.jpg", b"a")
    _file(card / "DCIM2" / "b.jpg", b"b")
    (card / "DCIM2").chmod(0)
    try:
        plan, result = _run(card, lib)
    finally:
        (card / "DCIM2").chmod(0o755)
    assert plan.left_behind == [card / "DCIM2"]
    assert not is_source_fully_imported(plan, result)


def test_fast_cancelled_and_failed_imports_are_not_safe(card: Path, lib: Path) -> None:
    _file(card / "a.jpg", b"a")
    assert not is_source_fully_imported(*_run(card, lib, exact=False))

    plan = plan_import(card, lib)
    assert is_source_fully_imported(plan, ImportResult())
    assert not is_source_fully_imported(plan, ImportResult(cancelled=True))
    assert not is_source_fully_imported(plan, ImportResult(failed=1))


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores file permissions"
)
def test_library_copy_that_cannot_be_read_does_not_count(card: Path, lib: Path) -> None:
    """The card may hold the last good copy; "already imported" would invite wiping it."""
    _file(lib / "2021/07/a.jpg", b"a")
    index.update(lib)
    _file(card / "a.jpg", b"a")
    (lib / "2021").chmod(0)
    try:
        plan = plan_import(card, lib)
    finally:
        (lib / "2021").chmod(0o755)
    assert plan.counts["already_imported"] == 0


# --- Where files go ----------------------------------------------------------------------------


def test_template_is_honoured(card: Path, lib: Path) -> None:
    _file(card / "a.jpg", b"a")
    _run(card, lib, template="{year}/{month_name}")
    assert _photos(lib) == {"2021/July/a.jpg": b"a"}
    with pytest.raises(TemplateError):
        plan_import(card, lib, template="{bogus}")


def test_replaced_file_goes_to_the_trash(card: Path, lib: Path) -> None:
    _file(lib / "2021/07/a.jpg", b"old")
    _file(card / "a.jpg", b"new")
    _plan, result = _run(card, lib, duplicate_policy=DuplicatePolicy.REPLACE)
    assert _photos(lib) == {"2021/07/a.jpg": b"new"}
    assert result.operation_id is not None
    trash.undo(lib, result.operation_id)
    assert (lib / "2021/07/a (restored).jpg").read_bytes() == b"old"


def test_replace_does_not_apply_between_files_of_one_import(card: Path, lib: Path) -> None:
    _file(card / "100/a.jpg", b"one")
    _file(card / "101/a.jpg", b"two")
    _run(card, lib, duplicate_policy=DuplicatePolicy.REPLACE)
    assert sorted(_photos(lib).values()) == [b"one", b"two"]


def test_import_that_does_not_fit_copies_nothing(
    card: Path, lib: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _file(card / "a.jpg", b"a" * 100)
    plan = plan_import(card, lib)

    class Usage:
        free = 99

    monkeypatch.setattr("shutil.disk_usage", lambda _root: Usage())
    with pytest.raises(InsufficientSpaceError):
        execute_import(plan)
    assert _photos(lib) == {}


def test_imported_files_are_indexed_with_their_date(card: Path, lib: Path) -> None:
    _file(card / "IMG_20210709_101112.jpg", b"a")
    _run(card, lib)
    with index.IndexDB(lib) as db:
        [entry] = db.get_all_entries()
    assert entry.date_source == "filename"
    assert entry.taken_at is not None


# --- Sidecars -----------------------------------------------------------------------------------


def test_sidecars_follow_their_photo(card: Path, lib: Path) -> None:
    _file(lib / "2021/07/IMG_1.jpg", b"an older IMG_1")
    _file(card / "IMG_1.jpg", b"new")
    _file(card / "IMG_1.xmp", b"edits")
    plan, result = _run(card, lib)
    assert _photos(lib)["2021/07/IMG_1_1.jpg"] == b"new"
    assert _photos(lib)["2021/07/IMG_1_1.xmp"] == b"edits"
    assert is_source_fully_imported(plan, result)


def test_identical_sidecars_of_different_photos_are_all_kept(card: Path, lib: Path) -> None:
    for i in range(3):
        _file(card / f"IMG_{i}.HEIC", bytes([i]))
        _file(card / f"IMG_{i}.AAE", b"the same default edit")
    _run(card, lib)
    assert len(_photos(lib)) == 6
    assert plan_import(card, lib).new_items == []  # idempotent


def test_sidecar_shared_by_raw_and_jpg_is_imported_once(card: Path, lib: Path) -> None:
    for suffix in ("dng", "jpg", "xmp"):
        _file(card / f"a.{suffix}", suffix.encode())
    _run(card, lib)
    assert set(_photos(lib)) == {"2021/07/a.dng", "2021/07/a.jpg", "2021/07/a.xmp"}


def test_new_sidecar_joins_a_photo_imported_earlier(card: Path, lib: Path) -> None:
    _file(card / "a.jpg", b"a")
    _run(card, lib)
    (lib / "best").mkdir()
    (lib / "2021/07/a.jpg").rename(lib / "best/beach.jpg")
    _file(card / "a.xmp", b"edits")
    _run(card, lib)
    assert _photos(lib) == {"best/beach.jpg": b"a", "best/beach.xmp": b"edits"}


# --- The parts of one shot stay together ---------------------------------------------------


def test_pair_is_renamed_together(card: Path, lib: Path) -> None:
    """The camera's counter wrapped around: IMG_1.JPG in the library is a different photo.

    Left as IMG_1.DNG, the new RAW would sit next to it, and "clean pairs" would take the old
    photo for its redundant JPG.
    """
    _file(lib / "2021/07/IMG_1.JPG", b"old photo")
    _file(card / "IMG_1.DNG", b"raw")
    _file(card / "IMG_1.JPG", b"jpg")
    _file(card / "IMG_1.xmp", b"<x/>")
    _run(card, lib)
    assert _photos(lib) == {
        "2021/07/IMG_1.JPG": b"old photo",
        "2021/07/IMG_1_1.DNG": b"raw",
        "2021/07/IMG_1_1.JPG": b"jpg",
        "2021/07/IMG_1_1.xmp": b"<x/>",
    }


def test_rest_of_a_pair_joins_the_part_already_imported(card: Path, lib: Path) -> None:
    _file(lib / "trips/lake.jpg", b"jpg")
    _file(lib / "trips/lake.mov", b"another clip")
    _file(card / "IMG_1.DNG", b"raw")
    _file(card / "IMG_1.JPG", b"jpg")
    _file(card / "IMG_1.MOV", b"clip")
    plan, result = _run(card, lib)
    assert (result.imported, result.skipped_already_present) == (2, 1)
    assert _photos(lib)["trips/lake.DNG"] == b"raw"
    assert _photos(lib)["trips/lake_1.MOV"] == b"clip"
    assert _photos(lib)["trips/lake.mov"] == b"another clip"
    assert is_source_fully_imported(plan, result)
    assert _run(card, lib)[1].imported == 0


def test_pair_shares_the_date_of_its_photo(card: Path, lib: Path) -> None:
    """A Live Photo's video often has no date of its own that can be read."""
    _file(card / "IMG_1.HEIC", b"photo")
    os.utime(_file(card / "IMG_1.MOV", b"clip"), (_WHEN + 90 * 86400, _WHEN + 90 * 86400))
    _run(card, lib)
    assert set(_photos(lib)) == {"2021/07/IMG_1.HEIC", "2021/07/IMG_1.MOV"}


def test_pairing_can_be_turned_off(card: Path, lib: Path) -> None:
    _file(lib / "2021/07/IMG_1.JPG", b"old photo")
    _file(card / "IMG_1.DNG", b"raw")
    _file(card / "IMG_1.JPG", b"jpg")
    _run(card, lib, pair_companions=False)
    assert set(_photos(lib)) == {"2021/07/IMG_1.JPG", "2021/07/IMG_1.DNG", "2021/07/IMG_1_1.JPG"}


def test_twins_within_one_pair_are_imported_once(card: Path, lib: Path) -> None:
    _file(card / "IMG_1.jpg", b"same")
    _file(card / "IMG_1.jpeg", b"same")
    plan, result = _run(card, lib)
    assert (result.imported, result.skipped_source_duplicate) == (1, 1)
    assert is_source_fully_imported(plan, result)


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores file permissions"
)
def test_unreadable_half_of_a_pair_does_not_hold_back_the_other(card: Path, lib: Path) -> None:
    raw = _file(card / "IMG_1.DNG", b"raw")
    _file(card / "IMG_1.JPG", b"jpg")
    raw.chmod(0)
    try:
        plan, result = _run(card, lib)
    finally:
        raw.chmod(0o644)
    assert set(_photos(lib).values()) == {b"jpg"}
    assert plan.scan_failures == [raw]
    assert not is_source_fully_imported(plan, result)


def test_known_files_are_shown_where_the_library_has_them(card: Path, lib: Path) -> None:
    _file(lib / "2019" / "trip.jpg", b"same photo")
    _file(card / "IMG_1.jpg", b"same photo")
    _file(card / "IMG_2.jpg", b"new photo")
    _file(card / "copy" / "IMG_3.jpg", b"new photo")

    items = {i.source.name: i for i in plan_import(card, lib).items}

    assert items["IMG_1.jpg"].dest == lib / "2019" / "trip.jpg"
    first, second = items["IMG_2.jpg"], items["IMG_3.jpg"]
    assert {first.classification, second.classification} == {"new", "duplicate_in_source"}
    assert first.dest == second.dest


def test_import_writes_folders_out_once(
    card: Path, lib: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(30):
        _file(card / f"IMG_{i}.jpg", bytes([i]))
    written: list[Path] = []
    monkeypatch.setattr(fileops, "fsync_dir", written.append)

    assert execute_import(plan_import(card, lib)).imported == 30

    assert lib / "2021" / "07" in written
    assert len(written) < 10
    with index.IndexDB(lib) as db:
        assert len(db.get_all_entries()) == 30
