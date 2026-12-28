"""The Backup page: the state of the drives, reminders, and the one button."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PySide6.QtWidgets import QPushButton

from phone_helpers import FakePhone
from photorganizer.core import care, dates, disks, drive_health, index, library, sync
from photorganizer.core.drive_health import DriveHealth
from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views.backup import BackupView
from photorganizer.gui.views.settings import SettingsKey, SettingsStore
from test_sync import corrupt_in_place, tree_digests


@pytest.fixture(autouse=True)
def _surroundings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)
    monkeypatch.setattr(disks, "on_same_disk", lambda _a, _b: False)


@pytest.fixture
def media(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    media = tmp_path / "media"
    media.mkdir()
    monkeypatch.setattr(disks, "external_drives", lambda: sorted(media.iterdir()))
    monkeypatch.setattr(disks, "drive_name", lambda path: path.parent.name)
    return media


@pytest.fixture
def drives(media: Path) -> tuple[Path, Path]:
    found = []
    for name in ("ONE", "TWO"):
        root = media / name / "photos"
        root.mkdir(parents=True)
        (root / "old.jpg").write_bytes(b"old")
        library.identify(root)
        found.append(root)
    return found[0], found[1]


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakePhone:
    return FakePhone(tmp_path / "phone", monkeypatch)


@pytest.fixture
def store(tmp_path: Path) -> SettingsStore:
    return SettingsStore(tmp_path / "settings.json")


@pytest.fixture
def view(qtbot, store: SettingsStore) -> BackupView:
    window = MainWindow(QtLogHandler())
    qtbot.addWidget(window.window)
    view = BackupView(window, store)
    qtbot.addWidget(view.widget)
    view.confirm_delete = lambda _plan: pytest.fail("asked to delete something")
    return view


def _look(qtbot, view: BackupView) -> None:
    with qtbot.waitSignal(view.signals.drives_shown, timeout=10000):
        view.look()


def _click(qtbot, view: BackupView, button: QPushButton) -> None:
    signals = [view.signals.job_finished, view.signals.drives_shown]
    with qtbot.waitSignals(signals, timeout=20000):
        button.click()


def _sync(a: Path, b: Path) -> None:
    sync.execute(sync.plan(sync.compare(a, b)))


def test_it_finds_the_drives_by_itself(
    qtbot, view: BackupView, store: SettingsStore, drives: tuple[Path, Path]
) -> None:
    _sync(*drives)
    with qtbot.waitSignal(view.signals.drives_shown, timeout=10000):
        view.start()
    assert [edit.text() for edit in view.edits] == [str(d) for d in drives]
    assert store.get_str(SettingsKey.LAST_SYNC_ROOT_B) == str(drives[1])
    for label in view.drive_labels:
        assert label.text().startswith("● Connected, 1 files. Last backup today.")
    assert view.note_texts() == ["✓ Nothing is due. Back up after taking new photos."]


def test_it_reminds_from_memory_when_the_drives_are_away(
    qtbot,
    view: BackupView,
    store: SettingsStore,
    drives: tuple[Path, Path],
    media: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _sync(*drives)
    monkeypatch.setattr(
        drive_health, "check", lambda _f: DriveHealth("failing", "This drive is about to fail.")
    )
    _look(qtbot, view)
    media.rename(media.with_name("gone"))
    monkeypatch.setattr(disks, "external_drives", lambda: [])
    later = datetime.now(UTC) + timedelta(days=100)

    class Later(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:  # type: ignore[override]
            return later

    monkeypatch.setattr(care, "datetime", Later)
    window = MainWindow(QtLogHandler())
    qtbot.addWidget(window.window)
    again = BackupView(window, SettingsStore(store.path))
    qtbot.addWidget(again.widget)

    assert all(label.text().startswith("○ Not connected.") for label in again.drive_labels)
    notes = " ".join(again.note_texts())
    assert "ONE: This drive is about to fail." in notes
    assert "The last backup was 3 months ago." in notes


def test_plugging_in_a_drive_is_noticed(
    qtbot, view: BackupView, drives: tuple[Path, Path], media: Path
) -> None:
    media.rename(media.with_name("away"))
    media.mkdir()
    with qtbot.waitSignal(view.signals.drives_shown, timeout=10000):
        view.start()
    assert view.drive_labels[0].text().startswith("Choose the folder")
    media.rmdir()
    media.with_name("away").rename(media)
    with qtbot.waitSignal(view.signals.drives_shown, timeout=15000):
        pass  # the timer has to see it
    assert view.drive_labels[0].text().startswith("● Connected")


def test_the_one_button(
    qtbot, view: BackupView, drives: tuple[Path, Path], fake: FakePhone
) -> None:
    fake.put("DCIM/Camera/new.jpg")
    fake.put("Pictures/Viber/chat.jpg")
    _look(qtbot, view)
    assert "camera" in view.chosen_groups()
    assert "viber" not in view.chosen_groups()  # chats only when asked for
    view.keep_combo.setCurrentIndex(view.keep_combo.findData(0))
    asked: list[int] = []
    view.confirm_delete = lambda plan: bool(asked.append(sum(len(g.files) for g in plan.groups)))

    _click(qtbot, view, view.backup_btn)

    assert asked == [1]
    assert tree_digests(drives[0]) == tree_digests(drives[1])
    assert len(tree_digests(drives[0])) == 2
    assert len(fake.snapshot()) == 2  # the answer was no
    assert "✓ Backup finished. Both drives have all your photos." in view.note_texts()
    assert view.step_labels["phone"].text().startswith("✓")
    assert view.step_labels["drives"].text().startswith("✓")
    assert "Kept everything" in view.step_labels["space"].text()
    assert view.backup_btn.isEnabled()


def test_yes_deletes_from_the_phone(
    qtbot, view: BackupView, drives: tuple[Path, Path], fake: FakePhone
) -> None:
    fake.put("DCIM/Camera/new.jpg")
    _look(qtbot, view)
    view.keep_combo.setCurrentIndex(view.keep_combo.findData(0))
    view.confirm_delete = lambda _plan: True
    view.backup_btn.click()
    qtbot.waitUntil(lambda: "Deleted 1 file(s)" in view.step_labels["space"].text(), timeout=20000)
    qtbot.waitUntil(view.backup_btn.isEnabled, timeout=5000)
    assert fake.snapshot() == {}
    assert view.step_labels["space"].text().startswith("✓")


def test_no_question_when_it_is_not_wanted(
    qtbot, view: BackupView, drives: tuple[Path, Path], fake: FakePhone, store: SettingsStore
) -> None:
    fake.put("DCIM/Camera/new.jpg")
    _look(qtbot, view)
    view.space_check.click()
    assert store.get_bool(SettingsKey.BACKUP_FREE_SPACE) is False
    _click(qtbot, view, view.backup_btn)  # confirm_delete would fail the test
    assert len(fake.snapshot()) == 1


def test_it_says_what_is_missing_or_went_wrong(
    qtbot, view: BackupView, drives: tuple[Path, Path], fake: FakePhone
) -> None:
    view.backup_btn.click()
    assert view.status_label.text() == "Connect both drives first."
    _look(qtbot, view)
    fake.set("locked")
    _click(qtbot, view, view.backup_btn)
    assert view.note_texts()[0].startswith("Not everything worked.")
    assert "Unlock" in view.note_texts()[0]
    assert view.step_labels["phone"].text().startswith("⚠")


def test_files_only_the_user_can_decide_on_are_pointed_out(
    qtbot, view: BackupView, drives: tuple[Path, Path], fake: FakePhone
) -> None:
    fake.set("unplugged")
    (drives[1] / "old.jpg").write_bytes(b"another picture")
    opened: list[object] = []
    view.open_sync = opened.append
    _look(qtbot, view)
    _click(qtbot, view, view.backup_btn)
    text = next(t for t in view.note_texts() if "only you can decide" in t)
    assert "same name but different content" in text
    assert not any("all your photos" in t for t in view.note_texts())
    button = next(b for b in view.widget.findChildren(QPushButton) if b.text() == "Open Sync")
    button.click()
    assert opened == [None]


def test_the_check_finds_damage_and_hands_it_to_sync(
    qtbot, view: BackupView, drives: tuple[Path, Path]
) -> None:
    _sync(*drives)
    corrupt_in_place(drives[1] / "old.jpg")
    _look(qtbot, view)
    opened: list[object] = []
    view.open_sync = opened.append
    _click(qtbot, view, view.check_btn)
    assert view.note_texts()[0].startswith("Files are damaged")
    next(b for b in view.widget.findChildren(QPushButton) if b.text() == "Open Sync").click()
    diff = opened[0]
    assert isinstance(diff, sync.LibraryDiff)
    assert [e.relative_path for e in diff.by_status("corrupt_b")] == ["old.jpg"]


def test_the_check_of_healthy_drives(
    qtbot, view: BackupView, drives: tuple[Path, Path], media: Path
) -> None:
    _sync(*drives)
    _look(qtbot, view)
    _click(qtbot, view, view.check_btn)
    assert "✓ Every file on both drives was read, and none is damaged." in view.note_texts()

    (media / "TWO").rename(media.parent / "TWO")
    _click(qtbot, view, view.check_btn)
    assert "✓ Every file on this drive was read, and none is damaged." in view.note_texts()

    with index.IndexDB(drives[0]) as db:
        db._require_conn().execute("UPDATE files SET verified_at = NULL")
        db.commit()
    corrupt_in_place(drives[0] / "old.jpg")
    _click(qtbot, view, view.check_btn)
    assert view.note_texts()[0].startswith("1 file(s) are damaged")


def test_choices_are_remembered(
    qtbot, view: BackupView, store: SettingsStore, drives: tuple[Path, Path]
) -> None:
    view.group_checks["viber"].click()
    assert "viber" in store.get(SettingsKey.BACKUP_PHONE_GROUPS)
    _look(qtbot, view)
    assert "viber" in view.chosen_groups()


def test_groups_imported_before_are_ticked(
    qtbot, view: BackupView, drives: tuple[Path, Path], fake: FakePhone
) -> None:
    from photorganizer.core import phone

    fake.put("Pictures/Viber/chat.jpg")
    phone.import_from_phone(phone.scan_phone(phone.find_phones()[0], drives[0]), ["viber"])
    assert "viber" not in view.chosen_groups()
    _look(qtbot, view)
    assert "viber" in view.chosen_groups()


def test_old_or_broken_memory_is_ignored(qtbot, store: SettingsStore) -> None:
    store.set(SettingsKey.KNOWN_DRIVES, [{"nonsense": 1}, 5, None])
    window = MainWindow(QtLogHandler())
    qtbot.addWidget(window.window)
    view = BackupView(window, store)
    qtbot.addWidget(view.widget)
    assert view.note_texts() == []
