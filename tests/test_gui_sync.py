"""Headless smoke tests for the Sync view (prompt 03).

Run under ``QT_QPA_PLATFORM=offscreen`` via ``pytest-qt``. Prove the view wires the sync
engine (compare/plan/execute) to widgets correctly: Compare fills the diff tables and the
green "identical" banner without writing, resolving a mismatch unlocks Sync, a mirror
deletion requires confirmation, and Verify identical re-compares in place.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QApplication

from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views.settings import SettingsStore
from photorganizer.gui.views.sync import SyncView


def _make_view(qtbot, tmp_path: Path) -> SyncView:
    handler = QtLogHandler()
    window = MainWindow(handler)
    qtbot.addWidget(window.window)
    store = SettingsStore(tmp_path / "settings.json")
    view = SyncView(window, store)
    qtbot.addWidget(view.widget)
    return view


def _run_compare(qtbot, view: SyncView) -> None:
    with qtbot.waitSignal(view.signals.job_finished, timeout=5000):
        view._on_compare()
    QApplication.processEvents()


def _two_libs(tmp_path: Path) -> tuple[Path, Path]:
    a = tmp_path / "a"
    b = tmp_path / "b"
    (a / "sub").mkdir(parents=True)
    (b / "sub").mkdir(parents=True)
    (a / "common.jpg").write_bytes(b"same-bytes-everywhere")
    (b / "common.jpg").write_bytes(b"same-bytes-everywhere")
    (a / "only_a.jpg").write_bytes(b"a-exclusive-content")
    (b / "sub" / "only_b.jpg").write_bytes(b"b-exclusive-content")
    (a / "diverged.jpg").write_bytes(b"version-from-drive-A")
    (b / "diverged.jpg").write_bytes(b"version-from-drive-B!")
    return a, b


def test_compare_populates_tables(qtbot, tmp_path: Path) -> None:
    a, b = _two_libs(tmp_path)
    view = _make_view(qtbot, tmp_path)
    view.a_edit.setText(str(a))
    view.b_edit.setText(str(b))

    _run_compare(qtbot, view)

    assert view.missing_a_table.rowCount() == 1
    assert view.missing_a_table.item(0, 0).text() == "sub/only_b.jpg"
    assert view.missing_b_table.rowCount() == 1
    assert view.missing_b_table.item(0, 0).text() == "only_a.jpg"
    assert view.mismatch_table.rowCount() == 1
    assert view.mismatch_table.item(0, 0).text() == "diverged.jpg"
    assert view.corruption_table.rowCount() == 0
    assert view.identical_banner.isHidden()
    # Nothing written by compare.
    assert not (a / "sub").exists() or not any((a / "sub").iterdir())
    assert not (b / "only_a.jpg").exists()


def test_sync_disabled_until_mismatch_resolved(qtbot, tmp_path: Path) -> None:
    a, b = _two_libs(tmp_path)
    view = _make_view(qtbot, tmp_path)
    view.a_edit.setText(str(a))
    view.b_edit.setText(str(b))

    _run_compare(qtbot, view)

    assert not view.sync_btn.isEnabled()
    assert view._plan_preview is not None
    assert len(view._plan_preview.needs_decision) == 1

    combo = view._resolution_combos["diverged.jpg"]
    keep_a_index = combo.findData("keep_a")
    combo.setCurrentIndex(keep_a_index)
    QApplication.processEvents()

    assert view.sync_btn.isEnabled()
    assert view._plan_preview is not None
    assert view._plan_preview.needs_decision == []


def test_additive_sync_reconciles_and_verify_shows_identical(qtbot, tmp_path: Path) -> None:
    a, b = _two_libs(tmp_path)
    view = _make_view(qtbot, tmp_path)
    view.a_edit.setText(str(a))
    view.b_edit.setText(str(b))

    _run_compare(qtbot, view)
    combo = view._resolution_combos["diverged.jpg"]
    combo.setCurrentIndex(combo.findData("keep_a"))
    QApplication.processEvents()

    assert view.sync_btn.isEnabled()
    with qtbot.waitSignal(view.signals.job_finished, timeout=5000):
        view._on_sync()
    QApplication.processEvents()

    assert (b / "only_a.jpg").read_bytes() == b"a-exclusive-content"
    assert (a / "sub" / "only_b.jpg").read_bytes() == b"b-exclusive-content"
    assert (b / "diverged.jpg").read_bytes() == b"version-from-drive-A"
    assert "Synced" in view.summary_label.text()

    # Verify identical re-runs compare and lands on the green state.
    _run_compare(qtbot, view)
    assert not view.identical_banner.isHidden()
    assert "identical" in view.identical_banner.text().lower()


def test_empty_diff_goes_straight_to_identical(qtbot, tmp_path: Path) -> None:
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "same.jpg").write_bytes(b"identical-bytes")
    (b / "same.jpg").write_bytes(b"identical-bytes")

    view = _make_view(qtbot, tmp_path)
    view.a_edit.setText(str(a))
    view.b_edit.setText(str(b))

    _run_compare(qtbot, view)

    assert not view.identical_banner.isHidden()
    assert view.missing_a_table.rowCount() == 0
    assert not view.sync_btn.isEnabled()


def test_mirror_delete_requires_confirmation(qtbot, tmp_path: Path) -> None:
    a, b = _two_libs(tmp_path)
    view = _make_view(qtbot, tmp_path)
    view.a_edit.setText(str(a))
    view.b_edit.setText(str(b))

    index = view.mode_combo.findData("mirror")
    view.mode_combo.setCurrentIndex(index)
    view.allow_delete_check.setChecked(True)

    _run_compare(qtbot, view)
    # Mirror auto-resolves the mismatch (A wins); only the case-free mismatch/corrupt_a
    # would still block. Here nothing needs a decision, so Sync should be enabled.
    assert view.sync_btn.isEnabled()
    assert view._plan_preview is not None
    quarantine_count = sum(1 for i in view._plan_preview.items if i.action == "quarantine")
    assert quarantine_count == 1

    # Decline: nothing quarantined, B-only file survives.
    view.confirm_mirror_delete = lambda _count: False
    view._on_sync()
    QApplication.processEvents()
    assert (b / "sub" / "only_b.jpg").exists()

    # Confirm: quarantined and B becomes an exact mirror of A.
    view.confirm_mirror_delete = lambda _count: True
    with qtbot.waitSignal(view.signals.job_finished, timeout=5000):
        view._on_sync()
    QApplication.processEvents()
    assert not (b / "sub" / "only_b.jpg").exists()
    assert (b / "only_a.jpg").read_bytes() == b"a-exclusive-content"
    assert (b / "diverged.jpg").read_bytes() == b"version-from-drive-A"


def test_corruption_row_preselects_healthy_side(qtbot, tmp_path: Path) -> None:
    from photorganizer.core import index as index_mod

    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "photo.jpg").write_bytes(b"the-good-bytes")
    (b / "photo.jpg").write_bytes(b"the-good-bytes")
    index_mod.update(a)
    index_mod.update(b)

    # Flip bytes on B while preserving size/mtime (simulated bitrot).
    stat = (b / "photo.jpg").stat()
    original = (b / "photo.jpg").read_bytes()
    (b / "photo.jpg").write_bytes(bytes(byte ^ 0xFF for byte in original))
    import os

    os.utime(b / "photo.jpg", ns=(stat.st_atime_ns, stat.st_mtime_ns))

    view = _make_view(qtbot, tmp_path)
    view.a_edit.setText(str(a))
    view.b_edit.setText(str(b))

    # Deep verify isn't exposed as a checkbox in this scope; drive compare directly to
    # produce a corrupt_b entry and confirm the resolution combo pre-selects "Keep A".
    from photorganizer.core.sync import compare

    diff = compare(a, b, deep_verify=True)
    view._set_diff(diff)
    QApplication.processEvents()

    assert view.corruption_table.rowCount() == 1
    combo = view._resolution_combos["photo.jpg"]
    assert combo.currentData() == "keep_a"
    assert view.sync_btn.isEnabled()  # pre-selected, no decision pending
