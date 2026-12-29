"""Clean view: duplicates, similar photos, blurry ones, small images, and JPGs with a RAW.

Duplicates and Similar photos come in groups, of which one stays, and have views of their own. The
other three are :class:`_CleanSection`: one list of photos, shown as pictures. Searching never
deletes anything, and nothing is marked at first: a photo goes only if the user unticks it, and is
deleted from both drives unless the user wants that differently.
"""

from __future__ import annotations

import functools
import logging
from abc import abstractmethod
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Final, Generic, TypeVar

import humanize
from PySide6.QtCore import QObject, Qt, QUrl, Signal, SignalInstance
from PySide6.QtGui import QDesktopServices, QIcon
from PySide6.QtWidgets import (
    QDoubleSpinBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidgetItem,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from photorganizer.core import clean, library, remove, thumbnails
from photorganizer.gui.views.duplicates import DuplicatesReviewSection
from photorganizer.gui.views.other_drive import OtherDrive
from photorganizer.gui.views.settings import SettingsKey, SettingsStore, follow_library
from photorganizer.gui.views.similar import SimilarReviewSection
from photorganizer.gui.widgets import make_header, mark_variant, picture_icon
from photorganizer.gui.widgets.photo_tiles import PhotoTiles
from photorganizer.gui.workers import CancelToken, QtProgressReporter, Worker
from photorganizer.models import OperationResult

if TYPE_CHECKING:
    from photorganizer.gui.app import MainWindow

logger = logging.getLogger(__name__)

#: Pictures made in one go. After that, the ones that are on screen by then come first.
_PICTURES_AT_ONCE: Final = 4
#: Pictures kept in memory. A long list would need gigabytes for all of them.
_MAX_PICTURES: Final = 600

T = TypeVar("T", clean.BlurCandidate, clean.SmallCandidate, clean.PairCandidate)


class _SectionSignals(QObject):
    """Internal signals for a clean sub-section (also a clean hook for tests)."""

    #: Emitted on the UI thread whenever a Scan job has fully settled.
    scan_finished = Signal()
    #: Emitted on the UI thread whenever a Delete job has fully settled.
    delete_finished = Signal()
    #: Emitted when all tiles on screen have their picture.
    pictures_shown = Signal()


class _CleanSection(Generic[T]):
    """One list of photos to look through: search, untick what can go, delete."""

    #: What is looked for, in the plural.
    noun = "photos"
    #: Said above the photos before the first search.
    explanation = ""

    def __init__(self, shell: MainWindow, store: SettingsStore) -> None:
        self._shell = shell
        self._store = store
        self._worker: Worker | None = None
        self._total = 0
        #: One for each tile, in the same order.
        self._candidates: list[T] = []
        #: The folder they were found in, whatever the folder field says now.
        self._scanned_directory: Path | None = None
        self._last_report: remove.RemoveReport | None = None
        self._before_delete: list[T] = []
        self._items: dict[Path, QListWidgetItem] = {}
        #: Photos whose picture is shown or was tried, the oldest first.
        self._pictures: dict[Path, None] = {}
        self._picture_worker: Worker | None = None
        self.signals = _SectionSignals()
        #: Replaceable confirm hook (files, bytes) -> proceed?; tests swap this out.
        self.confirm_delete: Callable[[int, int], bool] = self._confirm_delete_dialog

        self.widget = QWidget()
        root = QVBoxLayout(self.widget)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        self.dir_edit = QLineEdit()
        find = functools.partial(store.library, SettingsKey.LAST_CLEAN_DIR)
        follow_library(shell, "Clean", self.dir_edit, find)
        self.dir_edit.setPlaceholderText("The folder with your photos")
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._on_browse)
        self.scan_btn = QPushButton(f"Find {self.noun}")
        mark_variant(self.scan_btn, "primary")
        self.scan_btn.clicked.connect(self._on_scan)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._on_cancel)
        self.other = OtherDrive(shell, store, self.dir_edit)
        root.addLayout(self.other.rows(browse, self.scan_btn, self.cancel_btn))

        if (options := self.build_options()) is not None:
            root.addLayout(options)
        self.summary_label = QLabel(self.explanation)
        self.summary_label.setWordWrap(True)
        root.addWidget(self.summary_label)

        self.tiles = PhotoTiles()
        self.tiles.setMinimumHeight(290)
        self.tiles.itemChanged.connect(self._on_tick)
        self.tiles.itemDoubleClicked.connect(self._open)
        self.tiles.view_changed.connect(self._load_pictures)
        root.addWidget(self.tiles, 1)

        actions = QHBoxLayout()
        self.keep_all_btn = QPushButton("Tick all")
        self.keep_all_btn.clicked.connect(lambda: self._tick_all(True))
        self.keep_none_btn = QPushButton("Untick all")
        self.keep_none_btn.clicked.connect(lambda: self._tick_all(False))
        self.undo_btn = QPushButton("Undo")
        mark_variant(self.undo_btn, "primary")
        self.undo_btn.setVisible(False)
        self.undo_btn.clicked.connect(self._on_undo)
        self.delete_btn = QPushButton()
        mark_variant(self.delete_btn, "danger")
        self.delete_btn.clicked.connect(self._on_delete)
        actions.addWidget(self.keep_all_btn)
        actions.addWidget(self.keep_none_btn)
        actions.addStretch(1)
        actions.addWidget(self.undo_btn)
        actions.addWidget(self.delete_btn)
        root.addLayout(actions)
        self._set_running(False)

    # --- Subclass hooks -------------------------------------------------------------------

    def build_options(self) -> QHBoxLayout | None:
        """The options of this section, or ``None`` if it has none."""
        return None

    def read_options(self) -> None:
        """Copy option widgets into plain attributes; :meth:`scan` runs off the UI thread."""

    @abstractmethod
    def scan(self, directory: Path, reporter: QtProgressReporter, cancel: CancelToken) -> list[T]:
        """Return the photos to look at in ``directory`` (pure: no deletion)."""

    @abstractmethod
    def path_of(self, candidate: T) -> Path:
        """The photo that is shown, and that can be deleted."""

    @abstractmethod
    def describe(self, candidate: T) -> str:
        """Why it is in the list, in a few words."""

    def delete(
        self, root: Path, chosen: Sequence[T], other: Path | None, reporter: QtProgressReporter
    ) -> remove.RemoveReport:
        """Move exactly ``chosen`` to the trash, on the drive ``other`` too if there is one."""
        return remove.delete_selected(
            root, [self.path_of(c) for c in chosen], other_root=other, reporter=reporter
        )

    # --- Choosing -------------------------------------------------------------------------

    def _chosen(self) -> list[T]:
        """The photos without a tick: the ones to delete."""
        return [
            candidate
            for row, candidate in enumerate(self._candidates)
            if self.tiles.item(row).checkState() != Qt.CheckState.Checked
        ]

    def _on_tick(self, item: QListWidgetItem) -> None:
        self._label(self.tiles.row(item))
        self._update_delete_button()

    def _tick_all(self, ticked: bool) -> None:
        state = Qt.CheckState.Checked if ticked else Qt.CheckState.Unchecked
        self.tiles.blockSignals(True)
        for row in range(self.tiles.count()):
            self.tiles.item(row).setCheckState(state)
        self.tiles.blockSignals(False)
        for row in range(self.tiles.count()):
            self._label(row)
        self._update_delete_button()

    def _update_delete_button(self) -> None:
        chosen = self._chosen()
        size = humanize.naturalsize(sum(c.size for c in chosen))
        self.delete_btn.setText(
            f"Delete {len(chosen):,} photo(s), {size}" if chosen else "Delete unticked photos"
        )
        self.delete_btn.setEnabled(bool(chosen) and self._worker is None)

    # --- Showing --------------------------------------------------------------------------

    def _label(self, row: int) -> None:
        """Write under a photo what it is, and what will happen to it."""
        item, candidate = self.tiles.item(row), self._candidates[row]
        path = self.path_of(candidate)
        folder = path.parent
        if self._scanned_directory is not None and folder.is_relative_to(self._scanned_directory):
            folder = folder.relative_to(self._scanned_directory)
        stays = item.checkState() == Qt.CheckState.Checked
        size = humanize.naturalsize(candidate.size)
        last = str(folder) if stays else "✕ Will be deleted"
        self.tiles.blockSignals(True)
        item.setText(f"{path.name}\n{self.describe(candidate)}, {size}\n{last}")
        self.tiles.blockSignals(False)

    def _show(self, candidates: list[T]) -> None:
        self._candidates = candidates
        self._pictures = {}
        self.tiles.blockSignals(True)
        self.tiles.clear()
        self._items = {}
        for candidate in candidates:
            path = self.path_of(candidate)
            self._items[path] = self.tiles.add_photo(path, "", ticked=True)
        self.tiles.blockSignals(False)
        for row in range(len(candidates)):
            self._label(row)
        self._update_delete_button()

    def _take_away(self, gone: set[Path]) -> None:
        """Drop the deleted photos from the list, and leave the rest as it is."""
        self._candidates = [c for c in self._candidates if self.path_of(c) not in gone]
        self.tiles.setUpdatesEnabled(False)
        for path in gone:
            if (item := self._items.pop(path, None)) is not None:
                self.tiles.takeItem(self.tiles.row(item))
        self.tiles.setUpdatesEnabled(True)
        self._update_delete_button()
        self._load_pictures()

    def _load_pictures(self) -> None:
        """Get the pictures of the photos on screen, a few at a time."""
        directory = self._scanned_directory
        if self._picture_worker is not None or directory is None:
            return
        wanted = [self.tiles.path_of(item) for item in self.tiles.on_screen()]
        missing = [path for path in wanted if path not in self._pictures][:_PICTURES_AT_ONCE]
        if not missing:
            self.signals.pictures_shown.emit()
            return
        root = library.find_root(directory) or directory
        found: dict[Path, Path] = {}

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            for path in missing:
                if cancel.is_cancelled():
                    break
                found[path] = thumbnails.get_thumbnail(root, path).path
                rep.on_file(path, 0)
            return OperationResult(processed=len(found))

        def show_new(_files_done: int, _bytes_done: int) -> None:
            """Each picture as soon as it is there: a large photo takes half a second."""
            self.tiles.blockSignals(True)
            for path in list(found):
                if (item := self._items.get(path)) is not None:
                    item.setIcon(picture_icon(found[path]))
                del found[path]
            self.tiles.blockSignals(False)
            self.tiles.viewport().update()

        def settle() -> None:
            self._picture_worker = None
            self._pictures.update(dict.fromkeys(missing))  # also those that failed: try only once
            show_new(0, 0)
            self.tiles.blockSignals(True)
            on_screen = set(wanted)
            for path in [p for p in self._pictures if p not in on_screen]:
                if len(self._pictures) <= _MAX_PICTURES:
                    break
                del self._pictures[path]
                if (item := self._items.get(path)) is not None:
                    item.setIcon(QIcon())
            self.tiles.blockSignals(False)

        def on_done(_result: object) -> None:
            settle()
            self._load_pictures()

        def on_failed(message: str) -> None:
            logger.warning("Could not show some of the pictures: %s", message)
            settle()

        worker = Worker(job, QtProgressReporter(), background=True)
        self._picture_worker = worker
        worker.deliver_to(self.widget, on_done, on_failed, on_progress=show_new)
        worker.start()

    def _open(self, item: QListWidgetItem) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.tiles.path_of(item))))

    # --- Folder ---------------------------------------------------------------------------

    def _on_browse(self) -> None:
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
            self._scanned_directory = directory
            stopped = self._worker is not None and self._worker.is_cancelled()
            self._show(captured)
            self.undo_btn.setVisible(False)
            until = " before the search was stopped" if stopped else ""
            if captured:
                text = (
                    f"{len(captured):,} {self.noun} found{until}. Ticked photos stay. Click the "
                    "ones that can go, then press Delete. A double click opens a photo."
                )
            else:
                text = f"No {self.noun} found{until}."
            self.summary_label.setText(text)
            logger.info("Scan complete: %d %s.", len(captured), self.noun)
            self._shell.set_status(f"{len(captured):,} {self.noun} found")
            self._finish_worker(self.signals.scan_finished)

        self._start_worker(job, on_done, drive_progress=True)

    # --- Delete ---------------------------------------------------------------------------

    def _confirm_delete_dialog(self, files: int, size: int) -> bool:
        assert self._scanned_directory is not None
        return self.other.ask(self.widget, self._scanned_directory, files, size)

    def _on_delete(self) -> None:
        directory, chosen = self._scanned_directory, self._chosen()
        if directory is None or not chosen or self._worker is not None:
            return
        if not self.confirm_delete(len(chosen), sum(c.size for c in chosen)):
            logger.info("Deletion cancelled by user.")
            return
        root = library.find_root(directory) or directory
        other = self.other.path_for(directory)
        before = list(self._candidates)
        logger.info("Deleting %d %s…", len(chosen), self.noun)
        self._shell.set_status("Deleting…")
        reports: list[remove.RemoveReport] = []

        def job(rep: QtProgressReporter, _cancel: CancelToken) -> OperationResult:
            reports.append(self.delete(root, chosen, other, rep))
            return OperationResult(processed=len(reports[0].library.deleted))

        def on_done(_result: object) -> None:
            report = reports[0]
            self._take_away(set(report.library.deleted))
            self.summary_label.setText(report.describe())
            if report.library.operation_id is not None:
                self._last_report = report
                self._before_delete = before
                self.undo_btn.setVisible(True)
            self._shell.set_status("Done")
            self._finish_worker(self.signals.delete_finished)

        self._start_worker(job, on_done, drive_progress=True)

    def _on_undo(self) -> None:
        report = self._last_report
        if report is None or self._worker is not None:
            return
        logger.info("Undoing the last deletion…")
        self._shell.set_status("Undoing…")

        def job(rep: QtProgressReporter, _cancel: CancelToken) -> OperationResult:
            undone = remove.undo(report, reporter=rep)
            return OperationResult(processed=undone.restored, failed=undone.failed)

        def on_done(result: object) -> None:
            assert isinstance(result, OperationResult)
            self._show([c for c in self._before_delete if self.path_of(c).is_file()])
            self.summary_label.setText(
                f"Restored {result.processed:,} file(s)"
                + (f", {result.failed:,} failed." if result.failed else ".")
            )
            self.undo_btn.setVisible(False)
            self._last_report = None
            self._shell.set_status("Done")
            self._finish_worker(self.signals.delete_finished)

        self._start_worker(job, on_done, drive_progress=False)

    # --- Worker lifecycle -----------------------------------------------------------------

    def _set_running(self, running: bool) -> None:
        for button in (self.scan_btn, self.keep_all_btn, self.keep_none_btn, self.undo_btn):
            button.setEnabled(not running)
        self.tiles.setEnabled(not running)
        self.cancel_btn.setEnabled(running)
        self._update_delete_button()

    def _start_worker(
        self,
        job: Callable[[QtProgressReporter, CancelToken], OperationResult],
        on_done: Callable[[object], None],
        *,
        drive_progress: bool,
    ) -> None:
        worker = Worker(job, QtProgressReporter())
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


class _BlurrySection(_CleanSection[clean.BlurCandidate]):
    noun = "blurry photos"
    explanation = (
        "Lists the photos with the least detail, the blurriest first. A sharp photo of a plain "
        "wall or the sky can be among them, so look before you delete. The first search reads "
        "every picture and can take half an hour. After that, only new ones."
    )

    def build_options(self) -> QHBoxLayout | None:
        layout = QHBoxLayout()
        self.threshold_spin = QDoubleSpinBox()
        self.threshold_spin.setRange(0.0, 100000.0)
        self.threshold_spin.setValue(self._store.get_float(SettingsKey.BLUR_THRESHOLD))
        self.threshold_spin.setToolTip("A higher number finds more photos")
        layout.addWidget(QLabel("Blurry below a sharpness of:"))
        layout.addWidget(self.threshold_spin)
        layout.addStretch(1)
        return layout

    def read_options(self) -> None:
        self._threshold = self.threshold_spin.value()

    def scan(
        self, directory: Path, reporter: QtProgressReporter, cancel: CancelToken
    ) -> list[clean.BlurCandidate]:
        return clean.find_blurry_images(
            directory, threshold=self._threshold, reporter=reporter, is_cancelled=cancel
        )

    def path_of(self, candidate: clean.BlurCandidate) -> Path:
        return candidate.path

    def describe(self, candidate: clean.BlurCandidate) -> str:
        return f"Sharpness {candidate.score:.0f}"


class _SmallSection(_CleanSection[clean.SmallCandidate]):
    noun = "small images"
    explanation = "Lists tiny images, such as stickers, icons and previews from chats."

    def build_options(self) -> QHBoxLayout | None:
        layout = QHBoxLayout()
        self.dimension_spin = QSpinBox()
        self.dimension_spin.setRange(1, 100000)
        self.dimension_spin.setSuffix(" pixels")
        self.dimension_spin.setValue(self._store.get_int(SettingsKey.SMALL_DIMENSION))
        layout.addWidget(QLabel("Width and height are up to:"))
        layout.addWidget(self.dimension_spin)
        layout.addStretch(1)
        return layout

    def read_options(self) -> None:
        self._max_dimension = self.dimension_spin.value()

    def scan(
        self, directory: Path, reporter: QtProgressReporter, cancel: CancelToken
    ) -> list[clean.SmallCandidate]:
        return clean.find_small_images(
            directory, max_dimension=self._max_dimension, reporter=reporter, is_cancelled=cancel
        )

    def path_of(self, candidate: clean.SmallCandidate) -> Path:
        return candidate.path

    def describe(self, candidate: clean.SmallCandidate) -> str:
        return f"{candidate.dimensions[0]}x{candidate.dimensions[1]}"


class _PairsSection(_CleanSection[clean.PairCandidate]):
    noun = "JPGs with a RAW"
    explanation = (
        "Lists the JPGs that your camera saved next to a RAW file (DNG) of the same photo. Only "
        "the JPG can be deleted here; the RAW stays."
    )

    def scan(
        self, directory: Path, reporter: QtProgressReporter, cancel: CancelToken
    ) -> list[clean.PairCandidate]:
        return clean.find_dng_jpg_pairs(directory, reporter=reporter, is_cancelled=cancel)

    def path_of(self, candidate: clean.PairCandidate) -> Path:
        return candidate.jpg

    def describe(self, candidate: clean.PairCandidate) -> str:
        return f"{candidate.raw.name} stays"

    def delete(
        self,
        root: Path,
        chosen: Sequence[clean.PairCandidate],
        other: Path | None,
        reporter: QtProgressReporter,
    ) -> remove.RemoveReport:
        return clean.delete_pairs(root, chosen, other_root=other, reporter=reporter)


class CleanView:
    """The Clean screen: one tab for each kind of thing to look for."""

    def __init__(self, shell: MainWindow, store: SettingsStore) -> None:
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
                "Find what you don't need: duplicates, near-identical and blurry photos, tiny "
                "images, and JPGs that you also have as RAW. Searching never deletes anything.",
            )
        )
        self.tabs = QTabWidget()
        self.tabs.addTab(self.duplicates.widget, "Duplicates")
        self.tabs.addTab(self.similar.widget, "Similar photos")
        self.tabs.addTab(self.blurry.widget, "Blurry")
        self.tabs.addTab(self.small.widget, "Small images")
        self.tabs.addTab(self.pairs.widget, "JPG + RAW")
        layout.addWidget(self.tabs)
        self.tabs.currentChanged.connect(self._on_tab_changed)

    def _on_tab_changed(self, _index: int) -> None:
        """The choice to delete from both drives is one for all tabs."""
        for section in (self.duplicates, self.similar, self.blurry, self.small, self.pairs):
            section.other.update()
