"""GUI behaviour that protects the user's photos, or keeps the app from crashing.

Each test here fails on the code as it was before the safety pass: jobs writing into destroyed
widgets, closing mid-job aborting the process, Clean deleting files that were never listed, a
finished sync plan that could be run again, "safe to format" shown when it was not.
"""

from __future__ import annotations

import gc
import logging
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import shiboken6
from PIL import Image
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox, QWidget

from photorganizer.core import busy, index, sync, thumbnails, trash
from photorganizer.core import convert as convert_core
from photorganizer.gui import app as gui_app
from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views import sync as sync_view_module
from photorganizer.gui.views.clean import CleanView
from photorganizer.gui.views.convert import ConvertView
from photorganizer.gui.views.dashboard import DashboardView
from photorganizer.gui.views.duplicates import _COL_THUMB, DuplicatesReviewSection
from photorganizer.gui.views.import_ import ImportView
from photorganizer.gui.views.organize import OrganizeView
from photorganizer.gui.views.settings import SettingsKey, SettingsStore, SettingsView
from photorganizer.gui.views.sync import SyncView
from photorganizer.gui.workers import CancelToken, QtProgressReporter, Worker, running_workers
from photorganizer.models import OperationResult


@pytest.fixture
def store(tmp_path: Path) -> SettingsStore:
    return SettingsStore(tmp_path / "settings.json")


@pytest.fixture
def shell(qtbot) -> MainWindow:
    window = MainWindow(QtLogHandler())
    qtbot.addWidget(window.window)
    return window


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _picture(path: Path, size: tuple[int, int] = (64, 64), color: int = 128) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color=(color, color, color)).save(path, "JPEG", quality=95)
    return path


def _settle(qtbot, signal: Any, action: Callable[[], object]) -> None:
    with qtbot.waitSignal(signal, timeout=8000):
        action()
    QApplication.processEvents()


class _Gate:
    """A job that runs until released or cancelled."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.entered = threading.Event()

    def __call__(self, _rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
        self.entered.set()
        while not self.release.is_set() and not cancel.is_cancelled():
            time.sleep(0.002)
        return OperationResult()


# --- Workers ----------------------------------------------------------------------------


def test_result_for_a_destroyed_widget_is_dropped(qtbot) -> None:
    label = QLabel()
    reporter = QtProgressReporter()
    delivered: list[object] = []
    emitted: list[object] = []

    def job(rep: QtProgressReporter, _cancel: CancelToken) -> OperationResult:
        rep.on_start(1, 1)
        rep.on_file(Path("a.jpg"), 1)
        return OperationResult()

    def touch(*args: object) -> None:
        delivered.append(args)
        label.setText("done")  # raises "Internal C++ object already deleted" if reached

    worker = Worker(job, reporter)
    worker.deliver_to(label, touch, touch, on_started=touch, on_progress=touch)
    worker.finished.connect(emitted.append)
    worker.start()
    shiboken6.delete(label)

    qtbot.waitUntil(lambda: bool(emitted), timeout=5000)
    assert delivered == []


def test_running_worker_survives_losing_its_last_reference(qtbot) -> None:
    owner = QWidget()
    qtbot.addWidget(owner)
    gate = _Gate()
    results: list[object] = []
    worker = Worker(gate, QtProgressReporter())
    worker.deliver_to(owner, results.append, results.append)
    worker.start()
    del worker
    gc.collect()  # used to destroy the QThread while it ran, aborting the process

    gate.release.set()
    qtbot.waitUntil(lambda: len(results) == 1, timeout=5000)
    assert running_workers() == []


# --- Closing the window --------------------------------------------------------------------


def _start_gate(shell: MainWindow, *, background: bool = False) -> _Gate:
    gate = _Gate()
    worker = Worker(gate, QtProgressReporter(), background=background)
    worker.deliver_to(shell.window, lambda _r: None, lambda _m: None)
    worker.start()
    assert gate.entered.wait(5)
    return gate


def test_closing_mid_job_can_be_refused(qtbot, shell: MainWindow) -> None:
    shell.window.show()
    _start_gate(shell)
    shell.window.confirm_close = lambda: False
    assert not shell.window.close()
    assert shell.window.isVisible()
    assert len(running_workers()) == 1  # the job was left alone


def test_closing_mid_job_stops_the_job_first(qtbot, shell: MainWindow) -> None:
    shell.window.show()
    _start_gate(shell)
    shell.window.confirm_close = lambda: True
    shell.window.close()
    assert shell.window.isVisible()  # not before the thread has ended
    qtbot.waitUntil(lambda: not shell.window.isVisible(), timeout=5000)
    assert running_workers() == []


def test_closing_during_thumbnails_does_not_ask(qtbot, shell: MainWindow) -> None:
    shell.window.show()
    _start_gate(shell, background=True)
    shell.window.confirm_close = lambda: pytest.fail("asked about background work")
    shell.window.close()
    qtbot.waitUntil(lambda: not shell.window.isVisible(), timeout=5000)


# --- Clean ----------------------------------------------------------------------------------


def test_clean_deletes_only_the_files_it_listed(
    qtbot, shell: MainWindow, store: SettingsStore, tmp_path: Path
) -> None:
    photos, elsewhere = tmp_path / "photos", tmp_path / "elsewhere"
    tiny = _picture(photos / "tiny.jpg", (50, 50))
    medium = _picture(photos / "medium.jpg", (300, 300))
    other = _picture(elsewhere / "other.jpg", (50, 50))

    view = CleanView(shell, store)
    qtbot.addWidget(view.widget)
    section = view.small
    section.dir_edit.setText(str(photos))
    section.dimension_spin.setValue(100)
    _settle(qtbot, section.signals.scan_finished, section._on_scan)
    assert section.tiles.count() == 1
    section.keep_none_btn.click()

    # Changed after the scan, before pressing Delete: must not widen what gets deleted.
    section.dimension_spin.setValue(1000)
    section.dir_edit.setText(str(elsewhere))
    section.confirm_delete = lambda _files, _size: True
    _settle(qtbot, section.signals.delete_finished, section._on_delete)

    assert not tiny.exists()
    assert medium.exists()
    assert other.exists()
    assert len(trash.list_operations(photos)) == 1


def test_clean_scan_can_be_cancelled(
    qtbot,
    shell: MainWindow,
    store: SettingsStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from photorganizer.core import sharpness

    for i in range(100):
        _picture(tmp_path / "photos" / f"{i}.jpg")
    view = CleanView(shell, store)
    qtbot.addWidget(view.widget)
    section = view.blurry
    section.dir_edit.setText(str(tmp_path / "photos"))
    scored: list[bytes] = []

    def score(data: bytes) -> float:
        scored.append(data)
        assert section._worker is not None
        section._worker.cancel()
        return 0.0

    monkeypatch.setattr(sharpness, "measure", score)
    _settle(qtbot, section.signals.scan_finished, section._on_scan)
    assert 1 <= len(scored) < 50  # those that were read already are still measured
    assert "stopped" in section.summary_label.text()
    assert shell.status_label.text() == "Cancelled"
    assert not shell.progress.isVisibleTo(shell.window)


# --- Duplicates -----------------------------------------------------------------------------


def test_thumbnail_of_an_earlier_scan_is_not_shown_for_another_photo(
    qtbot,
    shell: MainWindow,
    store: SettingsStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for folder, color in (("first", 10), ("second", 200)):
        original = _picture(tmp_path / folder / "a.jpg", color=color)
        _write(tmp_path / folder / "b.jpg", original.read_bytes())
    shown = _picture(tmp_path / "thumb.jpg")
    asked: list[Path] = []
    release = threading.Event()

    def get_thumbnail(_root: Path, path: Path, **_kwargs: object) -> SimpleNamespace:
        asked.append(path)
        if path.parent.name == "first":
            assert release.wait(10)
            return SimpleNamespace(path=shown)
        return SimpleNamespace(path=tmp_path / "no-such-thumbnail.jpg")

    monkeypatch.setattr(thumbnails, "get_thumbnail", get_thumbnail)
    section = DuplicatesReviewSection(shell, store)
    qtbot.addWidget(section.widget)
    section.min_size_spin.setValue(0)
    section.dir_edit.setText(str(tmp_path / "first"))
    _settle(qtbot, section.signals.scan_finished, section._on_scan)
    qtbot.waitUntil(lambda: bool(asked), timeout=5000)

    section.dir_edit.setText(str(tmp_path / "second"))
    _settle(qtbot, section.signals.thumbnails_loaded, section._on_scan)
    release.set()
    qtbot.waitUntil(lambda: not running_workers() and not section._thumb_workers, timeout=5000)

    assert "second" in section.table.item(0, 3).text()
    assert section._thumbnail_paths.get(0) != shown
    assert section.table.item(0, _COL_THUMB).icon().pixmap(16, 16).isNull()


# --- Convert --------------------------------------------------------------------------------


@pytest.fixture
def fake_raw(monkeypatch: pytest.MonkeyPatch) -> None:
    def convert_one(_source: Path, dest: Path, _quality: int, replaced: trash.TrashSession) -> None:
        if dest.exists():
            replaced.send(dest)
        _write(dest, b"converted")

    monkeypatch.setattr(convert_core, "_convert_one", convert_one)


@pytest.mark.parametrize("overwrite", [False, True])
def test_convert_keeps_existing_jpgs_unless_asked(
    qtbot,
    shell: MainWindow,
    store: SettingsStore,
    tmp_path: Path,
    fake_raw: None,
    overwrite: bool,
) -> None:
    folder = tmp_path / "photos"
    _write(folder / "a.dng", b"raw")
    jpg = _write(folder / "a.jpg", b"the camera's own picture")
    view = ConvertView(shell, store)
    qtbot.addWidget(view.widget)
    view.source_edit.setText(str(folder))
    view.dest_edit.setText(str(folder))
    assert not view.overwrite_check.isChecked()
    view.overwrite_check.setChecked(overwrite)
    _settle(qtbot, view.signals.job_finished, view._on_convert)

    assert jpg.read_bytes() == (b"converted" if overwrite else b"the camera's own picture")
    assert len(trash.list_operations(folder)) == int(overwrite)


# --- Import ---------------------------------------------------------------------------------


def _import_view(
    qtbot, shell: MainWindow, store: SettingsStore, source: Path, library: Path
) -> ImportView:
    library.mkdir(exist_ok=True)
    view = ImportView(shell, store)
    qtbot.addWidget(view.widget)
    view.source_edit.setText(str(source))
    view.library_edit.setText(str(library))
    return view


def test_import_warns_against_formatting_when_files_are_left_behind(
    qtbot, shell: MainWindow, store: SettingsStore, tmp_path: Path
) -> None:
    source = tmp_path / "card"
    _write(source / "a.jpg", b"photo")
    _write(source / "voice.m4a", b"a voice note")
    view = _import_view(qtbot, shell, store, source, tmp_path / "lib")

    _settle(qtbot, view.signals.job_finished, view._on_scan)
    assert ".m4a" in view.summary_label.text()
    _settle(qtbot, view.signals.job_finished, view._on_import)

    assert "Do NOT format" in view.summary_label.text()
    assert not view.failed_list.isHidden()
    assert view.failed_list.item(0, 0).text() == str(source / "voice.m4a")


def test_import_confirms_when_everything_is_in_the_library(
    qtbot, shell: MainWindow, store: SettingsStore, tmp_path: Path
) -> None:
    source = tmp_path / "card"
    _write(source / "a.jpg", b"photo")
    view = _import_view(qtbot, shell, store, source, tmp_path / "lib")
    _settle(qtbot, view.signals.job_finished, view._on_scan)
    _settle(qtbot, view.signals.job_finished, view._on_import)
    assert "Everything on the source is in the library" in view.summary_label.text()
    assert "Do NOT" not in view.summary_label.text()
    assert not view.import_btn.isEnabled()  # that plan is used up

    # Coming back to the same card later: nothing to import, and it says why.
    _settle(qtbot, view.signals.job_finished, view._on_scan)
    assert "already in the library" in view.summary_label.text()


def test_import_uses_the_folder_template_from_settings(
    qtbot, shell: MainWindow, store: SettingsStore, tmp_path: Path
) -> None:
    store.set(SettingsKey.ORGANIZE_TEMPLATE, "{year}")
    source = tmp_path / "card"
    _write(source / "IMG_20210704_101112.jpg", b"photo")
    view = _import_view(qtbot, shell, store, source, tmp_path / "lib")
    _settle(qtbot, view.signals.job_finished, view._on_scan)
    assert view.table.item(0, 2).text() == "2021/IMG_20210704_101112.jpg"
    _settle(qtbot, view.signals.job_finished, view._on_import)
    assert (tmp_path / "lib" / "2021" / "IMG_20210704_101112.jpg").exists()


def test_import_plan_is_dropped_when_the_folders_change(
    qtbot, shell: MainWindow, store: SettingsStore, tmp_path: Path
) -> None:
    source = tmp_path / "card"
    _write(source / "a.jpg", b"photo")
    view = _import_view(qtbot, shell, store, source, tmp_path / "lib")
    _settle(qtbot, view.signals.job_finished, view._on_scan)
    assert view.import_btn.isEnabled()
    view.library_edit.setText(str(tmp_path / "other"))
    assert not view.import_btn.isEnabled()


# --- Sync -----------------------------------------------------------------------------------


@pytest.fixture
def drives(tmp_path: Path) -> tuple[Path, Path]:
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    return a, b


@pytest.fixture
def sync_view(
    qtbot, shell: MainWindow, store: SettingsStore, drives: tuple[Path, Path]
) -> SyncView:
    view = SyncView(shell, store)
    qtbot.addWidget(view.widget)
    view.a_edit.setText(str(drives[0]))
    view.b_edit.setText(str(drives[1]))
    view.confirm_mirror_delete = lambda _count: pytest.fail("unexpected removal question")
    view.confirm_risks = lambda risks: pytest.fail(f"unexpected risk question: {risks}")
    return view


def _choose(combo: Any, value: object) -> None:
    combo.setCurrentIndex(next(i for i in range(combo.count()) if combo.itemData(i) == value))


def test_a_sync_plan_runs_only_once(qtbot, sync_view: SyncView, drives) -> None:
    a, b = drives
    _write(a / "1.jpg", b"one")
    _settle(qtbot, sync_view.signals.job_finished, sync_view._on_compare)
    assert sync_view.tabs.tabText(1) == "Only on A (1)"
    assert sync_view.sync_btn.isEnabled()
    _settle(qtbot, sync_view.signals.job_finished, sync_view._on_sync)
    assert (b / "1.jpg").exists()
    assert "1 copied" in sync_view.summary_label.text()
    assert not sync_view.sync_btn.isEnabled()
    assert sync_view.tabs.tabText(1) == "Only on A"


def test_picking_another_drive_drops_the_plan(qtbot, sync_view: SyncView, drives, tmp_path) -> None:
    _write(drives[0] / "1.jpg", b"one")
    _settle(qtbot, sync_view.signals.job_finished, sync_view._on_compare)
    assert sync_view.sync_btn.isEnabled()
    sync_view.b_edit.setText(str(tmp_path / "usb-stick"))
    assert not sync_view.sync_btn.isEnabled()
    assert sync_view._plan_preview is None


def test_moved_files_are_shown_and_can_be_aligned(qtbot, sync_view: SyncView, drives) -> None:
    a, b = drives
    _write(a / "2024" / "1.jpg", b"one")
    _write(b / "unsorted" / "1.jpg", b"one")
    _settle(qtbot, sync_view.signals.job_finished, sync_view._on_compare)
    assert sync_view.moved_table.item(0, 0).text() == "2024/1.jpg"
    assert sync_view.moved_table.item(0, 1).text() == "unsorted/1.jpg"
    assert "left alone" in sync_view.summary_label.text()

    _choose(sync_view.layout_combo, "keep_a")
    _settle(qtbot, sync_view.signals.job_finished, sync_view._on_sync)
    assert (b / "2024" / "1.jpg").exists()
    assert not (b / "unsorted" / "1.jpg").exists()


def test_deleted_files_are_shown_and_need_a_choice(qtbot, sync_view: SyncView, drives) -> None:
    a, b = drives
    for root in drives:
        for i in range(3):
            _write(root / f"{i}.jpg", b"photo %d" % i)
        index.update(root)
    trash.trash(a, "clean-blur", [a / "1.jpg"], index_lookup=index.digest_lookup(a))

    _settle(qtbot, sync_view.signals.job_finished, sync_view._on_compare)
    row = [sync_view.deleted_table.item(0, col).text() for col in range(3)]
    assert row == ["1.jpg", "A", "B"]

    asked: list[int] = []
    _choose(sync_view.deletions_combo, "apply")
    sync_view.confirm_mirror_delete = lambda count: bool(asked.append(count)) or True
    _settle(qtbot, sync_view.signals.job_finished, sync_view._on_sync)
    assert asked == [1]
    assert not (b / "1.jpg").exists()
    assert "Settings → Trash" in sync_view.summary_label.text()


def test_unreadable_files_are_shown(
    qtbot, sync_view: SyncView, drives, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = sync.DiffEntry("2024/1.jpg", "unreadable", None, None, unreadable_on="AB")
    diff = sync.LibraryDiff(*drives, entries=[entry], unreadable_dirs_b=["2023"])
    monkeypatch.setattr(sync_view_module, "compare", lambda *_a, **_k: diff)
    _settle(qtbot, sync_view.signals.job_finished, sync_view._on_compare)
    cells = [
        tuple(sync_view.unreadable_table.item(row, col).text() for col in range(2))
        for row in range(2)
    ]
    assert cells == [("2023/ (whole folder)", "B"), ("2024/1.jpg", "A and B")]
    assert sync_view.identical_banner.isHidden()
    assert "2 can't be read" in sync_view.summary_label.text()


@pytest.mark.parametrize("accept", [False, True])
def test_risky_mirror_needs_a_second_yes(qtbot, sync_view: SyncView, drives, accept: bool) -> None:
    a, b = drives
    _write(a / "new.jpg", b"new")
    for i in range(3):
        _write(b / f"{i}.jpg", b"only copy %d" % i)
    _choose(sync_view.mode_combo, "mirror")
    sync_view.allow_delete_check.setChecked(True)
    _settle(qtbot, sync_view.signals.job_finished, sync_view._on_compare)

    seen: list[str] = []
    sync_view.confirm_mirror_delete = lambda _count: True
    sync_view.confirm_risks = lambda risks: bool(seen.extend(risks)) or accept
    if accept:
        _settle(qtbot, sync_view.signals.job_finished, sync_view._on_sync)
    else:
        sync_view._on_sync()
        assert running_workers() == []
    assert "3 of the 3 files" in seen[0]
    assert (b / "0.jpg").exists() is not accept


def test_deep_verify_choice_reaches_compare(
    qtbot, sync_view: SyncView, drives, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = drives[1]
    for root in drives:
        _write(root / "1.jpg", b"photo")
        index.update(root)
    stat = (b / "1.jpg").stat()
    (b / "1.jpg").write_bytes(b"phot0")  # silent damage: same size, same date
    os.utime(b / "1.jpg", ns=(stat.st_atime_ns, stat.st_mtime_ns))

    _settle(qtbot, sync_view.signals.job_finished, sync_view._on_compare)
    assert not sync_view.identical_banner.isHidden()
    sync_view.deep_verify_check.setChecked(True)
    _settle(qtbot, sync_view.signals.job_finished, sync_view._on_compare)
    assert sync_view.corruption_table.rowCount() == 1


def test_failed_compare_says_why(
    qtbot, sync_view: SyncView, drives, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise sync.SyncRootError("the drive is not mounted")

    monkeypatch.setattr(sync_view_module, "compare", fail)
    _settle(qtbot, sync_view.signals.job_finished, sync_view._on_compare)
    assert "the drive is not mounted" in sync_view.summary_label.text()
    assert not sync_view.sync_btn.isEnabled()


# --- Organize -------------------------------------------------------------------------------


def test_organize_plans_off_the_ui_thread(
    qtbot,
    shell: MainWindow,
    store: SettingsStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PySide6.QtWidgets import QTableWidgetItem

    from photorganizer.gui.views import organize as organize_view

    source = tmp_path / "src"
    failed = _write(source / "IMG_20210704_101112.jpg", b"one")
    _write(source / "IMG_20210705_101112.jpg", b"two")
    view = OrganizeView(shell, store)
    qtbot.addWidget(view.widget)
    view.source_edit.setText(str(source))
    view.dest_edit.setText(str(tmp_path / "dst"))
    view.dry_run_check.setChecked(False)
    view.failed_list.setRowCount(1)
    view.failed_list.setItem(0, 0, QTableWidgetItem(str(failed)))

    threads: list[bool] = []
    real_plan = organize_view.Organizer.plan

    def plan(self: Any, **kwargs: Any) -> Any:
        threads.append(threading.current_thread() is threading.main_thread())
        return real_plan(self, **kwargs)

    monkeypatch.setattr(organize_view.Organizer, "plan", plan)
    _settle(qtbot, view.signals.job_finished, view._on_retry)
    assert threads == [False]
    assert [p.name for p in (tmp_path / "dst").rglob("*.jpg")] == [failed.name]


# --- Dashboard ------------------------------------------------------------------------------


def test_verify_reports_what_it_found(
    qtbot, shell: MainWindow, store: SettingsStore, tmp_path: Path, caplog
) -> None:
    root = tmp_path / "lib"
    photo = _write(root / "1.jpg", b"photo")
    index.update(root)
    stat = photo.stat()
    photo.write_bytes(b"phot0")
    os.utime(photo, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    view = DashboardView(shell, store)
    qtbot.addWidget(view.widget)
    view.root_edit.setText(str(root))

    lines: list[str] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if getattr(record, "photorganizer_user", False):
                lines.append(record.getMessage())

    collect = _Collect()
    package_logger = logging.getLogger("photorganizer")
    old_level = package_logger.level
    package_logger.addHandler(collect)
    package_logger.setLevel(logging.INFO)
    try:
        _settle(qtbot, view.signals.job_finished, view._on_run_verify)
    finally:
        package_logger.removeHandler(collect)
        package_logger.setLevel(old_level)
    assert any("0 file(s) intact, 1 corrupted" in line for line in lines)


# --- Start-up -------------------------------------------------------------------------------


@pytest.fixture
def clean_logging() -> Any:
    from photorganizer import logging_setup

    logging_setup._reset_for_tests()
    yield logging_setup
    logging_setup._reset_for_tests()


def test_start_up_purge_shows_in_the_log_panel(
    qtbot, store: SettingsStore, tmp_path: Path, clean_logging: Any
) -> None:
    root = tmp_path / "lib"
    manifest = trash.trash(root, "clean-blur", [_write(root / "1.jpg", b"photo")])
    store.set(SettingsKey.LAST_TRASH_ROOT, str(root))
    store.set(SettingsKey.TRASH_RETENTION_DAYS, 0)

    handler = QtLogHandler()
    clean_logging.configure_logging(extra_handlers=[handler])
    window = MainWindow(handler)
    qtbot.addWidget(window.window)
    gui_app._purge_trash_on_start(store)
    QApplication.processEvents()
    assert not manifest.operation_dir.exists()
    assert "Emptied 1 trash operation(s)" in window.log_panel.text.toPlainText()


def test_start_up_purge_waits_for_the_next_start_if_a_job_runs(
    store: SettingsStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(busy, "_PATIENCE", 0.0)
    root = tmp_path / "lib"
    manifest = trash.trash(root, "clean-blur", [_write(root / "1.jpg", b"photo")])
    store.set(SettingsKey.LAST_TRASH_ROOT, str(root))
    store.set(SettingsKey.TRASH_RETENTION_DAYS, 0)
    with busy.working_on("a sync", root), ThreadPoolExecutor(1) as another:
        another.submit(gui_app._purge_trash_on_start, store).result()
    assert manifest.operation_dir.exists()
    gui_app._purge_trash_on_start(store)
    assert not manifest.operation_dir.exists()


def test_app_starts_writes_a_log_file_and_applies_the_saved_level(
    qtbot, tmp_path: Path, clean_logging: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs = tmp_path / "logs"
    monkeypatch.setenv("PHOTORGANIZER_LOG_DIR", str(logs))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(QApplication, "exec", lambda *_a: 0)
    monkeypatch.setattr(QMessageBox, "question", lambda *_a: pytest.fail("asked something"))
    assert gui_app.main() == 0
    for handler in logging.getLogger("photorganizer").handlers:
        handler.flush()
    assert "Photo Organizer started." in (logs / "photorganizer.log").read_text()


# --- Second review -------------------------------------------------------------------------


def test_progress_beyond_two_gigabytes(qtbot) -> None:
    seen: list[tuple[int, int]] = []
    reporter = QtProgressReporter()
    reporter.started.connect(lambda files, size: seen.append((files, size)))
    reporter.progress.connect(lambda files, size: seen.append((files, size)))
    reporter.on_start(1, 267_000_000_000)
    reporter.on_file(Path("x"), 5_000_000_000)
    assert seen == [(1, 267_000_000_000), (1, 5_000_000_000)]


def test_progress_from_both_drives_arrives_on_the_ui_thread(
    qtbot, sync_view: SyncView, drives, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sync.disks, "on_same_disk", lambda _a, _b: False)
    for root in drives:
        _write(root / "1.jpg", b"one")
    threads: set[int] = set()
    real = sync_view._on_progress

    def on_progress(files: int, size: int) -> None:
        threads.add(threading.get_ident())
        real(files, size)

    monkeypatch.setattr(sync_view, "_on_progress", on_progress)
    _settle(qtbot, sync_view.signals.job_finished, sync_view._on_compare)
    assert threads == {threading.get_ident()}


def _settings_view(qtbot, shell: MainWindow, store: SettingsStore) -> SettingsView:
    view = SettingsView(shell, store)
    qtbot.addWidget(view.widget)
    qtbot.waitUntil(lambda: not running_workers(), timeout=5000)
    QApplication.processEvents()
    return view


def test_settings_restores_from_the_trash_off_the_ui_thread(
    qtbot, shell: MainWindow, store: SettingsStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "lib"
    photo = _write(root / "x.jpg", b"x")
    operation = trash.trash(root, "clean-blur", [photo])
    store.set(SettingsKey.LAST_TRASH_ROOT, str(root))
    threads: list[int] = []
    for name in ("undo", "list_operations", "trash_size"):

        def spy(*args: Any, real: Any = getattr(trash, name), **kwargs: Any) -> Any:
            threads.append(threading.get_ident())
            return real(*args, **kwargs)

        monkeypatch.setattr(trash, name, spy)

    view = _settings_view(qtbot, shell, store)
    assert view.trash_table.rowCount() == 1
    view._on_restore(root, operation.operation_id)
    assert not view.trash_table.isEnabled()  # no second click while it runs
    qtbot.waitUntil(lambda: view.trash_table.isEnabled(), timeout=5000)

    assert photo.read_bytes() == b"x"
    assert "Restored 1 file(s)" in view.status_label.text()
    assert threads and threading.get_ident() not in threads


def test_settings_says_why_a_restore_failed(
    qtbot, shell: MainWindow, store: SettingsStore, tmp_path: Path
) -> None:
    view = _settings_view(qtbot, shell, store)
    view._on_restore(tmp_path, "gone")
    qtbot.waitUntil(lambda: "No trash operation" in view.status_label.text(), timeout=5000)
    assert view.trash_table.isEnabled()


def test_settings_ignores_the_answer_for_a_folder_no_longer_chosen(
    qtbot, shell: MainWindow, store: SettingsStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow, fast = tmp_path / "slow", tmp_path / "fast"
    for root in (slow, fast):
        trash.trash(root, "clean-blur", [_write(root / f"{root.name}.jpg", b"x")])
    view = _settings_view(qtbot, shell, store)
    release = threading.Event()
    real = trash.list_operations

    def list_operations(root: Path) -> list[Any]:
        if root == slow:
            release.wait(5)
        return real(root) if root == fast else []

    monkeypatch.setattr(trash, "list_operations", list_operations)
    view.trash_root_edit.setText(str(slow))
    view._refresh_trash()
    view.trash_root_edit.setText(str(fast))
    view._refresh_trash()
    qtbot.waitUntil(lambda: view.trash_table.rowCount() == 1, timeout=5000)
    release.set()
    qtbot.waitUntil(lambda: not running_workers(), timeout=5000)
    QApplication.processEvents()
    assert view.trash_table.rowCount() == 1


def test_start_up_housekeeping_does_not_hold_up_the_window(
    qtbot, shell: MainWindow, store: SettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads: list[int] = []
    monkeypatch.setattr(
        gui_app, "_purge_trash_on_start", lambda _s: threads.append(threading.get_ident())
    )
    done: list[bool] = []
    gui_app._start_housekeeping(shell, store, on_done=lambda: done.append(True))
    qtbot.waitUntil(lambda: bool(done), timeout=5000)
    assert threads and threads[0] != threading.get_ident()


def test_dashboard_judges_folders_by_the_template_in_settings(
    qtbot, shell: MainWindow, store: SettingsStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from photorganizer.gui.views import dashboard as dashboard_module

    used: list[str] = []
    real = dashboard_module.stats_core.generate_report

    def generate_report(root: Path, **kwargs: Any) -> Any:
        used.append(kwargs["template"])
        return real(root, **kwargs)

    monkeypatch.setattr(dashboard_module.stats_core, "generate_report", generate_report)
    (tmp_path / "lib").mkdir()
    store.set(SettingsKey.ORGANIZE_TEMPLATE, "{year}/{month_name}")
    store.set(SettingsKey.LAST_DASHBOARD_ROOT, str(tmp_path / "lib"))
    view = DashboardView(shell, store)
    qtbot.addWidget(view.widget)
    if not used:
        _settle(qtbot, view.signals.job_finished, view.refresh_btn.click)
    assert set(used) == {"{year}/{month_name}"}


def test_import_follows_the_pairing_setting(
    qtbot, shell: MainWindow, store: SettingsStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from photorganizer.gui.views import import_ as import_module

    used: list[bool] = []
    real = import_module.plan_import

    def plan_import(*args: Any, **kwargs: Any) -> Any:
        used.append(kwargs["pair_companions"])
        return real(*args, **kwargs)

    monkeypatch.setattr(import_module, "plan_import", plan_import)
    store.set(SettingsKey.PAIR_COMPANIONS, False)
    _write(tmp_path / "card/x.jpg", b"x")
    (tmp_path / "lib").mkdir()
    view = _import_view(qtbot, shell, store, tmp_path / "card", tmp_path / "lib")
    _settle(qtbot, view.signals.job_finished, view._on_scan)
    assert used == [False]
