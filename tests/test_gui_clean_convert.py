"""Headless smoke tests for the Clean, Convert, and Settings views (prompt 10).

Run under ``QT_QPA_PLATFORM=offscreen`` via ``pytest-qt``. They prove the views wire core
to widgets without running core on the UI thread and without triggering real deletions:

* each of the three views builds and mounts in the shell,
* a Clean sub-section Scan populates its table over a tmp fixture tree (no deletion),
* a Convert run over mocked rawpy/imageio completes and shows a summary,
* the Settings store round-trips a value through its persistence API.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from PIL import Image
from PySide6.QtWidgets import QApplication

from photorganizer.core import convert
from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views.clean import CleanView
from photorganizer.gui.views.convert import ConvertView
from photorganizer.gui.views.settings import SettingsKey, SettingsStore, SettingsView


def _flat_jpeg(path: Path, size: tuple[int, int] = (256, 256)) -> Path:
    """A solid-color image -> Laplacian variance ~0 (blurry) and small if size is small."""
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color=(128, 128, 128)).save(path, "JPEG", quality=95)
    return path


def _noise_jpeg(path: Path, size: tuple[int, int] = (256, 256)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    arr = np.random.randint(0, 256, (size[1], size[0], 3), dtype=np.uint8)
    Image.fromarray(arr, "RGB").save(path, "JPEG", quality=95)
    return path


@pytest.fixture
def _store(tmp_path: Path) -> SettingsStore:
    return SettingsStore(tmp_path / "settings.json")


def _shell(qtbot) -> MainWindow:
    handler = QtLogHandler()
    window = MainWindow(handler)
    qtbot.addWidget(window.window)
    return window


# --- Settings -------------------------------------------------------------------------


def test_settings_store_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    store = SettingsStore(path)
    store.set(SettingsKey.QUALITY, 71)
    store.set(SettingsKey.LAST_CLEAN_DIR, "/some/dir")

    # A fresh store reading the same file sees the persisted values.
    reloaded = SettingsStore(path)
    assert reloaded.get_int(SettingsKey.QUALITY) == 71
    assert reloaded.get_str(SettingsKey.LAST_CLEAN_DIR) == "/some/dir"


def test_settings_view_saves_defaults(qtbot, _store: SettingsStore) -> None:
    window = _shell(qtbot)
    view = SettingsView(window, _store)
    qtbot.addWidget(view.widget)

    view.quality_spin.setValue(88)
    view._on_save()

    reloaded = SettingsStore(_store.path)
    assert reloaded.get_int(SettingsKey.QUALITY) == 88


# --- Clean ----------------------------------------------------------------------------


def test_clean_view_mounts(qtbot, _store: SettingsStore) -> None:
    window = _shell(qtbot)
    view = CleanView(window, _store)
    qtbot.addWidget(view.widget)
    assert view.tabs.count() == 5


def test_clean_blurry_scan_shows_what_it_found(
    qtbot, _store: SettingsStore, tmp_path: Path
) -> None:
    src = tmp_path / "photos"
    _flat_jpeg(src / "flat.jpg")
    _noise_jpeg(src / "sharp.jpg")

    window = _shell(qtbot)
    view = CleanView(window, _store)
    qtbot.addWidget(view.widget)

    section = view.blurry
    section.dir_edit.setText(str(src))

    with qtbot.waitSignal(section.signals.scan_finished, timeout=5000):
        section._on_scan()
    QApplication.processEvents()

    # The flat image is flagged blurry; the sharp one is not.
    assert section.tiles.count() == 1
    assert "flat.jpg" in section.tiles.item(0).text()
    # Scan must not delete anything.
    assert (src / "flat.jpg").exists()


def test_clean_pairs_scan_then_guarded_delete(qtbot, _store: SettingsStore, tmp_path: Path) -> None:
    src = tmp_path / "photos"
    jpg = _flat_jpeg(src / "foo.jpg")
    raw = src / "foo.dng"
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.write_bytes(b"raw-bytes")

    window = _shell(qtbot)
    view = CleanView(window, _store)
    qtbot.addWidget(view.widget)
    section = view.pairs
    section.dir_edit.setText(str(src))

    with qtbot.waitSignal(section.signals.scan_finished, timeout=5000):
        section._on_scan()
    QApplication.processEvents()
    assert section.tiles.count() == 1

    # Replace the confirm dialog so no modal blocks; confirm the delete proceeds.
    section.keep_none_btn.click()
    section.confirm_delete = lambda _files, _size: True
    with qtbot.waitSignal(section.signals.delete_finished, timeout=5000):
        section._on_delete()
    QApplication.processEvents()

    assert not jpg.exists()  # redundant JPG removed
    assert raw.exists()  # RAW kept


def test_clean_delete_aborts_when_not_confirmed(
    qtbot, _store: SettingsStore, tmp_path: Path
) -> None:
    src = tmp_path / "photos"
    jpg = _flat_jpeg(src / "foo.jpg")
    raw = src / "foo.dng"
    raw.write_bytes(b"raw-bytes")

    window = _shell(qtbot)
    view = CleanView(window, _store)
    qtbot.addWidget(view.widget)
    section = view.pairs
    section.dir_edit.setText(str(src))

    with qtbot.waitSignal(section.signals.scan_finished, timeout=5000):
        section._on_scan()
    QApplication.processEvents()

    # Decline the confirm: nothing is deleted.
    section.keep_none_btn.click()
    section.confirm_delete = lambda _files, _size: False
    section._on_delete()
    QApplication.processEvents()
    assert jpg.exists()


# --- Convert --------------------------------------------------------------------------


class _FakeRaw:
    def __enter__(self) -> _FakeRaw:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def postprocess(self, **_kwargs: Any) -> np.ndarray:
        return np.full((4, 4, 3), 30000, dtype=np.uint16)


def test_convert_view_runs(qtbot, _store: SettingsStore, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(convert.rawpy, "imread", lambda _p: _FakeRaw())
    monkeypatch.setattr(
        convert.imageio, "imsave", lambda path, *_a, **_k: Path(path).write_bytes(b"jpeg")
    )
    monkeypatch.setattr(
        convert,
        "resolve_taken_date",
        lambda _p: SimpleNamespace(taken=datetime(2022, 5, 1), source="exif"),
    )

    src, dst = tmp_path / "raw", tmp_path / "jpg"
    src.mkdir()
    (src / "a.cr2").write_bytes(b"raw")
    (src / "b.nef").write_bytes(b"raw")

    window = _shell(qtbot)
    view = ConvertView(window, _store)
    qtbot.addWidget(view.widget)
    view.source_edit.setText(str(src))
    view.dest_edit.setText(str(dst))
    view.quality_slider.setValue(90)

    with qtbot.waitSignal(view.signals.job_finished, timeout=5000):
        view._on_convert()
    QApplication.processEvents()

    assert "Converted 2" in view.summary_label.text()
    assert (dst / "a.jpg").exists()
    assert (dst / "b.jpg").exists()
