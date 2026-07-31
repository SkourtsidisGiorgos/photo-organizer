"""Headless smoke tests for the Organize view (prompt 09).

Runs under ``QT_QPA_PLATFORM=offscreen`` via ``pytest-qt``. Proves the view wires the
core ``Organizer`` to widgets correctly: Preview fills the table with YEAR/MM destinations
without writing, and a dry-run Organize completes without touching disk. Date resolution is
pinned to EXIF/filesystem only (no exiftool) for determinism, mirroring ``test_organizer``.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import piexif
import pytest
from PIL import Image
from PySide6.QtWidgets import QApplication

from photorganizer.core import dates
from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views.organize import OrganizeView
from photorganizer.gui.views.settings import SettingsStore


@pytest.fixture(autouse=True)
def _no_exiftool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)


def _jpeg(path: Path, *, dt: datetime) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (16, 16), color=(10, 20, 30))
    stamp = dt.strftime("%Y:%m:%d %H:%M:%S").encode()
    exif = {
        "0th": {},
        "Exif": {piexif.ExifIFD.DateTimeOriginal: stamp},
        "GPS": {},
        "1st": {},
        "thumbnail": None,
    }
    img.save(path, "JPEG", exif=piexif.dump(exif))
    return path


def _make_view(qtbot, tmp_path: Path) -> OrganizeView:
    handler = QtLogHandler()
    window = MainWindow(handler)
    qtbot.addWidget(window.window)
    store = SettingsStore(tmp_path / "settings.json")
    view = OrganizeView(window, store)
    qtbot.addWidget(view.widget)
    return view


def test_preview_populates_table(qtbot, tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _jpeg(src / "a.jpg", dt=datetime(2021, 7, 9, 10, 0, 0))
    _jpeg(src / "b.jpg", dt=datetime(2023, 12, 1, 8, 0, 0))

    view = _make_view(qtbot, tmp_path)
    view.source_edit.setText(str(src))
    view.dest_edit.setText(str(dst))

    with qtbot.waitSignal(view.signals.job_finished, timeout=4000):
        view._on_preview()

    QApplication.processEvents()

    assert view.table.rowCount() == 2
    destinations = {view.table.item(r, 1).text() for r in range(view.table.rowCount())}
    assert "2021/07/a.jpg" in destinations
    assert "2023/12/b.jpg" in destinations
    # Preview must not write anything.
    assert not dst.exists() or not any(dst.rglob("*.jpg"))


def test_dry_run_organize_writes_nothing(qtbot, tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _jpeg(src / "a.jpg", dt=datetime(2021, 7, 9, 10, 0, 0))

    view = _make_view(qtbot, tmp_path)
    view.source_edit.setText(str(src))
    view.dest_edit.setText(str(dst))
    view.dry_run_check.setChecked(True)

    with qtbot.waitSignal(view.signals.job_finished, timeout=4000):
        view._on_organize()

    QApplication.processEvents()

    assert "Processed 1" in view.summary_label.text()
    assert (src / "a.jpg").exists()
    assert not dst.exists() or not any(dst.rglob("*.jpg"))


def test_real_organize_fires_completion_exactly_once(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test: a real (non-dry-run) execute must complete exactly once.

    ``Organizer.execute`` calls ``reporter.on_done(result)`` itself as part of the shared
    events contract. Before the fix, ``Worker.run`` *also* called
    ``self._reporter.on_done(result)`` on success, so ``QtProgressReporter.finished`` fired
    twice for every real execute/convert/delete job (preview/scan jobs, which don't call
    on_done themselves, fired only once) — a doubled completion handler in the view. The fix
    moves terminal completion onto ``Worker.finished``/``Worker.failed``, which ``Worker.run``
    emits exactly once regardless of whether the job also called ``on_done``.

    We keep every constructed ``Worker`` alive for the duration of the test (via a patched
    ``__init__`` that stashes ``self`` in a list). Without this, ``_finish_worker`` sets
    ``view._worker = None`` as soon as the *first* completion signal is handled; since that is
    the only strong Python reference to the worker (and transitively its reporter), CPython's
    refcounting GC can collect them immediately afterwards, which drops the *second*,
    already-queued cross-thread signal before it is ever delivered — silently masking the bug
    in a short-lived script. A real long-running GUI process doesn't reliably hit that window,
    so we make the timing deterministic here instead of depending on it.
    """
    from photorganizer.gui import workers as workers_module

    kept_alive: list[object] = []
    original_init = workers_module.Worker.__init__

    def _capturing_init(self: object, *args: object, **kwargs: object) -> None:
        original_init(self, *args, **kwargs)
        kept_alive.append(self)

    monkeypatch.setattr(workers_module.Worker, "__init__", _capturing_init)

    src, dst = tmp_path / "src", tmp_path / "dst"
    _jpeg(src / "a.jpg", dt=datetime(2021, 7, 9, 10, 0, 0))

    view = _make_view(qtbot, tmp_path)
    view.source_edit.setText(str(src))
    view.dest_edit.setText(str(dst))
    view.dry_run_check.setChecked(False)  # real execute, not preview/dry-run

    finished_count = 0

    def _on_job_finished() -> None:
        nonlocal finished_count
        finished_count += 1

    view.signals.job_finished.connect(_on_job_finished)

    with qtbot.waitSignal(view.signals.job_finished, timeout=4000):
        view._on_organize()

    QApplication.processEvents()

    assert finished_count == 1
    assert (dst / "2021" / "07" / "a.jpg").exists()
    assert kept_alive  # sanity: the patch actually captured the worker(s)
