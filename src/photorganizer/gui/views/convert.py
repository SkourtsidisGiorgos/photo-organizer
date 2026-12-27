"""Convert view — batch RAW -> JPG with a quality slider (prompt 10).

Pure wiring, mirroring the Organize view: :func:`convert_raw_to_jpg` runs on a
:class:`Worker`, its :class:`QtProgressReporter` drives the shell progress bar/status, and a
summary shows the resulting :class:`~photorganizer.models.OperationResult`. Buttons are
disabled while a job is in flight and Cancel is available (the convert loop is long).

The conversion core does not poll a cancel token, so Cancel here requests a *cooperative*
stop the same way as elsewhere: the token is flipped and the next batch start observes it.
Because ``convert_raw_to_jpg`` runs straight through, Cancel mainly serves to abandon the
UI wait; the worker still finishes its current file. All output goes through ``logging``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import humanize
from PySide6.QtCore import QObject, Signal

from photorganizer.core.convert import convert_raw_to_jpg
from photorganizer.gui.views.settings import SettingsKey, SettingsStore
from photorganizer.gui.workers import CancelToken, QtProgressReporter, Worker
from photorganizer.models import OperationResult

if TYPE_CHECKING:
    from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QWidget

    from photorganizer.gui.app import MainWindow

logger = logging.getLogger(__name__)


class _ViewSignals(QObject):
    """Internal signals for the Convert view (also a clean hook for tests)."""

    #: Emitted on the UI thread whenever a convert job has fully settled.
    job_finished = Signal()


class ConvertView:
    """The Convert screen. Build it, then read :attr:`widget` to mount it in the shell."""

    def __init__(self, shell: MainWindow, store: SettingsStore) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import (
            QCheckBox,
            QGroupBox,
            QHBoxLayout,
            QLabel,
            QLineEdit,
            QPushButton,
            QSlider,
            QVBoxLayout,
            QWidget,
        )

        self._shell = shell
        self._store = store
        self._worker: Worker | None = None
        self._total_files = 0
        self.signals = _ViewSignals()

        from photorganizer.gui.widgets import make_header, mark_variant

        self.widget = QWidget()
        root = QVBoxLayout(self.widget)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)

        root.addWidget(
            make_header(
                "Convert",
                "Batch-convert RAW files to JPG. Higher quality means larger files; "
                "95 is a good default.",
            )
        )

        # --- Source / destination pickers ------------------------------------------------
        paths_box = QGroupBox("Folders")
        paths_layout = QVBoxLayout(paths_box)

        self.source_edit = QLineEdit(store.get_str(SettingsKey.LAST_CONVERT_SOURCE))
        self.source_edit.setPlaceholderText("Source folder containing RAW files")
        source_browse = QPushButton("Browse…")
        source_browse.clicked.connect(lambda: self._browse(self.source_edit))
        paths_layout.addLayout(self._labeled_row("Source (RAW):", self.source_edit, source_browse))

        self.dest_edit = QLineEdit(store.get_str(SettingsKey.LAST_CONVERT_DEST))
        self.dest_edit.setPlaceholderText("Destination folder for JPGs")
        dest_browse = QPushButton("Browse…")
        dest_browse.clicked.connect(lambda: self._browse(self.dest_edit))
        paths_layout.addLayout(self._labeled_row("Destination:", self.dest_edit, dest_browse))

        root.addWidget(paths_box)

        # --- Options ---------------------------------------------------------------------
        options_box = QGroupBox("Options")
        options_layout = QVBoxLayout(options_box)

        quality_row = QHBoxLayout()
        quality_row.addWidget(QLabel("Quality:"))
        self.quality_slider = QSlider(Qt.Orientation.Horizontal)
        self.quality_slider.setRange(1, 100)
        self.quality_slider.setValue(store.get_int(SettingsKey.QUALITY))
        self.quality_value = QLabel(str(self.quality_slider.value()))
        self.quality_value.setMinimumWidth(30)
        self.quality_slider.valueChanged.connect(lambda v: self.quality_value.setText(str(v)))
        quality_row.addWidget(self.quality_slider, 1)
        quality_row.addWidget(self.quality_value)
        options_layout.addLayout(quality_row)

        self.overwrite_check = QCheckBox("Replace JPGs that already exist")
        self.overwrite_check.setToolTip(
            "Off: a RAW that already has a JPG is skipped. On: the old JPG goes to the trash of "
            "the destination folder."
        )
        options_layout.addWidget(self.overwrite_check)
        root.addWidget(options_box)

        # --- Action buttons --------------------------------------------------------------
        actions = QHBoxLayout()
        self.convert_btn = QPushButton("Convert")
        mark_variant(self.convert_btn, "primary")
        self.convert_btn.clicked.connect(self._on_convert)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._on_cancel)
        actions.addWidget(self.convert_btn)
        actions.addWidget(self.cancel_btn)
        actions.addStretch(1)
        root.addLayout(actions)

        # --- Summary ---------------------------------------------------------------------
        summary_box = QGroupBox("Result")
        summary_layout = QVBoxLayout(summary_box)
        self.summary_label = QLabel("No run yet.")
        self.summary_label.setWordWrap(True)
        summary_layout.addWidget(self.summary_label)
        root.addWidget(summary_box)
        root.addStretch(1)

    # --- UI helpers -----------------------------------------------------------------------

    def _labeled_row(self, label: str, edit: QWidget, button: QWidget) -> QHBoxLayout:
        from PySide6.QtWidgets import QHBoxLayout, QLabel

        row = QHBoxLayout()
        tag = QLabel(label)
        tag.setMinimumWidth(110)
        row.addWidget(tag)
        row.addWidget(edit, 1)
        row.addWidget(button)
        return row

    def _browse(self, edit: QLineEdit) -> None:
        from PySide6.QtWidgets import QFileDialog

        chosen = QFileDialog.getExistingDirectory(self.widget, "Select folder", edit.text())
        if chosen:
            edit.setText(chosen)

    def _set_running(self, running: bool) -> None:
        self.convert_btn.setEnabled(not running)
        self.cancel_btn.setEnabled(running)

    # --- Convert --------------------------------------------------------------------------

    def _on_convert(self) -> None:
        source = self.source_edit.text().strip()
        dest = self.dest_edit.text().strip()
        if not source or not dest:
            logger.warning("Select both a source and a destination folder first.")
            return
        source_path = Path(source)
        if not source_path.is_dir():
            logger.warning("Source folder does not exist: %s", source)
            return

        dest_path = Path(dest)
        quality = self.quality_slider.value()
        overwrite = self.overwrite_check.isChecked()

        # Remember the chosen paths and quality for next time.
        self._store.update(
            {
                SettingsKey.LAST_CONVERT_SOURCE: source,
                SettingsKey.LAST_CONVERT_DEST: dest,
                SettingsKey.QUALITY: quality,
            }
        )

        logger.info("Starting RAW -> JPG conversion at quality %d…", quality)
        self._shell.set_status("Converting…")

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            return convert_raw_to_jpg(
                source_path,
                dest_path,
                quality=quality,
                overwrite=overwrite,
                reporter=rep,
                is_cancelled=cancel,
            )

        self._start_worker(job, self._on_convert_done)

    def _on_convert_done(self, result: object) -> None:
        assert isinstance(result, OperationResult)
        self._show_summary(result)
        self._shell.set_status("Done")
        self._finish_worker()

    def _show_summary(self, result: OperationResult) -> None:
        speed = humanize.naturalsize(result.average_speed_bps) + "/s"
        self.summary_label.setText(
            f"Converted {result.processed}, skipped {result.skipped}, "
            f"failed {result.failed} — {humanize.naturalsize(result.total_bytes)} in "
            f"{humanize.naturaldelta(result.duration_seconds)} ({speed})."
        )

    # --- Worker lifecycle -----------------------------------------------------------------

    def _start_worker(
        self,
        job: Callable[[QtProgressReporter, CancelToken], OperationResult],
        on_done: Callable[[object], None],
    ) -> None:
        reporter = QtProgressReporter()
        worker = Worker(job, reporter)
        self._worker = worker

        worker.deliver_to(
            self.widget,
            on_done,
            self._on_failed,
            on_started=self._on_started,
            on_progress=self._on_progress,
        )

        self._set_running(True)
        worker.start()

    def _on_started(self, total_files: int, total_bytes: int) -> None:
        self._total_files = total_files
        self._shell.set_progress(0, max(total_files, 1))

    def _on_progress(self, files_done: int, bytes_done: int) -> None:
        self._shell.set_progress(files_done, max(self._total_files, 1))

    def _on_failed(self, message: str) -> None:
        logger.error("Convert failed: %s", message)
        self._shell.set_status("Failed")
        self._finish_worker()

    def _finish_worker(self) -> None:
        if self._worker is not None and self._worker.is_cancelled():
            self._shell.set_status("Cancelled")
        self._worker = None
        self._shell.clear_progress()
        self._set_running(False)
        self.signals.job_finished.emit()

    def _on_cancel(self) -> None:
        if self._worker is not None:
            logger.info("Cancelling…")
            self._shell.set_status("Cancelling…")
            self._worker.cancel()
