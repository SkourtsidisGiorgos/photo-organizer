"""Clean view — duplicates, blurry, small images, DNG+JPG pairs (prompt 10).

One screen with a :class:`~PySide6.QtWidgets.QTabWidget` of four sub-sections, one per
cleaner. Each sub-section is a :class:`_CleanSection`: a directory picker, the cleaner's
options, a **Scan** button that previews candidates in a table on a :class:`Worker` (no
deletion), and a **Delete** button that is preview-first — it shows a confirm dialog with the
count of files to remove, and only on confirmation runs the irreversible delete on a worker.

Subclasses supply the table columns, the scan callable (find_* core function), a row
formatter, and the delete callable (clean_*/apply core function). This keeps the four
sections consistent and mirrors the Organize view's worker wiring. All user-visible output
goes through ``logging`` (and thus the shared log panel); there is no ``print`` here.
"""

from __future__ import annotations

import logging
from abc import abstractmethod
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Generic, TypeVar

import humanize
from PySide6.QtCore import QObject, Signal, SignalInstance

from photorganizer.core import clean, trash
from photorganizer.gui.views.duplicates import DuplicatesReviewSection
from photorganizer.gui.views.settings import SettingsKey, SettingsStore
from photorganizer.gui.views.similar import SimilarReviewSection
from photorganizer.gui.workers import CancelToken, QtProgressReporter, Worker
from photorganizer.models import OperationResult

if TYPE_CHECKING:
    from PySide6.QtWidgets import QHBoxLayout, QWidget

    from photorganizer.gui.app import MainWindow

logger = logging.getLogger(__name__)

T = TypeVar("T")


class _SectionSignals(QObject):
    """Internal signals for a clean sub-section (also a clean hook for tests)."""

    #: Emitted on the UI thread whenever a Scan job has fully settled.
    scan_finished = Signal()
    #: Emitted on the UI thread whenever a Delete job has fully settled.
    delete_finished = Signal()


class _CleanSection(Generic[T]):
    """Base for one cleaner sub-section: dir picker + Scan (preview) + guarded Delete.

    Concrete sections implement :meth:`scan`, :meth:`columns`, :meth:`row_for`, and
    :meth:`delete`. ``confirm_delete`` is an attribute so tests can replace it to avoid a
    blocking modal dialog.
    """

    noun = "file(s)"

    def __init__(self, shell: MainWindow, store: SettingsStore) -> None:
        from PySide6.QtWidgets import (
            QAbstractItemView,
            QGroupBox,
            QHBoxLayout,
            QHeaderView,
            QLineEdit,
            QPushButton,
            QTableWidget,
            QVBoxLayout,
            QWidget,
        )

        self._shell = shell
        self._store = store
        self._worker: Worker | None = None
        self._total = 0
        self._candidates: list[T] = []
        #: The folder the current candidates were found in, whatever the path field says now.
        self._scanned_directory: Path | None = None
        self._last_operation_id: str | None = None
        self._last_directory: Path | None = None
        self.signals = _SectionSignals()
        #: Replaceable confirm hook: returns True to proceed with deletion.
        self.confirm_delete: Callable[[int], bool] = self._confirm_delete_dialog

        from photorganizer.gui.widgets import mark_variant, polish_table

        self.widget = QWidget()
        root = QVBoxLayout(self.widget)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        paths_box = QGroupBox("Folder")
        paths_layout = QVBoxLayout(paths_box)
        self.dir_edit = QLineEdit(store.get_str(SettingsKey.LAST_CLEAN_DIR))
        self.dir_edit.setPlaceholderText("Folder to scan")
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._on_browse)
        paths_layout.addLayout(self._labeled_row("Folder:", self.dir_edit, browse))
        root.addWidget(paths_box)

        options = self.build_options()
        if options is not None:
            root.addWidget(options)

        actions = QHBoxLayout()
        self.scan_btn = QPushButton("Scan")
        mark_variant(self.scan_btn, "primary")
        self.scan_btn.setToolTip("Preview candidates — nothing is deleted")
        self.scan_btn.clicked.connect(self._on_scan)
        self.delete_btn = QPushButton("Delete")
        mark_variant(self.delete_btn, "danger")
        self.delete_btn.setToolTip("Move the files listed below to the trash")
        self.delete_btn.setEnabled(False)
        self.delete_btn.clicked.connect(self._on_delete)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._on_cancel)
        actions.addWidget(self.scan_btn)
        actions.addWidget(self.delete_btn)
        actions.addWidget(self.cancel_btn)
        actions.addStretch(1)
        root.addLayout(actions)

        cols = self.columns()
        self.table = QTableWidget(0, len(cols))
        self.table.setHorizontalHeaderLabels(list(cols))
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        polish_table(self.table)
        root.addWidget(self.table, 1)

        from PySide6.QtWidgets import QLabel

        self.summary_label = QLabel("No scan yet.")
        self.summary_label.setWordWrap(True)
        root.addWidget(self.summary_label)

        undo_row = QHBoxLayout()
        self.undo_btn = QPushButton("Undo")
        mark_variant(self.undo_btn, "primary")
        self.undo_btn.setToolTip("Restore the files just moved to trash to their original paths")
        self.undo_btn.setVisible(False)
        self.undo_btn.clicked.connect(self._on_undo)
        undo_row.addWidget(self.undo_btn)
        undo_row.addStretch(1)
        root.addLayout(undo_row)

    # --- Subclass hooks -------------------------------------------------------------------

    def build_options(self) -> QWidget | None:
        """Return an options widget for this section, or ``None`` if it has no options."""
        return None

    def read_options(self) -> None:
        """Copy option widgets into plain attributes; :meth:`scan` runs off the UI thread."""

    @abstractmethod
    def columns(self) -> Sequence[str]:
        """Return the table column headers."""

    @abstractmethod
    def scan(self, directory: Path, reporter: QtProgressReporter, cancel: CancelToken) -> list[T]:
        """Return the candidate rows for ``directory`` (pure: no deletion)."""

    @abstractmethod
    def row_for(self, candidate: T) -> Sequence[str]:
        """Return the table cell texts for one candidate."""

    @abstractmethod
    def delete(
        self, directory: Path, candidates: list[T], reporter: QtProgressReporter
    ) -> OperationResult:
        """Move exactly ``candidates`` to the trash and return the result."""

    # --- UI helpers -----------------------------------------------------------------------

    def _labeled_row(self, label: str, edit: QWidget, button: QWidget) -> QHBoxLayout:
        from PySide6.QtWidgets import QHBoxLayout, QLabel

        row = QHBoxLayout()
        tag = QLabel(label)
        tag.setMinimumWidth(90)
        row.addWidget(tag)
        row.addWidget(edit, 1)
        row.addWidget(button)
        return row

    def _on_browse(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        chosen = QFileDialog.getExistingDirectory(
            self.widget, "Select folder", self.dir_edit.text()
        )
        if chosen:
            self.dir_edit.setText(chosen)

    def _directory(self) -> Path | None:
        text = self.dir_edit.text().strip()
        if not text:
            logger.warning("Select a folder to scan first.")
            return None
        path = Path(text)
        if not path.is_dir():
            logger.warning("Folder does not exist: %s", text)
            return None
        self._store.set(SettingsKey.LAST_CLEAN_DIR, text)
        return path

    def _set_running(self, running: bool) -> None:
        self.scan_btn.setEnabled(not running)
        self.delete_btn.setEnabled(not running and bool(self._candidates))
        self.cancel_btn.setEnabled(running)

    def _confirm_delete_dialog(self, count: int) -> bool:
        from PySide6.QtWidgets import QMessageBox

        reply = QMessageBox.question(
            self.widget,
            "Confirm deletion",
            f"Move {count} {self.noun} from {self._scanned_directory} to the trash? "
            "You can undo this.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    # --- Scan -----------------------------------------------------------------------------

    def _on_scan(self) -> None:
        directory = self._directory()
        if directory is None:
            return
        logger.info("Scanning %s…", directory)
        self._shell.set_status("Scanning…")
        self.read_options()

        captured: list[T] = []

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            captured.extend(self.scan(directory, rep, cancel))
            return OperationResult(processed=len(captured))

        def on_done(_result: object) -> None:
            self._candidates = captured
            self._scanned_directory = directory
            self._fill_table(captured)
            stopped = self._worker is not None and self._worker.is_cancelled()
            self.summary_label.setText(
                f"Found {len(captured)} {self.noun}"
                + (" before the scan was stopped." if stopped else ".")
            )
            logger.info("Scan complete: %d %s.", len(captured), self.noun)
            self._shell.set_status(f"Scan: {len(captured)} {self.noun}")
            self._finish_worker(self.signals.scan_finished)

        self._start_worker(job, on_done, drive_progress=True)

    def _fill_table(self, candidates: list[T]) -> None:
        from PySide6.QtWidgets import QTableWidgetItem

        self.table.setRowCount(len(candidates))
        for row, candidate in enumerate(candidates):
            for col, text in enumerate(self.row_for(candidate)):
                self.table.setItem(row, col, QTableWidgetItem(text))

    # --- Delete ---------------------------------------------------------------------------

    def _on_delete(self) -> None:
        directory = self._scanned_directory
        if directory is None or not self._candidates:
            logger.warning("Scan first; nothing to delete.")
            return
        count = len(self._candidates)
        if not self.confirm_delete(count):
            logger.info("Deletion cancelled by user.")
            return

        candidates = list(self._candidates)
        logger.info("Deleting %d %s…", count, self.noun)
        self._shell.set_status("Deleting…")

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            return self.delete(directory, candidates, rep)

        def on_done(result: object) -> None:
            assert isinstance(result, OperationResult)
            self._candidates = []
            self.table.setRowCount(0)
            if result.operation_id:
                self.summary_label.setText(
                    f"Moved {result.processed} file(s) to trash, {result.failed} failed — "
                    f"freed {humanize.naturalsize(result.total_bytes)}."
                )
                self._last_operation_id = result.operation_id
                self._last_directory = directory
                self.undo_btn.setText(f"Undo (restore {result.processed} file(s))")
                self.undo_btn.setVisible(True)
            else:
                self.summary_label.setText(
                    f"Deleted {result.processed}, failed {result.failed} — "
                    f"freed {humanize.naturalsize(result.total_bytes)}."
                )
                self.undo_btn.setVisible(False)
            self._shell.set_status("Done")
            self._finish_worker(self.signals.delete_finished)

        self._start_worker(job, on_done, drive_progress=True)

    def _on_undo(self) -> None:
        if self._last_operation_id is None or self._last_directory is None:
            return
        op_id = self._last_operation_id
        directory = self._last_directory
        logger.info("Undoing trash operation %s…", op_id)
        self._shell.set_status("Undoing…")

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            undo_report = trash.undo(directory, op_id, reporter=rep)
            return OperationResult(
                processed=undo_report.restored,
                failed=undo_report.failed,
                skipped=undo_report.already_restored,
            )

        def on_done(result: object) -> None:
            assert isinstance(result, OperationResult)
            self.summary_label.setText(
                f"Restored {result.processed} file(s), {result.failed} failed."
            )
            logger.info("Undo complete: %d restored, %d failed.", result.processed, result.failed)
            self.undo_btn.setVisible(False)
            self._last_operation_id = None
            self._last_directory = None
            self._shell.set_status("Done")
            self._finish_worker(self.signals.delete_finished)

        self._start_worker(job, on_done, drive_progress=False)

    # --- Worker lifecycle -----------------------------------------------------------------

    def _start_worker(
        self,
        job: Callable[[QtProgressReporter, CancelToken], OperationResult],
        on_done: Callable[[object], None],
        *,
        drive_progress: bool,
    ) -> None:
        reporter = QtProgressReporter()
        worker = Worker(job, reporter)
        self._worker = worker

        worker.deliver_to(
            self.widget,
            on_done,
            self._on_failed,
            on_started=self._on_started if drive_progress else None,
            on_progress=self._on_progress if drive_progress else None,
        )

        self._set_running(True)
        worker.start()

    def _on_started(self, total_files: int, total_bytes: int) -> None:
        self._total = total_files
        self._shell.set_progress(0, max(total_files, 1))

    def _on_progress(self, files_done: int, bytes_done: int) -> None:
        self._shell.set_progress(files_done, max(self._total, 1))

    def _on_failed(self, message: str) -> None:
        logger.error("Clean operation failed: %s", message)
        self._shell.set_status("Failed")
        self._finish_worker(self.signals.scan_finished)

    def _finish_worker(self, done_signal: SignalInstance) -> None:
        if self._worker is not None and self._worker.is_cancelled():
            self._shell.set_status("Cancelled")
        self._worker = None
        self._shell.clear_progress()
        self._set_running(False)
        done_signal.emit()

    def _on_cancel(self) -> None:
        if self._worker is not None:
            logger.info("Cancelling…")
            self._shell.set_status("Cancelling…")
            self._worker.cancel()


# --- Concrete sections ----------------------------------------------------------------
#
# Duplicates (prompt 06) has its own, much richer sub-section — see
# ``gui/views/duplicates.py``'s ``DuplicatesReviewSection`` — since a duplicate group needs
# thumbnails and a per-member keeper decision rather than a single preview-table row.


class _BlurrySection(_CleanSection[clean.BlurCandidate]):
    noun = "blurry image(s)"

    def build_options(self) -> QWidget | None:
        from PySide6.QtWidgets import QDoubleSpinBox, QGroupBox, QHBoxLayout, QLabel

        box = QGroupBox("Options")
        layout = QHBoxLayout(box)
        self.threshold_spin = QDoubleSpinBox()
        self.threshold_spin.setRange(0.0, 100000.0)
        self.threshold_spin.setValue(self._store.get_float(SettingsKey.BLUR_THRESHOLD))
        layout.addWidget(QLabel("Blur threshold:"))
        layout.addWidget(self.threshold_spin)
        layout.addStretch(1)
        return box

    def read_options(self) -> None:
        self._threshold = self.threshold_spin.value()

    def columns(self) -> Sequence[str]:
        return ("Path", "Score", "Size")

    def scan(
        self, directory: Path, reporter: QtProgressReporter, cancel: CancelToken
    ) -> list[clean.BlurCandidate]:
        return clean.find_blurry_images(
            directory, threshold=self._threshold, reporter=reporter, is_cancelled=cancel
        )

    def row_for(self, candidate: clean.BlurCandidate) -> Sequence[str]:
        return (str(candidate.path), f"{candidate.score:.1f}", humanize.naturalsize(candidate.size))

    def delete(
        self, directory: Path, candidates: list[clean.BlurCandidate], reporter: QtProgressReporter
    ) -> OperationResult:
        return clean.clean_blurry_images(
            directory, candidates=candidates, delete=True, reporter=reporter
        )


class _SmallSection(_CleanSection[clean.SmallCandidate]):
    noun = "small image(s)"

    def build_options(self) -> QWidget | None:
        from PySide6.QtWidgets import QGroupBox, QHBoxLayout, QLabel, QSpinBox

        box = QGroupBox("Options")
        layout = QHBoxLayout(box)
        self.dimension_spin = QSpinBox()
        self.dimension_spin.setRange(1, 100000)
        self.dimension_spin.setValue(self._store.get_int(SettingsKey.SMALL_DIMENSION))
        layout.addWidget(QLabel("Max dimension:"))
        layout.addWidget(self.dimension_spin)
        layout.addStretch(1)
        return box

    def read_options(self) -> None:
        self._max_dimension = self.dimension_spin.value()

    def columns(self) -> Sequence[str]:
        return ("Path", "Dimensions", "Size")

    def scan(
        self, directory: Path, reporter: QtProgressReporter, cancel: CancelToken
    ) -> list[clean.SmallCandidate]:
        return clean.find_small_images(
            directory, max_dimension=self._max_dimension, reporter=reporter, is_cancelled=cancel
        )

    def row_for(self, candidate: clean.SmallCandidate) -> Sequence[str]:
        w, h = candidate.dimensions
        return (str(candidate.path), f"{w}x{h}", humanize.naturalsize(candidate.size))

    def delete(
        self, directory: Path, candidates: list[clean.SmallCandidate], reporter: QtProgressReporter
    ) -> OperationResult:
        return clean.clean_small_images(
            directory, candidates=candidates, delete=True, reporter=reporter
        )


class _PairsSection(_CleanSection[clean.PairCandidate]):
    noun = "redundant JPG(s)"

    def columns(self) -> Sequence[str]:
        return ("JPG (delete)", "RAW (keep)", "Size")

    def scan(
        self, directory: Path, reporter: QtProgressReporter, cancel: CancelToken
    ) -> list[clean.PairCandidate]:
        return clean.find_dng_jpg_pairs(directory, reporter=reporter, is_cancelled=cancel)

    def row_for(self, candidate: clean.PairCandidate) -> Sequence[str]:
        return (str(candidate.jpg), candidate.raw.name, humanize.naturalsize(candidate.size))

    def delete(
        self, directory: Path, candidates: list[clean.PairCandidate], reporter: QtProgressReporter
    ) -> OperationResult:
        return clean.clean_dng_jpg_pairs(
            directory, candidates=candidates, delete=True, reporter=reporter
        )


class CleanView:
    """The Clean screen: a tab widget of the four cleaner sub-sections."""

    def __init__(self, shell: MainWindow, store: SettingsStore) -> None:
        from PySide6.QtWidgets import QTabWidget, QVBoxLayout, QWidget

        from photorganizer.gui.widgets import make_header

        self._shell = shell
        self._store = store

        self.duplicates = DuplicatesReviewSection(shell, store)
        self.similar = SimilarReviewSection(shell, store)
        self.blurry = _BlurrySection(shell, store)
        self.small = _SmallSection(shell, store)
        self.pairs = _PairsSection(shell, store)

        self.widget = QWidget()
        layout = QVBoxLayout(self.widget)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(10)
        layout.addWidget(
            make_header(
                "Clean",
                "Find and remove clutter: duplicates, blurry shots, tiny images, and "
                "JPGs that shadow a RAW file. Scan is always a safe preview.",
            )
        )
        self.tabs = QTabWidget()
        self.tabs.addTab(self.duplicates.widget, "Duplicates")
        self.tabs.addTab(self.similar.widget, "Similar photos")
        self.tabs.addTab(self.blurry.widget, "Blurry")
        self.tabs.addTab(self.small.widget, "Small images")
        self.tabs.addTab(self.pairs.widget, "DNG+JPG pairs")
        layout.addWidget(self.tabs)
