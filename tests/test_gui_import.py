"""Headless smoke tests for the Import view (prompt 04).

Run under ``QT_QPA_PLATFORM=offscreen`` via ``pytest-qt``. Proves the view wires
plan_import/execute_import to widgets correctly: Scan fills the preview table and
summary without writing, Import copies only the new rows and reports the "source
not modified" note, and an empty source shows the friendly empty state.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QApplication

from photorganizer.core import index
from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views.import_ import ImportView
from photorganizer.gui.views.settings import SettingsStore


def _make_view(qtbot, tmp_path: Path) -> ImportView:
    handler = QtLogHandler()
    window = MainWindow(handler)
    qtbot.addWidget(window.window)
    store = SettingsStore(tmp_path / "settings.json")
    view = ImportView(window, store)
    qtbot.addWidget(view.widget)
    return view


def _run_scan(qtbot, view: ImportView) -> None:
    with qtbot.waitSignal(view.signals.job_finished, timeout=5000):
        view._on_scan()
    QApplication.processEvents()


def _run_import(qtbot, view: ImportView) -> None:
    with qtbot.waitSignal(view.signals.job_finished, timeout=5000):
        view._on_import()
    QApplication.processEvents()


def _seeded_library(tmp_path: Path) -> Path:
    lib = tmp_path / "library"
    (lib / "2021" / "07").mkdir(parents=True)
    (lib / "2021" / "07" / "vacation.jpg").write_bytes(b"already-here-bytes")
    index.update(lib)
    return lib


def test_scan_populates_preview_table(qtbot, tmp_path: Path) -> None:
    lib = _seeded_library(tmp_path)
    source = tmp_path / "card"
    source.mkdir()
    (source / "new_photo.jpg").write_bytes(b"brand-new-content")
    (source / "renamed_dup.jpg").write_bytes(b"already-here-bytes")

    view = _make_view(qtbot, tmp_path)
    view.source_edit.setText(str(source))
    view.library_edit.setText(str(lib))

    _run_scan(qtbot, view)

    assert view.table.rowCount() == 2
    statuses = {view.table.item(r, 3).text() for r in range(view.table.rowCount())}
    assert statuses == {"New", "Already in library"}
    assert "1 new" in view.summary_label.text()
    assert "1 already in library" in view.summary_label.text()
    # Scan never writes.
    assert not any(lib.rglob("new_photo.jpg"))
    assert view.import_btn.isEnabled()


def test_import_copies_new_only_and_reports_source_untouched(qtbot, tmp_path: Path) -> None:
    lib = _seeded_library(tmp_path)
    source = tmp_path / "card"
    source.mkdir()
    (source / "new_photo.jpg").write_bytes(b"brand-new-content")
    (source / "renamed_dup.jpg").write_bytes(b"already-here-bytes")

    view = _make_view(qtbot, tmp_path)
    view.source_edit.setText(str(source))
    view.library_edit.setText(str(lib))

    _run_scan(qtbot, view)
    _run_import(qtbot, view)

    landed = list(lib.rglob("new_photo.jpg"))
    assert len(landed) == 1
    assert landed[0].read_bytes() == b"brand-new-content"
    assert not any(lib.rglob("renamed_dup.jpg"))
    assert "Source not modified" in view.summary_label.text()
    assert (source / "new_photo.jpg").read_bytes() == b"brand-new-content"
    assert (source / "renamed_dup.jpg").read_bytes() == b"already-here-bytes"


def test_import_disabled_when_nothing_new(qtbot, tmp_path: Path) -> None:
    lib = _seeded_library(tmp_path)
    source = tmp_path / "card"
    source.mkdir()
    (source / "renamed_dup.jpg").write_bytes(b"already-here-bytes")

    view = _make_view(qtbot, tmp_path)
    view.source_edit.setText(str(source))
    view.library_edit.setText(str(lib))

    _run_scan(qtbot, view)

    assert not view.import_btn.isEnabled()


def test_empty_source_shows_friendly_state(qtbot, tmp_path: Path) -> None:
    lib = _seeded_library(tmp_path)
    source = tmp_path / "card"
    source.mkdir()
    (source / "notes.txt").write_text("not a photo")

    view = _make_view(qtbot, tmp_path)
    view.source_edit.setText(str(source))
    view.library_edit.setText(str(lib))

    _run_scan(qtbot, view)

    assert view.table.rowCount() == 0
    assert "No supported" in view.summary_label.text()
    assert not view.import_btn.isEnabled()


def test_recent_sources_remembered(qtbot, tmp_path: Path) -> None:
    lib = _seeded_library(tmp_path)
    source = tmp_path / "card"
    source.mkdir()
    (source / "photo.jpg").write_bytes(b"some-bytes")

    view = _make_view(qtbot, tmp_path)
    view.source_edit.setText(str(source))
    view.library_edit.setText(str(lib))
    _run_scan(qtbot, view)

    store2 = SettingsStore(tmp_path / "settings.json")
    from photorganizer.gui.views.settings import SettingsKey

    assert str(source) in store2.get_list(SettingsKey.RECENT_IMPORT_SOURCES)
