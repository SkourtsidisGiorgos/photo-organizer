"""The Backup page: the state of the drives, reminders, and the one button."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PySide6.QtWidgets import QPushButton

from phone_helpers import FakePhone
from photorganizer.core import care, dates, disks, drive_health, index, library, plugged, sync
from photorganizer.core.drive_health import DriveHealth
from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views.backup import BackupView
from photorganizer.gui.views.settings import SettingsKey, SettingsStore
from test_sync import corrupt_in_place, tree_digests
from udisks_helpers import FakeUDisks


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
        assert label.text().startswith("Connected, 1 files. Last backup today.")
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

    assert all(label.text().startswith("Not connected.") for label in again.drive_labels)
    assert [dot.text() for dot in again.drive_dots] == ["○", "○"]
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
    assert view.drive_labels[0].text().startswith("Connected")
    assert view.drive_dots[0].text() == "●"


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


# --- Taking drives out, and opening them -----------------------------------------------------


@pytest.fixture
def system(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drives: tuple[Path, Path]
) -> FakeUDisks:
    """Has to come before ``view``, which hides the button if there is no such service."""
    system = FakeUDisks(tmp_path / "udisks", monkeypatch)
    for disk, drive in zip(("sdx", "sdy"), drives, strict=True):
        system.add_drive(disk, mounted=drive.parent)
    return system


def _button(view: BackupView, text: str) -> QPushButton:
    """The newest one: replaced notes are deleted a moment later."""
    return [b for b in view.widget.findChildren(QPushButton) if b.text() == text][-1]


def test_safely_remove(
    qtbot, system: FakeUDisks, view: BackupView, drives: tuple[Path, Path], media: Path
) -> None:
    _look(qtbot, view)
    assert not view.remove_btn.isHidden()
    _click(qtbot, view, view.remove_btn)
    assert view.note_texts()[0] == "✓ You can unplug ONE and TWO now."
    assert system.calls() == ["Unmount sdx1", "PowerOff sdx", "Unmount sdy1", "PowerOff sdy"]

    def watch() -> None:
        view._watch_drives()  # sees the change
        with qtbot.waitSignal(view.signals.drives_shown, timeout=10000):
            view._watch_drives()  # and that it is over

    media.rename(media.with_name("away"))
    media.mkdir()
    watch()
    assert view.note_texts()[0] == "✓ You can unplug ONE and TWO now."
    view._timer.start()
    view._shell.goto("History")
    with qtbot.waitSignal(view.signals.drives_shown, timeout=10000):
        view._shell.goto("Backup")
    assert view.note_texts()[0] == "✓ You can unplug ONE and TWO now."
    media.rmdir()
    media.with_name("away").rename(media)
    watch()  # they are back, so that is old news
    assert not any("unplug" in text for text in view.note_texts())


def test_a_drive_in_use_is_not_called_safe(
    qtbot,
    system: FakeUDisks,
    view: BackupView,
    drives: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(plugged, "_WAIT_IF_BUSY", 0)
    _look(qtbot, view)
    system.goes_wrong("Unmount", "target is busy")
    with (drives[0] / "old.jpg").open("rb"):
        _click(qtbot, view, view.remove_btn)
    text = view.note_texts()[0]
    assert "Don't unplug ONE yet. It is still used by this app, in photos/old.jpg." in text
    assert "✓" not in text
    system.set(wrong={})
    _click(qtbot, view, _button(view, "Try again"))
    assert view.note_texts()[0] == "✓ You can unplug ONE and TWO now."


def test_one_drive_can_be_ready_before_the_other(
    qtbot, system: FakeUDisks, view: BackupView, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(plugged, "_WAIT_IF_BUSY", 0)
    _look(qtbot, view)
    system.goes_wrong("Unmount", "target is busy", times=plugged._TRIES_IF_BUSY)
    _click(qtbot, view, view.remove_btn)
    assert view.note_texts()[0] == ("✓ You can unplug TWO now. Don't unplug ONE yet. It is in use.")
    assert not view._can_unplug
    assert _button(view, "Try again").isEnabled()


@pytest.fixture
def one_closed(
    qtbot, system: FakeUDisks, view: BackupView, media: Path, monkeypatch: pytest.MonkeyPatch
) -> FakeUDisks:
    """Both were seen before. Now TWO is connected, but doesn't open."""
    ids = {"ONE": "UUID-sdx", "TWO": "UUID-sdy"}
    monkeypatch.setattr(disks, "filesystem_id", lambda path: ids[path.parent.name])
    _look(qtbot, view)
    (media / "TWO").rename(media.parent / "TWO")
    system.add_drive("sdy")
    system.set(opens_at=str(media / "TWO"), dirty=True)
    _look(qtbot, view)
    return system


def test_a_drive_that_does_not_open_is_repaired(
    qtbot, one_closed: FakeUDisks, view: BackupView
) -> None:
    assert "TWO is connected, but not open." in view.note_texts()  # not called by its label

    asked: list[str] = []
    view.confirm_repair = lambda name: bool(asked.append(name))
    _button(view, "Open").click()
    qtbot.waitUntil(lambda: asked == ["TWO"], timeout=15000)
    assert "Repair sdy1" not in one_closed.calls()  # the answer was no
    assert "TWO is connected, but not open." in view.note_texts()

    view.confirm_repair = lambda _name: True
    _button(view, "Open").click()
    qtbot.waitUntil(lambda: any("is repaired" in t for t in view.note_texts()), timeout=15000)
    assert one_closed.calls()[-2:] == ["Repair sdy1", "Mount sdy1"]


def test_a_drive_that_just_opens(qtbot, one_closed: FakeUDisks, view: BackupView) -> None:
    one_closed.set(dirty=False)
    view.confirm_repair = lambda _name: pytest.fail("there is nothing to repair")
    _click(qtbot, view, _button(view, "Open"))
    assert one_closed.calls()[-1] == "Mount sdy1"


def test_a_drive_that_can_not_be_repaired(qtbot, one_closed: FakeUDisks, view: BackupView) -> None:
    one_closed.set(beyond_repair=True)
    view.confirm_repair = lambda _name: True
    _button(view, "Open").click()
    qtbot.waitUntil(lambda: any("can't be repaired" in t for t in view.note_texts()), timeout=15000)
    assert "chkdsk" in view.note_texts()[0]
    assert one_closed.calls()[-1] == "Repair sdy1"


def test_closed_drives_do_not_matter_when_both_are_there(
    qtbot, system: FakeUDisks, view: BackupView
) -> None:
    system.add_drive("sdz")
    _look(qtbot, view)
    assert not any("not open" in text for text in view.note_texts())


def test_no_button_where_it_can_not_work(view: BackupView) -> None:
    assert view.remove_btn.isHidden()


def test_photos_imported_on_another_page_are_noticed(
    qtbot, view: BackupView, drives: tuple[Path, Path]
) -> None:
    """After importing an SD card, the page must not go on saying that both drives have it all."""
    with qtbot.waitSignal(view.signals.drives_shown, timeout=10000):
        view.start()
    _click(qtbot, view, view.backup_btn)
    assert view.note_texts()[0] == "✓ Backup finished. Both drives have all your photos."

    view._shell.goto("Import")
    (drives[0] / "from the card.jpg").write_bytes(b"new")
    index.update(drives[0])
    with qtbot.waitSignal(view.signals.drives_shown, timeout=10000):
        view._shell.goto("Backup")
    assert view.note_texts() == [
        "1 file(s) on ONE are not on the other drive yet. If this drive fails, they are lost."
    ]


def test_a_new_empty_drive_is_not_called_backed_up(
    qtbot, view: BackupView, drives: tuple[Path, Path], media: Path
) -> None:
    """The way to replace a broken drive: choose a folder on the new one and back up."""
    with qtbot.waitSignal(view.signals.drives_shown, timeout=10000):
        view.start()
    _click(qtbot, view, view.backup_btn)
    new = media / "NEW" / "photos"
    new.mkdir(parents=True)
    view.edits[1].setText(str(new))
    with qtbot.waitSignal(view.signals.drives_shown, timeout=10000):
        view.edits[1].editingFinished.emit()
        assert view.note_texts() == []  # nothing is known about it yet
    assert view.note_texts() == ["NEW has no backup yet. Your photos may be on one drive only."]

    _click(qtbot, view, view.backup_btn)
    assert view.note_texts() == ["✓ Backup finished. Both drives have all your photos."]
    assert tree_digests(new) == tree_digests(drives[0])
