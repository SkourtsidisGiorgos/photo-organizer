"""Organize must never lose, clobber, or misreport a photo."""

from __future__ import annotations

import errno
import os
from datetime import datetime
from pathlib import Path

import pytest

from photorganizer.core import fileops, organizer, trash
from photorganizer.core.organizer import Organizer
from photorganizer.models import DuplicatePolicy, PlannedMove

_WHEN = datetime(2021, 7, 9, 12, 0).timestamp()


def _file(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (_WHEN, _WHEN))
    return path


def _photos(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file() and ".photorganizer" not in p.parts
    }


@pytest.fixture(autouse=True)
def _no_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(organizer.time, "sleep", lambda _s: None)


def _cross_device(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every rename out of the source behave as if the target were on another drive."""
    real = Path.rename

    def rename(self: Path, target: Path) -> Path:
        if "src" in self.parts:
            raise OSError(errno.EXDEV, "cross-device link")
        return real(self, target)

    monkeypatch.setattr(Path, "rename", rename)


# --- What counts as a duplicate -------------------------------------------------------------


def test_same_name_size_date_and_header_is_still_a_different_photo(tmp_path: Path) -> None:
    """Uncompressed or fixed-size formats: only the picture itself differs."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    header = b"H" * 600
    _file(src / "a.jpg", header + b"beach")
    _file(dst / "2021/07/a.jpg", header + b"party")

    result = Organizer(src, dst).execute()

    assert (result.processed, result.skipped) == (1, 0)
    assert _photos(dst) == {
        "2021/07/a.jpg": header + b"party",
        "2021/07/a_1.jpg": header + b"beach",
    }


def test_organizing_twice_adds_nothing(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _file(src / "card1/a.jpg", b"one")
    _file(src / "card2/a.jpg", b"two")
    Organizer(src, dst).execute()
    first = _photos(dst)
    assert set(first) == {"2021/07/a.jpg", "2021/07/a_1.jpg"}

    again = Organizer(src, dst).execute()
    assert (again.processed, again.skipped) == (0, 2)
    assert _photos(dst) == first


@pytest.mark.parametrize("policy", list(DuplicatePolicy))
@pytest.mark.parametrize("move", [False, True])
def test_organizing_a_library_onto_itself_changes_nothing(
    tmp_path: Path, policy: DuplicatePolicy, move: bool
) -> None:
    _file(tmp_path / "2021/07/a.jpg", b"one")
    _file(tmp_path / "2021/07/a_1.jpg", b"two")
    before = _photos(tmp_path)
    result = Organizer(tmp_path, tmp_path, move_files=move, duplicate_policy=policy).execute()
    assert result.skipped == 2
    assert _photos(tmp_path) == before


def test_names_differing_only_by_case_do_not_collide(tmp_path: Path) -> None:
    """On NTFS/exFAT the second one would silently replace the first."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    _file(src / "x/IMG_1.JPG", b"one")
    _file(src / "y/img_1.jpg", b"two")
    _file(dst / "2021/07/Img_1.Jpg", b"zero")
    Organizer(src, dst).execute()
    names = [Path(p).name.lower() for p in _photos(dst)]
    assert len(names) == len(set(names)) == 3


# --- Replace -------------------------------------------------------------------------------


@pytest.mark.parametrize("move", [False, True])
def test_replaced_file_goes_to_the_trash(tmp_path: Path, move: bool) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _file(src / "a.jpg", b"new")
    _file(dst / "2021/07/a.jpg", b"old")

    result = Organizer(
        src, dst, move_files=move, duplicate_policy=DuplicatePolicy.REPLACE
    ).execute()

    assert _photos(dst) == {"2021/07/a.jpg": b"new"}
    assert (src / "a.jpg").exists() is not move
    assert result.operation_id is not None
    trash.undo(dst, result.operation_id)
    assert (dst / "2021/07/a (restored).jpg").read_bytes() == b"old"


def test_replace_never_applies_within_one_run(tmp_path: Path) -> None:
    """Two cards with the same counter: the second must not replace the first."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    _file(src / "card1/a.jpg", b"one")
    _file(src / "card2/a.jpg", b"two")
    Organizer(src, dst, move_files=True, duplicate_policy=DuplicatePolicy.REPLACE).execute()
    assert sorted(_photos(dst).values()) == [b"one", b"two"]


# --- Transfers -----------------------------------------------------------------------------


def test_failed_copy_leaves_no_partial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _file(src / "a.jpg", b"x" * 1000)
    monkeypatch.setattr(
        fileops.os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError(28, "No space left"))
    )
    result = Organizer(src, dst).execute()
    assert result.failed == 1
    assert _photos(dst) == {}
    assert (src / "a.jpg").exists()


def test_move_across_drives_keeps_the_source_until_the_copy_is_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _file(src / "good.jpg", b"good")
    _file(src / "bad.jpg", b"bad!")
    _cross_device(monkeypatch)
    real_hash = fileops.index._hash_file

    def flaky(path: Path, *args: object) -> bytes:
        return b"garbage" if path.name.startswith("bad") else real_hash(path, *args)

    monkeypatch.setattr(fileops.index, "_hash_file", flaky)
    result = Organizer(src, dst, move_files=True).execute()

    assert (result.processed, result.failed) == (1, 1)
    assert _photos(src) == {"bad.jpg": b"bad!"}
    assert _photos(dst) == {"2021/07/good.jpg": b"good"}


@pytest.mark.parametrize("move", [False, True])
def test_file_that_appeared_after_planning_is_not_overwritten(tmp_path: Path, move: bool) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _file(src / "a.jpg", b"mine")
    engine = Organizer(src, dst, move_files=move)
    plan = engine.plan()
    _file(dst / "2021/07/a.jpg", b"arrived meanwhile")
    assert engine.execute(plan).failed == 1
    assert _photos(dst) == {"2021/07/a.jpg": b"arrived meanwhile"}
    assert (src / "a.jpg").exists()


def test_permission_errors_reach_the_user(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _file(src / "a.jpg", b"x")

    def denied(*_a: object, **_k: object) -> bytes:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(organizer, "copy_verified", denied)
    assert Organizer(src, dst).execute().failed == 1
    assert any(r.levelname == "ERROR" and "Permission denied" in r.message for r in caplog.records)


def test_cancel_during_a_large_copy_leaves_nothing_behind(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _file(src / "a.jpg", b"x" * (3 << 20))
    polls = iter([False, False, True])
    result = Organizer(src, dst).execute(should_cancel=lambda: next(polls, True))
    assert result.cancelled
    assert _photos(dst) == {}


def test_moving_to_another_drive_needs_room_for_the_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _file(src / "a.jpg", b"x")
    engine = Organizer(src, dst, move_files=True)
    margin = organizer._DISK_SAFETY_MARGIN

    class Usage:
        free = margin + 10

    monkeypatch.setattr(organizer.psutil, "disk_usage", lambda _p: Usage())
    engine._check_disk_space(1000)  # same drive: a rename needs no space

    real_stat = Path.stat

    class OtherDrive:
        st_dev = -1

    monkeypatch.setattr(
        Path,
        "stat",
        lambda self, **kw: OtherDrive() if self == dst else real_stat(self, **kw),
    )
    monkeypatch.setattr(Path, "mkdir", lambda *_a, **_k: None)
    with pytest.raises(organizer.DiskSpaceError):
        engine._check_disk_space(1000)


# --- Companions and other files ---------------------------------------------------------------


def _plan_by_name(plan: list[PlannedMove]) -> dict[str, PlannedMove]:
    return {m.source.name: m for m in plan}


def test_iphone_live_photo_moves_as_a_whole(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    for name in ("IMG_1.HEIC", "IMG_1.MOV", "IMG_1.AAE"):
        _file(src / name, name.encode())
    Organizer(src, dst, move_files=True).execute()
    assert _photos(src) == {}
    assert set(_photos(dst)) == {"2021/07/IMG_1.HEIC", "2021/07/IMG_1.MOV", "2021/07/IMG_1.AAE"}


def test_companion_missing_from_an_earlier_run_is_still_added(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _file(src / "a.dng", b"raw")
    Organizer(src, dst).execute()
    _file(src / "a.jpg", b"jpg")

    by_name = _plan_by_name(Organizer(src, dst).plan())
    assert by_name["a.dng"].action == "skip"
    assert by_name["a.jpg"].action == "copy"
    Organizer(src, dst).execute()
    assert _photos(dst) == {"2021/07/a.dng": b"raw", "2021/07/a.jpg": b"jpg"}


def test_files_left_in_the_source_are_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    for name in ("a.jpg", "a.xmp", "orphan.xmp", "notes.txt", "Thumbs.db", "._a.jpg"):
        _file(src / name, name.encode())
    engine = Organizer(src, dst)
    plan = engine.plan()
    assert {p.name for p in engine.left_behind(plan)} == {"orphan.xmp", "notes.txt"}
    engine.execute(plan)
    assert "2 file(s) are not photos or videos" in caplog.text


def test_apple_double_files_are_not_organized_as_photos(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _file(src / "VX1_1.DNG", b"\x00\x05\x16\x07" + b"\x00" * 4092)
    _file(src / "VX1.DNG", b"real raw")
    Organizer(src, dst).execute()
    assert _photos(dst) == {"2021/07/VX1.DNG": b"real raw"}


def test_planning_stops_when_cancelled(tmp_path: Path) -> None:
    for i in range(4):
        _file(tmp_path / "src" / f"{i}.jpg", b"photo %d" % i)
    checks = iter([False, False, True])
    organizer = Organizer(tmp_path / "src", tmp_path / "dst")
    assert len(organizer.plan(should_cancel=lambda: next(checks))) == 2


# --- Organizing a library in place ----------------------------------------------------------


def _library(root: Path) -> Path:
    for name in (
        "2021/07/right.jpg",
        "2021/07/Beach/album.jpg",
        "2021/08/wrong month.jpg",
        "Screenshots/2021/07/screen.jpg",
        "Chats/WhatsApp/2021/chat.jpg",
        "loose.jpg",
    ):
        _file(root / name, name.encode())
    return root


def _organize(source: Path, dest: Path) -> None:
    Organizer(source, dest, move_files=True).execute()


def test_organizing_a_library_keeps_albums_screenshots_and_chats(tmp_path: Path) -> None:
    library = _library(tmp_path / "photos")

    _organize(library, library)

    assert sorted(_photos(library)) == [
        "2021/07/Beach/album.jpg",
        "2021/07/loose.jpg",
        "2021/07/right.jpg",
        "2021/07/wrong month.jpg",
        "Chats/WhatsApp/2021/chat.jpg",
        "Screenshots/2021/07/screen.jpg",
    ]


def test_organizing_one_year_keeps_its_albums(tmp_path: Path) -> None:
    library = _library(tmp_path / "photos")
    _organize(library / "2021", library)
    assert "2021/07/Beach/album.jpg" in _photos(library)


def test_an_album_chosen_as_the_source_is_organized(tmp_path: Path) -> None:
    library = _library(tmp_path / "photos")
    _organize(library / "2021" / "07" / "Beach", library)
    _organize(library / "Screenshots", library)
    photos = _photos(library)
    assert "2021/07/album.jpg" in photos
    assert "2021/07/screen.jpg" in photos


def test_folders_outside_the_library_are_organized_as_before(tmp_path: Path) -> None:
    _file(tmp_path / "download" / "Screenshots" / "x.jpg", b"x")
    _organize(tmp_path / "download", tmp_path / "photos")
    assert list(_photos(tmp_path / "photos")) == ["2021/07/x.jpg"]
