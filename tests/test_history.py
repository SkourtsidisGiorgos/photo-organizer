"""What was done with the photos: written on every drive, shared by a sync, shown to the user."""

from __future__ import annotations

import json
import shutil
from datetime import timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from phone_helpers import FakePhone
from photorganizer.cli.main import app
from photorganizer.core import (
    clean,
    convert,
    dates,
    disks,
    history,
    index,
    library,
    phone,
    phone_space,
    records,
    remove,
    sync,
    trash,
)
from photorganizer.core.backup import back_up
from photorganizer.core.dedupe import Dedupe
from photorganizer.core.importer import execute_import, plan_import
from photorganizer.core.organizer import Organizer
from test_sync import corrupt_in_place, make_lib, tree_digests


@pytest.fixture(autouse=True)
def _two_disks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)
    monkeypatch.setattr(disks, "on_same_disk", lambda _a, _b: False)
    monkeypatch.setattr(disks, "drive_name", lambda folder: f"DRIVE {folder.name.upper()}")


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakePhone:
    fake = FakePhone(tmp_path / "phone", monkeypatch)
    for i in range(3):
        fake.put(f"DCIM/Camera/new{i}.jpg")
    return fake


@pytest.fixture
def drives(tmp_path: Path) -> tuple[Path, Path]:
    a = make_lib(tmp_path / "a", {"1.jpg": b"1"})
    b = make_lib(tmp_path / "b", {"2.jpg": b"2"})
    for drive in (a, b):
        library.identify(drive)
    return a, b


def _texts(*roots: Path) -> list[str]:
    """Oldest first."""
    return [event.text for event in reversed(history.read(*roots))]


def _sync(a: Path, b: Path, mode: sync.SyncMode = "additive") -> sync.SyncReport:
    plan = sync.plan(sync.compare(a, b), mode, allow_delete=True)
    return sync.execute(plan, accept_risks=True)


def _lines(root: Path) -> int:
    return len((root / ".photorganizer" / "history.jsonl").read_text().splitlines())


def _new_on(library_: Path) -> list[str]:
    scan = phone.scan_phone(phone.find_phones()[0], library_)
    return sorted(Path(file.path).name for group in scan.groups for file in group.new)


def _records(root: Path) -> dict[str, phone.ImportRecord]:
    return phone.read_history(root, phone.find_phones()[0])


# --- The files ---------------------------------------------------------------------------------


@pytest.mark.parametrize("tail", ['{"n": 2, "cu', '{"n": 2}', "\x00\x00\x00"])
def test_a_cut_off_line_costs_only_itself(tmp_path: Path, tail: str) -> None:
    path = tmp_path / "deep" / "log.jsonl"
    assert records.read(path) == []
    records.append(path, [])
    assert not path.exists()
    records.append(path, [{"n": 1, "name": "Θάλασσα\udcff"}])
    with path.open("a") as f:
        f.write(tail)

    records.append(path, [{"n": 3}, {"n": 4}])

    found = records.read(path)
    assert found[0] == {"n": 1, "name": "Θάλασσα\udcff"}
    assert [r["n"] for r in found if r["n"] != 2] == [1, 3, 4]


def test_a_line_goes_to_the_library_a_folder_is_in(drives: tuple[Path, Path]) -> None:
    a, b = drives
    album = a / "2024" / "12"
    (album / ".photorganizer").mkdir(parents=True)  # has a trash of its own
    history.note("Something happened.", album, a, b)
    assert _lines(a) == _lines(b) == 1
    assert _texts(a) == _texts(b) == ["Something happened."]
    assert history.read(a) == history.read(b) == history.read(a, b)
    assert not (album / ".photorganizer" / "history.jsonl").exists()


def test_a_line_never_makes_trouble(tmp_path: Path, drives: tuple[Path, Path]) -> None:
    elsewhere = tmp_path / "usb stick"
    elsewhere.mkdir()
    history.note("x", elsewhere, tmp_path / "gone")
    assert list(elsewhere.iterdir()) == []

    a, b = drives
    (a / ".photorganizer" / "history.jsonl").mkdir()
    history.note("x", a, b)
    assert _texts(b) == ["x"]


def test_broken_lines_are_left_out(drives: tuple[Path, Path]) -> None:
    a, _b = drives
    history.note("good", a)
    records.append(
        a / ".photorganizer" / "history.jsonl",
        [{"id": "1"}, {"id": "2", "at": "never", "text": "x"}, {"text": "x", "at": None}],
    )
    (a / ".photorganizer" / "history.jsonl").open("a").write('{"id": "3", "at": "2020-01-01", ')
    history.note("also good", a)
    assert _texts(a) == ["good", "also good"]


def test_drives_give_each_other_their_lines_once(drives: tuple[Path, Path]) -> None:
    a, b = drives
    history.note("first", a)
    history.note("second", b)
    history.note("third", a, problem=True)
    for _ in range(2):
        history.copy_missing(a, b)
        history.copy_missing(b, a)
    assert _texts(a) == _texts(b) == ["first", "second", "third"]
    assert _lines(a) == _lines(b) == 3
    assert history.read(a) == history.read(b)
    assert [event.problem for event in history.read(a)] == [True, False, False]


# --- What gets a line --------------------------------------------------------------------------


def test_import_and_organize(tmp_path: Path, drives: tuple[Path, Path]) -> None:
    a, _b = drives
    card = make_lib(tmp_path / "card", {"x.jpg": b"x", "y.jpg": b"y", "again.jpg": b"1"})
    execute_import(plan_import(card, a))
    execute_import(plan_import(card, a))  # nothing new, so no line
    assert _texts(a) == [f"2 files imported from {card}."]

    Organizer(card, a, move_files=False, dry_run=True).execute()
    assert len(_texts(a)) == 1
    more = make_lib(tmp_path / "more", {"z.jpg": b"z"})
    Organizer(more, a, move_files=True).execute()
    assert _texts(a)[1:] == [f"1 file moved into date folders from {more}."]
    assert not (more / ".photorganizer").exists()


def test_failures_are_told(
    tmp_path: Path, drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = drives

    def fail(*_args: object, **_options: object) -> object:
        raise OSError("disk full")

    monkeypatch.setattr(sync, "copy_verified", fail)
    _sync(a, b)
    (event,) = history.read(a)
    assert event.problem
    assert event.text == "Sync of DRIVE A and DRIVE B. Files: 2 failed."


def test_deleting_and_putting_back(drives: tuple[Path, Path]) -> None:
    a, b = drives
    _sync(a, b)
    start = len(_texts(a, b))

    report = remove.delete_selected(a, [a / "1.jpg", a / "2.jpg"], other_root=b)
    remove.undo(report)

    assert _texts(a, b)[start:] == [
        "Deleted 2 files from DRIVE A and 2 files from DRIVE B (moved to the trash).",
        "2 files put back from the trash of DRIVE A.",
        "2 files put back from the trash of DRIVE B.",
    ]
    remove.delete_selected(b, [b / "1.jpg"])
    assert _texts(b)[-1] == "Deleted 1 file from DRIVE B (moved to the trash)."
    purged = trash.purge(b, older_than=timedelta(0))  # the first two were put back
    assert (purged.purged_operations, purged.purged_files, purged.freed_bytes) == (2, 1, 1)
    assert _texts(b)[-1] == "1 file deleted for good from the trash of DRIVE B, 1 Byte freed."
    lines = _lines(b)
    trash.purge(b, older_than=timedelta(0))
    assert _lines(b) == lines  # an empty trash is no news


def test_photos_that_were_put_back_do_not_count_as_deleted(drives: tuple[Path, Path]) -> None:
    a, _b = drives
    index.update(a)
    remove.undo(remove.delete_selected(a, [a / "1.jpg"]))
    trash.purge(a, older_than=timedelta(0))
    assert trash.deleted_files(a) == set()


def test_cleaning(drives: tuple[Path, Path], make_small_jpeg) -> None:
    a, _b = drives
    make_small_jpeg(a / "tiny.jpg")
    shutil.copy2(a / "tiny.jpg", a / "tiny (1).jpg")
    finder = Dedupe(a, min_size=1)
    finder.apply(finder.find())
    clean.clean_small_images(a)
    assert _texts(a) == []

    finder.apply(finder.find(), delete=True)
    clean.clean_small_images(a, delete=True)
    assert _texts(a) == [
        "1 duplicate deleted (moved to the trash).",
        "1 small image(s) deleted (moved to the trash).",
    ]


def test_converting_writes_only_into_a_library(
    tmp_path: Path, drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        convert,
        "_convert_one",
        lambda _raw, out, *_: (out.parent.mkdir(exist_ok=True), out.touch()),
    )
    raws = make_lib(tmp_path / "raws", {"a.cr2": b"raw"})
    convert.convert_raw_to_jpg(raws, drives[0] / "jpg")
    convert.convert_raw_to_jpg(raws, tmp_path / "for a friend")
    assert _texts(drives[0]) == [f"1 RAW photo converted to JPG in {drives[0] / 'jpg'}."]
    assert not (tmp_path / "for a friend" / ".photorganizer").exists()


def test_a_check_for_damage(drives: tuple[Path, Path]) -> None:
    a, _b = drives
    make_lib(a, {"3.jpg": b"three", "4.jpg": b"four"})
    index.update(a)
    index.verify(a)
    index.verify(a, since=timedelta(days=1))  # nothing was due
    corrupt_in_place(a / "3.jpg")
    (a / "4.jpg").unlink()
    index.verify(a)
    assert _texts(a) == [
        "Check for damage on DRIVE A: 3 files read, all fine.",
        "Check for damage on DRIVE A: 1 file fine, 1 damaged, 1 missing or not readable.",
    ]
    assert [event.problem for event in history.read(a)] == [True, False]


def test_a_whole_backup(fake: FakePhone, drives: tuple[Path, Path]) -> None:
    options = {"groups": ["camera"], "keep_days": 0}
    result = back_up(*drives, **options)
    assert result.space is not None
    phone_space.free_space(result.space, ["camera"])
    back_up(*drives, **options)
    expected = [
        f"3 files copied from {result.device.name}.",
        "Sync of DRIVE A and DRIVE B. Files: 5 copied.",
        f"3 files deleted from {result.device.name}, 93 Bytes freed. "
        "DRIVE A and DRIVE B have them.",
        "Backup: nothing new to copy. DRIVE A and DRIVE B have the same files.",
    ]
    assert _texts(drives[0]) == _texts(drives[1]) == expected


def test_a_backup_says_nothing_new_only_if_that_is_so(
    fake: FakePhone, drives: tuple[Path, Path]
) -> None:
    a, b = drives
    back_up(a, b, groups=["camera"])
    make_lib(a, {"by hand.jpg": b"copied in the file manager"})
    back_up(a, b, groups=["camera"])
    assert _texts(a)[-1] == "Sync of DRIVE A and DRIVE B. Files: 1 copied."

    for photo in a.rglob("new*.jpg"):
        photo.unlink()
    shutil.rmtree(a / ".photorganizer" / "phones")
    back_up(a, b, groups=["camera"])  # only the phone has news, and drive B knows it already
    assert _texts(a)[-1].startswith("3 files copied from ")


# --- What was imported from the phone ----------------------------------------------------------


def test_either_drive_can_take_over(fake: FakePhone, drives: tuple[Path, Path]) -> None:
    a, b = drives
    back_up(a, b, groups=["camera"])
    assert _records(a) == _records(b)
    assert len(_records(b)) == 3
    assert _new_on(b) == []

    gone = next(a.rglob("new1.jpg"))
    remove.delete_selected(a, [gone], other_root=b)
    fake.put("DCIM/Camera/new3.jpg")
    back_up(a, b, groups=["camera"])
    shutil.rmtree(a)  # drive A fails

    a.mkdir()
    fresh = a
    back_up(b, fresh, groups=["camera"])
    assert tree_digests(b) == tree_digests(fresh)
    names = {Path(p).name for p in tree_digests(b)}
    assert names == {"1.jpg", "2.jpg", "new0.jpg", "new2.jpg", "new3.jpg"}  # new1 stays deleted
    assert _records(fresh) == _records(b)
    size = (b / ".photorganizer" / "phones").stat().st_size
    sync.compare(b, fresh)
    assert (b / ".photorganizer" / "phones").stat().st_size == size


def test_a_compare_of_equal_drives_shares_too(fake: FakePhone, drives: tuple[Path, Path]) -> None:
    a, b = drives
    back_up(a, b, groups=["camera"])
    shutil.rmtree(b / ".photorganizer" / "phones")
    assert _new_on(b) == ["new0.jpg", "new1.jpg", "new2.jpg"]
    sync.compare(a, b)
    assert _new_on(b) == []


def test_a_drive_is_not_told_about_files_it_lacks(
    fake: FakePhone, drives: tuple[Path, Path]
) -> None:
    a, b = drives
    scan = phone.scan_phone(phone.find_phones()[0], a)
    phone.import_from_phone(scan, ["camera"])
    ours = next(a.rglob("new0.jpg"))
    theirs = b / ours.relative_to(a)
    theirs.parent.mkdir(parents=True)
    theirs.write_bytes(b"another photo with that name")
    old = {"path": "DCIM/Camera/old.jpg", "size": 1, "modified": 1}  # could be about any file
    records.append(next(a.rglob("*Test*.jsonl")), [old])

    assert _sync(a, b).needs_decision == 1

    assert _new_on(b) == ["new0.jpg"]  # the phone may be the only other place that has it
    assert _new_on(a) == []
    assert (len(_records(a)), len(_records(b))) == (4, 2)

    remove.delete_selected(a, [ours])
    _sync(a, b)
    assert _new_on(b) == []
    assert _records(b) == _records(a)


def test_a_mirrored_drive_gives_nothing_back(fake: FakePhone, drives: tuple[Path, Path]) -> None:
    a, b = drives
    scan = phone.scan_phone(phone.find_phones()[0], b)
    phone.import_from_phone(scan, ["camera"])
    _sync(a, b, "mirror")
    assert _new_on(a) == ["new0.jpg", "new1.jpg", "new2.jpg"]


def test_the_newer_record_of_a_reused_name_wins(drives: tuple[Path, Path]) -> None:
    a, b = drives

    def write(root: Path, *lines: tuple[str, int, str | None]) -> None:
        records.append(
            root / ".photorganizer" / "phones" / "p.jsonl",
            [
                {"path": path, "size": 1, "modified": when, "checksum": sum_, "storage": "s"}
                for path, when, sum_ in lines
            ],
        )

    write(a, ("reused", 200, "aa"), ("no sum here", 1, "bb"), ("only a, no sum", 1, None))
    write(b, ("reused", 100, "cc"), ("no sum here", 1, None))
    for source, dest in ((b, a), (a, b), (b, a), (a, b)):
        phone.copy_missing_records(source, dest)

    found = phone._read_records(b / ".photorganizer" / "phones" / "p.jsonl")
    assert {path: record.checksum for path, record in found.items()} == {
        "reused": "aa",
        "no sum here": "bb",
        "only a, no sum": None,
    }
    lines = (a / ".photorganizer" / "phones" / "p.jsonl").read_text().splitlines()
    assert [json.loads(line)["path"] for line in lines] == [
        "reused",
        "no sum here",
        "only a, no sum",
    ]


def test_a_sync_is_fine_if_the_notes_cannot_be_shared(
    drives: tuple[Path, Path], caplog: pytest.LogCaptureFixture
) -> None:
    a, b = drives
    (b / ".photorganizer" / "history.jsonl").mkdir()
    assert _sync(a, b).failed == 0
    assert tree_digests(a) == tree_digests(b)
    assert "Can't share what" in caplog.text


# --- In a terminal -----------------------------------------------------------------------------


def test_the_history_command(drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = drives
    runner = CliRunner()
    assert runner.invoke(app, ["history"]).exit_code == 1
    assert "Nothing here yet." in runner.invoke(app, ["history", str(a)]).output
    for text in ("one [red]", "two", "three"):
        history.note(text, a, b, problem=text == "two")
    monkeypatch.setattr(disks, "external_drives", lambda: [a, b])
    result = runner.invoke(app, ["history", "-n", "2"])
    assert result.exit_code == 0
    assert [line[18:] for line in result.output.splitlines()[:2]] == ["three", "two"]
    assert "1 older line(s)" in result.output
    assert "one [red]" in runner.invoke(app, ["history"]).output
