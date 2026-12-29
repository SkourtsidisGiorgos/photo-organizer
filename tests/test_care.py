"""When were the drives synced and checked, where are they now, and what is due?"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from photorganizer.cli.main import app
from photorganizer.core import care, disks, drive_health, index, library, sync
from photorganizer.core.care import DriveFacts
from photorganizer.core.drive_health import DriveHealth
from test_sync import corrupt_in_place, make_lib

NOW = datetime(2026, 6, 15, 12, tzinfo=UTC)


@pytest.fixture
def libs(tmp_path: Path) -> tuple[Path, Path]:
    for name in "ab":
        (tmp_path / name).mkdir()
    files = {f"{i}.jpg": bytes([i]) for i in range(3)}
    return make_lib(tmp_path / "a", files), make_lib(tmp_path / "b", {})


def _sync(a: Path, b: Path) -> sync.SyncReport:
    return sync.execute(sync.plan(sync.compare(a, b)))


def _synced_at(root: Path) -> datetime | None:
    identity = library.peek(root)
    return identity.synced_at if identity else None


# --- Writing down a sync ---------------------------------------------------------------------


def test_a_sync_is_written_down_on_both_drives(libs: tuple[Path, Path]) -> None:
    a, b = libs
    sync.compare(a, b)
    assert _synced_at(a) is None  # comparing different drives is no backup
    _sync(a, b)
    first = _synced_at(a)
    assert first is not None
    assert first == _synced_at(b)
    assert care.look_at(a).added_since == care.look_at(b).added_since == 0

    sync.compare(a, b)  # they are the same, so this counts as well
    again = _synced_at(a)
    assert again is not None
    assert again > first


def test_new_files_have_only_one_copy_until_the_next_sync(libs: tuple[Path, Path]) -> None:
    a, b = libs
    _sync(a, b)
    (a / "new.jpg").write_bytes(b"new")
    index.update(a)
    assert care.look_at(a).added_since == 1
    assert care.look_at(b).added_since == 0
    _sync(a, b)
    assert care.look_at(a).added_since == 0


def test_files_that_come_in_between_compare_and_sync_are_not_forgotten(
    libs: tuple[Path, Path],
) -> None:
    a, b = libs
    plan = sync.plan(sync.compare(a, b))
    (a / "late.jpg").write_bytes(b"late")
    index.update(a)
    sync.execute(plan)
    assert _synced_at(a) is None


def test_a_sync_that_failed_or_was_stopped_does_not_count(
    libs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = libs

    class Stopped:
        def is_cancelled(self) -> bool:
            return True

    plan = sync.plan(sync.compare(a, b))
    assert sync.execute(plan, is_cancelled=Stopped()).cancelled
    assert _synced_at(a) is None
    (a / "1.jpg").unlink()
    assert sync.execute(plan).failed == 1
    assert _synced_at(a) is None


def test_the_time_survives_a_mirror_sync(libs: tuple[Path, Path]) -> None:
    a, b = libs
    sync.execute(sync.plan(sync.compare(a, b), "mirror"))
    identity = library.peek(b)
    assert identity is not None
    assert identity.mirror_of == library.peek_id(a)
    assert identity.synced_at is not None


def test_a_check_can_go_on_where_it_was_stopped(libs: tuple[Path, Path]) -> None:
    a, b = libs
    _sync(a, b)
    index.verify(a)
    with index.IndexDB(b) as db:  # only drive A was checked lately
        for entry in db.get_all_entries():
            db.upsert(replace(entry, verified_at=datetime(2020, 1, 1, tzinfo=UTC)))
        db.commit()
    corrupt_in_place(b / "1.jpg")
    read: list[Path] = []

    class Reporter:
        def on_start(self, total_files: int, total_bytes: int) -> None: ...
        def on_file(self, path: Path, bytes_done: int) -> None:
            read.append(path)

        def on_log(self, level: int, message: str) -> None: ...
        def on_done(self, result: object) -> None: ...

    diff = sync.compare(
        a, b, deep_verify=True, trust_checks_within=timedelta(days=1), progress=Reporter()
    )
    assert [e.relative_path for e in diff.by_status("corrupt_b")] == ["1.jpg"]
    assert all(path.is_relative_to(b) for path in read)


# --- Looking at a drive ----------------------------------------------------------------------


def test_looking_at_a_folder_that_is_no_library_leaves_no_trace(tmp_path: Path) -> None:
    facts = care.look_at(tmp_path)
    assert (facts.files, facts.synced_at, facts.checked_at) == (0, None, None)
    assert list(tmp_path.iterdir()) == []
    with pytest.raises(OSError, match="Is the drive connected"):
        care.look_at(tmp_path / "gone")


def test_the_oldest_check_counts(libs: tuple[Path, Path]) -> None:
    a, _b = libs
    index.update(a)
    old = datetime(2020, 1, 1, tzinfo=UTC)
    with index.IndexDB(a) as db:
        entry = db.get("1.jpg")
        assert entry is not None
        db.upsert(replace(entry, hashed_at=old))
        db.commit()
    assert care.look_at(a).checked_at == old
    index.verify(a)
    checked_at = care.look_at(a).checked_at
    assert checked_at is not None
    assert checked_at > NOW - timedelta(days=3650)
    assert checked_at.year > 2020


def test_facts_can_be_saved_and_read_back(libs: tuple[Path, Path]) -> None:
    _sync(*libs)
    facts = replace(care.look_at(libs[0]), health=DriveHealth("warning", "Hm.", 3, 4))
    assert DriveFacts.from_dict(json.loads(json.dumps(facts.to_dict()))) == facts


# --- Finding the drives ----------------------------------------------------------------------


@pytest.fixture
def media(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    media = tmp_path / "media"
    media.mkdir()
    monkeypatch.setattr(disks, "external_drives", lambda: sorted(media.iterdir()))
    return media


def _drive(media: Path, name: str, folder: str = "photos") -> Path:
    root = media / name / folder
    root.mkdir(parents=True)
    library.identify(root)
    return root


def test_empty_places_are_filled_with_connected_drives(media: Path) -> None:
    first, second = _drive(media, "ONE"), _drive(media, "TWO")
    (media / "OTHER" / "music").mkdir(parents=True)
    assert care.locate(["", ""], []) == [str(first), str(second)]
    assert care.locate([str(second), ""], []) == [str(second), str(first)]
    assert care.locate(["/chosen/by hand", str(first)], []) == ["/chosen/by hand", str(first)]


def test_a_drive_is_found_again_under_another_name(media: Path) -> None:
    root = _drive(media, "PHOTOS")
    _drive(media, "ANOTHER")
    known = [care.look_at(root)]
    (media / "PHOTOS").rename(media / "PHOTOS1")
    assert care.locate([str(root), ""], known)[0] == str(media / "PHOTOS1" / "photos")
    assert care.locate([str(root), "/x"], []) == [str(root), "/x"]  # unknown: leave it alone


def test_drive_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(disks, "_PLUGGED_IN", (tmp_path / "media",))
    drive = tmp_path / "media" / "me" / "MY DISK"
    (drive / "photos").mkdir(parents=True)
    monkeypatch.setattr(os.path, "ismount", lambda p: Path(p) == drive)
    assert disks.drive_name(drive / "photos") == "MY DISK"
    assert disks.drive_name(tmp_path) == "This computer"


# --- Reminders -------------------------------------------------------------------------------


def _facts(
    name: str = "ONE", *, synced: int | None = 1, checked: int = 1, seen: int = 0
) -> DriveFacts:
    return DriveFacts(
        root=f"/media/{name}",
        name=name,
        library_id=name,
        seen_at=NOW - timedelta(days=seen),
        files=10,
        synced_at=NOW - timedelta(days=synced) if synced is not None else None,
        added_since=0,
        checked_at=NOW - timedelta(days=checked),
    )


def _texts(*drives: DriveFacts) -> list[str]:
    return [r.text for r in care.reminders(drives, now=NOW)]


def test_nothing_is_due_after_a_recent_sync_and_check() -> None:
    assert _texts(_facts("ONE", synced=30, checked=90), _facts("TWO", synced=30)) == []
    assert _texts() == []


def test_old_syncs_and_checks_are_due() -> None:
    assert _texts(_facts(synced=31)) == ["The last backup was 31 days ago."]
    assert _texts(_facts(checked=91)) == ["ONE was last checked for damaged files 3 months ago."]
    # Seen without the other drive since: the newest sync is the one that counts.
    assert _texts(_facts("ONE", synced=2), _facts("TWO", synced=60, seen=60)) == []
    assert "No backup is on record" in _texts(_facts(synced=None))[0]


def test_a_drive_that_was_left_out_of_the_last_backup_is_named() -> None:
    main = _facts("MAIN", synced=1)
    assert _texts(main, _facts("NEW", synced=None)) == [
        "NEW has no backup yet. Your photos may be on one drive only."
    ]
    assert _texts(main, _facts("OLD", synced=9)) == [
        "OLD was not part of the last backup, so photos may be missing there."
    ]
    # In a drawer since before that backup, as far as this computer knows: it may have been there.
    assert _texts(main, _facts("AWAY", synced=9, seen=9)) == []


def test_files_with_one_copy_and_dying_drives_come_first() -> None:
    late = _facts("OLD", synced=100)
    alone = replace(_facts("ONE"), synced_at=late.synced_at, added_since=1200)
    dying = replace(late, health=DriveHealth("failing", "Replace it."))
    worn = replace(alone, health=DriveHealth("warning", "Plan to replace it."))
    found = care.reminders([worn, dying], now=NOW)
    assert [r.urgent for r in found] == [True, True, False, False]
    assert found[0].text == "OLD: Replace it."
    assert found[1].text.startswith("1,200 file(s) on ONE are not on the other drive")


@pytest.mark.parametrize(
    ("days", "words"),
    [(0, "today"), (1, "yesterday"), (5, "5 days ago"), (75, "2 months ago"), (800, "2 years ago")],
)
def test_in_words(days: int, words: str) -> None:
    assert care.in_words(NOW - timedelta(days=days), NOW) == words


# --- The command -----------------------------------------------------------------------------


def test_the_drives_command(media: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    assert runner.invoke(app, ["drives"]).exit_code == 1
    first, second = _drive(media, "ONE"), _drive(media, "TWO")
    (first / "1.jpg").write_bytes(b"1")
    _sync(first, second)
    result = runner.invoke(app, ["drives"], env={"COLUMNS": "200"})
    assert result.exit_code == 0
    assert result.output.count("today") >= 2

    monkeypatch.setattr(
        drive_health, "check", lambda _f: DriveHealth("failing", "This drive is about to fail.")
    )
    result = runner.invoke(app, ["drives", str(first)], env={"COLUMNS": "200"})
    assert result.exit_code == 1
    assert "about to fail" in result.output
