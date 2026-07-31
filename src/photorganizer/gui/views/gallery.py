"""Gallery browser (prompt 08) — browse the library visually by year/month, preview full-size.

Read-only against the library: nothing here ever writes a media file. The sidebar tree is
built from :mod:`photorganizer.core.gallery` (the ``YEAR/MM/`` folder structure *is* the
navigation model — no new database); the center grid is a real ``QListView`` in IconMode
backed by a small custom :class:`~PySide6.QtCore.QAbstractListModel` (:class:`_GalleryModel`)
so a 2,000-photo month never costs one widget per photo. Thumbnails decode lazily, only for
the currently visible rows (+/- one screen of buffer), on a
:class:`~photorganizer.gui.workers.Worker` via the shared
:mod:`photorganizer.core.thumbnails` cache — the same pattern
``gui/views/duplicates.py`` (prompt 06) established for lazy, worker-driven thumbnail decode.

Switching months (or changing the filter/sort) bumps ``_entries_generation``; any in-flight
thumbnail-decode worker whose captured generation no longer matches on completion discards
its results instead of touching the model — the existing "discard if the user moved on"
pattern, adapted from ``duplicates.py``.

The preview overlay is a second page of this view's own :class:`~PySide6.QtWidgets.
QStackedWidget`, not a separate top-level window, so it fills the Gallery view's content area
(the shell's sidebar/log panel stay put) rather than covering the whole desktop.
"""

from __future__ import annotations

import calendar
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

import humanize
from PySide6.QtCore import QModelIndex, QObject, QPoint, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QIcon, QKeyEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSplitter,
    QStackedWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from photorganizer.core import gallery as gallery_core
from photorganizer.core import thumbnails
from photorganizer.core.gallery import GalleryEntry, GalleryNode, GalleryTree
from photorganizer.gui.views.settings import SettingsKey, SettingsStore
from photorganizer.gui.widgets import make_header
from photorganizer.gui.workers import CancelToken, QtProgressReporter, Worker
from photorganizer.models import MediaKind, OperationResult

if TYPE_CHECKING:
    from photorganizer.gui.app import MainWindow

logger = logging.getLogger(__name__)

#: Grid thumbnails are always decoded/cached at the shared module's fixed resolution
#: (see core/thumbnails.THUMB_SIZE); the size control below only changes *display* size in the
#: QListView (Qt scales the cached pixmap), so the shared cache never needs a second,
#: size-keyed entry per grid thumbnail — the same file's cache entry serves every zoom level.
_MIN_THUMB_SIZE = 64
_MAX_THUMB_SIZE = 256
_DEFAULT_THUMB_SIZE = 160
_THUMB_LOAD_DEBOUNCE_MS = 60

#: (label, MediaKind or None for "all kinds") shown in the kind filter combo.
_KIND_CHOICES: tuple[tuple[str, MediaKind | None], ...] = (
    ("All kinds", None),
    ("Photos", MediaKind.IMAGE),
    ("RAW", MediaKind.RAW),
    ("Videos", MediaKind.VIDEO),
)

_SORT_CHOICES: tuple[tuple[str, str], ...] = (
    ("Taken date", "taken"),
    ("Filename", "filename"),
)

_PATH_ROLE = int(Qt.ItemDataRole.UserRole) + 1


def _dimensions(path: Path) -> tuple[int, int] | None:
    """Best-effort image dimensions for the hover tooltip — a cheap header read, not a full
    decode. ``None`` for RAW/video/unreadable files; the tooltip just omits the line."""
    from PIL import Image

    try:
        with Image.open(path) as img:
            return img.size
    except Exception:
        return None


def _camera_model(path: Path) -> str | None:
    """Best-effort EXIF camera model for the preview strip, or ``None`` if unavailable."""
    from PIL import Image

    try:
        with Image.open(path) as img:
            getexif = getattr(img, "_getexif", None)
            exif = getexif() if callable(getexif) else None
            if not exif:
                return None
            model = exif.get(272)  # EXIF "Model" tag
            return str(model).strip() if model else None
    except Exception:
        return None


class _GridEntry:
    """Mutable per-row state: the immutable core entry plus lazily-filled UI extras."""

    __slots__ = ("dims", "dims_loaded", "entry", "icon")

    def __init__(self, entry: GalleryEntry) -> None:
        self.entry = entry
        self.icon: QIcon | None = None
        self.dims: tuple[int, int] | None = None
        self.dims_loaded = False


def _tooltip_text(grid_entry: _GridEntry) -> str:
    entry = grid_entry.entry
    lines = [entry.path.name]
    if entry.taken is not None:
        low = " (low confidence)" if entry.date_source in ("filesystem", "now") else ""
        lines.append(f"Taken: {entry.taken.strftime('%Y-%m-%d %H:%M:%S')}{low}")
    lines.append(f"Size: {humanize.naturalsize(entry.size)}")
    if not grid_entry.dims_loaded:
        grid_entry.dims = _dimensions(entry.path)
        grid_entry.dims_loaded = True
    if grid_entry.dims is not None:
        lines.append(f"Dimensions: {grid_entry.dims[0]}x{grid_entry.dims[1]}")
    return "\n".join(lines)


def _build_placeholder_icon() -> QIcon:
    """A neutral gray square shown for grid items whose thumbnail hasn't decoded yet.

    Deliberately a real, appropriately-sized pixmap (not a null ``QIcon()``): besides matching
    the spec ("cache misses show a neutral placeholder that fills in"), a null icon collapses
    a grid item's layout size down to just its text label, which in turn breaks
    ``indexAt``-based visible-range detection (there is no meaningful item geometry to hit
    yet) — the same bug this fixes doubles as what made the grid's virtualization untestable.
    """
    from PySide6.QtGui import QColor, QPainter, QPixmap

    pixmap = QPixmap(_MAX_THUMB_SIZE, _MAX_THUMB_SIZE)
    pixmap.fill(QColor(120, 122, 128))
    painter = QPainter(pixmap)
    painter.fillRect(
        pixmap.rect().adjusted(4, 4, -4, -4), QColor(140, 142, 148)
    )
    painter.end()
    return QIcon(pixmap)


def _build_model_class() -> type:
    """Build the real ``QAbstractListModel`` subclass, importing Qt only when first called."""
    from PySide6.QtCore import QAbstractListModel, QPersistentModelIndex

    _AnyIndex = QModelIndex | QPersistentModelIndex

    class _Model(QAbstractListModel):
        def __init__(self, parent: QObject | None = None) -> None:
            super().__init__(parent)
            self._rows: list[_GridEntry] = []
            self._placeholder_icon: QIcon | None = None

        def set_rows(self, rows: list[_GridEntry]) -> None:
            self.beginResetModel()
            self._rows = rows
            self.endResetModel()

        def rows(self) -> list[_GridEntry]:
            return self._rows

        def entry_at(self, row: int) -> _GridEntry | None:
            if 0 <= row < len(self._rows):
                return self._rows[row]
            return None

        def rowCount(self, parent: _AnyIndex = QModelIndex()) -> int:
            if parent.isValid():
                return 0
            return len(self._rows)

        def data(self, index: _AnyIndex, role: int = 0) -> Any:
            if not index.isValid() or not (0 <= index.row() < len(self._rows)):
                return None
            grid_entry = self._rows[index.row()]
            if role == int(Qt.ItemDataRole.DisplayRole):
                return grid_entry.entry.path.name
            if role == int(Qt.ItemDataRole.DecorationRole):
                if grid_entry.icon is not None:
                    return grid_entry.icon
                if self._placeholder_icon is None:
                    self._placeholder_icon = _build_placeholder_icon()
                return self._placeholder_icon
            if role == int(Qt.ItemDataRole.ToolTipRole):
                return _tooltip_text(grid_entry)
            if role == _PATH_ROLE:
                return grid_entry.entry.path
            return None

        def set_icon(self, row: int, icon: QIcon) -> None:
            if not (0 <= row < len(self._rows)):
                return
            self._rows[row].icon = icon
            idx = self.index(row)
            self.dataChanged.emit(idx, idx, [int(Qt.ItemDataRole.DecorationRole)])

    return _Model


def _build_grid_view_class() -> type:
    """Build the ``QListView`` subclass adding Ctrl+wheel zoom and a resize signal."""
    from PySide6.QtCore import Signal as _Signal
    from PySide6.QtWidgets import QListView as _QListView

    class _GridView(_QListView):
        zoom_requested = _Signal(int)
        viewport_changed = _Signal()

        def wheelEvent(self, event: object) -> None:
            from PySide6.QtGui import QWheelEvent

            assert isinstance(event, QWheelEvent)
            if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                delta = 12 if event.angleDelta().y() > 0 else -12
                self.zoom_requested.emit(delta)
                event.accept()
                return
            super().wheelEvent(event)

        def resizeEvent(self, event: object) -> None:
            super().resizeEvent(event)  # type: ignore[arg-type]
            self.viewport_changed.emit()

    return _GridView


def _build_preview_widget_class() -> type:
    """Build the preview overlay's key-handling ``QWidget`` subclass."""
    from PySide6.QtCore import Signal as _Signal
    from PySide6.QtWidgets import QWidget as _QWidget

    class _PreviewWidget(_QWidget):
        next_requested = _Signal()
        prev_requested = _Signal()
        close_requested = _Signal()

        def keyPressEvent(self, event: object) -> None:
            assert isinstance(event, QKeyEvent)
            key = event.key()
            if key == Qt.Key.Key_Escape:
                self.close_requested.emit()
                return
            if key in (Qt.Key.Key_Right, Qt.Key.Key_Down):
                self.next_requested.emit()
                return
            if key in (Qt.Key.Key_Left, Qt.Key.Key_Up):
                self.prev_requested.emit()
                return
            super().keyPressEvent(event)

    return _PreviewWidget


#: Qt "node kind" -> UserRole payload stored on each tree item.
_TREE_NODE_ROLE = int(Qt.ItemDataRole.UserRole) + 1


def _reap(worker: Worker) -> None:
    """Block briefly until ``worker``'s underlying thread has actually stopped.

    Called from the ``finished``/``failed`` slot itself (already running on the main thread,
    right after the worker thread emitted its terminal signal and is about to return from
    ``run()``), so this returns almost instantly in practice. Without it, dropping the last
    Python reference to a ``Worker`` can destroy the underlying ``QThread`` object a moment
    before the OS thread has fully wound down — a real race (Qt logs "QThread: Destroyed
    while thread is still running" and can abort the process) that gets exercised hard by the
    gallery's rapid month-switching / lazy thumbnail decode, more than any single-shot Worker
    use elsewhere in the GUI.
    """
    worker.wait(2000)


class _GallerySignals(QObject):
    """Internal signals for the Gallery view — also a clean hook for tests to await on."""

    #: Emitted on the UI thread once the year/month tree has been (re)built.
    tree_loaded = Signal()
    #: Emitted once a node's entries have been loaded into the grid (filter/sort applied).
    entries_loaded = Signal()
    #: Emitted after each batch of visible thumbnails finishes decoding.
    thumbnails_loaded = Signal()


class GalleryView:
    """The Gallery screen. Build it, then read :attr:`widget` to mount it in the shell."""

    def __init__(self, shell: MainWindow, store: SettingsStore) -> None:
        self._shell = shell
        self._store = store
        self.signals = _GallerySignals()

        self._root: Path | None = None
        self._tree: GalleryTree | None = None
        self._tree_worker: Worker | None = None
        self._entries_worker: Worker | None = None
        self._thumb_workers: list[Worker] = []
        self._pending_thumb_paths: set[Path] = set()
        self._entries_generation = 0
        self._all_entries: list[_GridEntry] = []
        self._current_node: GalleryNode | None = None
        self._preview_open = False
        self._preview_row = -1

        stored_thumb_size = store.get_int(SettingsKey.GALLERY_THUMB_SIZE) or _DEFAULT_THUMB_SIZE
        self.thumb_size = min(max(stored_thumb_size, _MIN_THUMB_SIZE), _MAX_THUMB_SIZE)

        Model = _build_model_class()
        GridView = _build_grid_view_class()
        PreviewWidget = _build_preview_widget_class()

        self.model = Model()

        # --- Page 0: tree + grid --------------------------------------------------------
        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(12, 12, 12, 12)
        page_layout.setSpacing(10)

        page_layout.addWidget(
            make_header("Gallery", "Browse your library by year and month. Read-only.")
        )

        root_row = QHBoxLayout()
        self.root_edit = QLineEdit(store.get_str(SettingsKey.LAST_GALLERY_ROOT))
        self.root_edit.setPlaceholderText("Library folder to browse")
        browse_btn = QPushButton("Browse…")
        browse_btn.clicked.connect(self._on_browse)
        load_btn = QPushButton("Load")
        load_btn.clicked.connect(self._on_load)
        root_row.addWidget(QLabel("Folder:"))
        root_row.addWidget(self.root_edit, 1)
        root_row.addWidget(browse_btn)
        root_row.addWidget(load_btn)
        page_layout.addLayout(root_row)

        splitter = QSplitter(Qt.Orientation.Horizontal)

        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setMinimumWidth(200)
        self.tree.setMaximumWidth(320)
        self.tree.currentItemChanged.connect(self._on_tree_selection_changed)
        splitter.addWidget(self.tree)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)

        filter_row = QHBoxLayout()
        self.kind_combo = QComboBox()
        for label, _kind in _KIND_CHOICES:
            self.kind_combo.addItem(label)
        self.kind_combo.currentIndexChanged.connect(self._on_filter_changed)
        filter_row.addWidget(QLabel("Kind:"))
        filter_row.addWidget(self.kind_combo)

        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("Filename contains…")
        self.name_edit.textChanged.connect(self._on_filter_changed)
        filter_row.addWidget(self.name_edit, 1)

        self.sort_combo = QComboBox()
        for label, _value in _SORT_CHOICES:
            self.sort_combo.addItem(label)
        sort_default = store.get_str(SettingsKey.GALLERY_SORT)
        for i, (_label, value) in enumerate(_SORT_CHOICES):
            if value == sort_default:
                self.sort_combo.setCurrentIndex(i)
                break
        self.sort_combo.currentIndexChanged.connect(self._on_sort_changed)
        filter_row.addWidget(QLabel("Sort:"))
        filter_row.addWidget(self.sort_combo)

        filter_row.addWidget(QLabel("Size:"))
        self.size_slider = QSlider(Qt.Orientation.Horizontal)
        self.size_slider.setRange(_MIN_THUMB_SIZE, _MAX_THUMB_SIZE)
        self.size_slider.setValue(self.thumb_size)
        self.size_slider.setMaximumWidth(120)
        self.size_slider.valueChanged.connect(self._on_thumb_size_changed)
        filter_row.addWidget(self.size_slider)

        right_layout.addLayout(filter_row)

        self.list_view = GridView()
        self.list_view.setViewMode(QListView.ViewMode.IconMode)
        self.list_view.setResizeMode(QListView.ResizeMode.Adjust)
        self.list_view.setMovement(QListView.Movement.Static)
        self.list_view.setUniformItemSizes(True)
        self.list_view.setSpacing(8)
        self.list_view.setIconSize(QSize(self.thumb_size, self.thumb_size))
        self.list_view.setModel(self.model)
        self.list_view.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.list_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list_view.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.list_view.activated.connect(self._on_activate)
        self.list_view.customContextMenuRequested.connect(self._on_context_menu)
        self.list_view.zoom_requested.connect(self._on_zoom_requested)
        self.list_view.viewport_changed.connect(self._schedule_thumbnail_load)
        scrollbar = self.list_view.verticalScrollBar()
        if scrollbar is not None:
            scrollbar.valueChanged.connect(self._schedule_thumbnail_load)
        right_layout.addWidget(self.list_view, 1)

        self.status_label = QLabel("Load a library folder to begin.")
        self.status_label.setWordWrap(True)
        right_layout.addWidget(self.status_label)

        splitter.addWidget(right)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 3)
        page_layout.addWidget(splitter, 1)

        # --- Page 1: preview overlay ------------------------------------------------------
        self.preview_widget = PreviewWidget()
        self.preview_widget.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        preview_layout = QVBoxLayout(self.preview_widget)
        preview_layout.setContentsMargins(16, 16, 16, 16)

        preview_top = QHBoxLayout()
        close_btn = QPushButton("< Back (Esc)")
        close_btn.clicked.connect(self._close_preview)
        preview_top.addWidget(close_btn)
        preview_top.addStretch(1)
        preview_layout.addLayout(preview_top)

        self.preview_image = QLabel()
        self.preview_image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_image.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        preview_layout.addWidget(self.preview_image, 1)

        self.preview_exif_label = QLabel("")
        self.preview_exif_label.setWordWrap(True)
        preview_layout.addWidget(self.preview_exif_label)

        preview_actions = QHBoxLayout()
        self.preview_open_btn = QPushButton("Open in default app")
        self.preview_open_btn.clicked.connect(self._on_preview_open_default)
        self.preview_folder_btn = QPushButton("Show in file manager")
        self.preview_folder_btn.clicked.connect(self._on_preview_show_in_folder)
        self.preview_player_btn = QPushButton("Open in system player")
        self.preview_player_btn.clicked.connect(self._on_preview_open_default)
        self.preview_player_btn.setVisible(False)
        preview_actions.addWidget(self.preview_open_btn)
        preview_actions.addWidget(self.preview_folder_btn)
        preview_actions.addWidget(self.preview_player_btn)
        preview_actions.addStretch(1)
        preview_layout.addLayout(preview_actions)

        self.preview_widget.next_requested.connect(self._preview_next)
        self.preview_widget.prev_requested.connect(self._preview_prev)
        self.preview_widget.close_requested.connect(self._close_preview)

        self.stack = QStackedWidget()
        self.stack.addWidget(page)
        self.stack.addWidget(self.preview_widget)
        self.widget = self.stack

        # Parented to the stack (not a bare QTimer()) so it is destroyed — and stops firing —
        # together with the widget tree; otherwise a pending debounce from a view whose
        # widgets have already been torn down (e.g. between tests) fires into dead C++
        # objects.
        self._thumb_timer = QTimer(self.stack)
        self._thumb_timer.setSingleShot(True)
        self._thumb_timer.setInterval(_THUMB_LOAD_DEBOUNCE_MS)
        self._thumb_timer.timeout.connect(self._load_visible_thumbnails)

    # --- Root loading -----------------------------------------------------------------------

    def _on_browse(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self.stack, "Select library folder", self.root_edit.text()
        )
        if chosen:
            self.root_edit.setText(chosen)
            self._on_load()

    def _on_load(self) -> None:
        text = self.root_edit.text().strip()
        if not text:
            logger.warning("Select a library folder to browse first.")
            return
        root = Path(text)
        self._store.set(SettingsKey.LAST_GALLERY_ROOT, text)
        self._root = root
        self.status_label.setText("Loading library tree…")
        self.tree.clear()
        self.model.set_rows([])

        captured: list[GalleryTree] = []

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            captured.append(gallery_core.build_tree(root))
            return OperationResult(processed=1)

        def on_done(_result: object) -> None:
            _reap(worker)
            self._tree_worker = None
            if not captured:
                return
            self._tree = captured[0]
            self._populate_tree()
            self.status_label.setText("Select a year or month to browse.")
            self.signals.tree_loaded.emit()

        def on_failed(message: str) -> None:
            _reap(worker)
            self._tree_worker = None
            self._tree = None
            self.tree.clear()
            self.model.set_rows([])
            if "Library path not found" in message:
                self.status_label.setText(
                    f"Library path not found — the drive may be disconnected: {root}"
                )
            else:
                self.status_label.setText(f"Could not load library: {message}")
                logger.error("Gallery tree build failed: %s", message)
            self.signals.tree_loaded.emit()

        worker = Worker(job, QtProgressReporter())
        self._tree_worker = worker
        worker.finished.connect(on_done)
        worker.failed.connect(on_failed)
        worker.start()

    def _populate_tree(self) -> None:
        assert self._tree is not None
        tree = self._tree
        self.tree.clear()

        all_item = QTreeWidgetItem([f"All photos ({tree.total_count})"])
        all_item.setData(0, _TREE_NODE_ROLE, GalleryNode.all())
        self.tree.addTopLevelItem(all_item)

        for year_summary in tree.years:
            year_item = QTreeWidgetItem([f"{year_summary.year} ({year_summary.count})"])
            year_item.setData(0, _TREE_NODE_ROLE, GalleryNode.for_year(year_summary.year))
            for month_summary in year_summary.months:
                name = calendar.month_name[month_summary.month]
                month_item = QTreeWidgetItem([f"{name} ({month_summary.count})"])
                month_item.setData(
                    0,
                    _TREE_NODE_ROLE,
                    GalleryNode.for_month(year_summary.year, month_summary.month),
                )
                year_item.addChild(month_item)
            self.tree.addTopLevelItem(year_item)

        unorganized_item = QTreeWidgetItem([f"Unorganized ({tree.unorganized_count})"])
        unorganized_item.setData(0, _TREE_NODE_ROLE, GalleryNode.unorganized())
        self.tree.addTopLevelItem(unorganized_item)

        self.tree.setCurrentItem(all_item)

    def _on_tree_selection_changed(
        self, current: QTreeWidgetItem | None, _previous: QTreeWidgetItem | None
    ) -> None:
        if current is None:
            return
        node = current.data(0, _TREE_NODE_ROLE)
        if not isinstance(node, GalleryNode):
            return
        self._load_node(node)

    # --- Loading a node's entries -----------------------------------------------------------

    def _load_node(self, node: GalleryNode) -> None:
        root = self._root
        if root is None:
            return
        if self._entries_worker is not None:
            self._entries_worker.cancel()
        self._entries_generation += 1
        generation = self._entries_generation
        self._current_node = node
        self._pending_thumb_paths.clear()
        self.status_label.setText("Loading…")

        captured: list[list[GalleryEntry]] = []

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            found = gallery_core.build_entries(root, node, is_cancelled=cancel.is_cancelled)
            captured.append(found)
            return OperationResult(processed=len(found))

        def on_done(_result: object) -> None:
            _reap(worker)
            self._entries_worker = None
            if generation != self._entries_generation or not captured:
                return
            self._all_entries = [_GridEntry(e) for e in captured[0]]
            self._apply_filter_and_sort()

        def on_failed(message: str) -> None:
            _reap(worker)
            self._entries_worker = None
            if generation != self._entries_generation:
                return
            self._all_entries = []
            self.model.set_rows([])
            if "Library path not found" in message:
                self.status_label.setText(
                    f"Library path not found — the drive may be disconnected: {root}"
                )
            else:
                self.status_label.setText(f"Could not load: {message}")
                logger.error("Gallery entries build failed: %s", message)

        worker = Worker(job, QtProgressReporter())
        self._entries_worker = worker
        worker.finished.connect(on_done)
        worker.failed.connect(on_failed)
        worker.start()

    # --- Filter / sort ------------------------------------------------------------------------

    def _on_filter_changed(self, *_args: object) -> None:
        self._apply_filter_and_sort()

    def _on_sort_changed(self, _index: int) -> None:
        _label, value = _SORT_CHOICES[self.sort_combo.currentIndex()]
        self._store.set(SettingsKey.GALLERY_SORT, value)
        self._apply_filter_and_sort()

    def _apply_filter_and_sort(self) -> None:
        _label, kind = _KIND_CHOICES[self.kind_combo.currentIndex()]
        name_contains = self.name_edit.text()
        entries = [g.entry for g in self._all_entries]
        filtered = gallery_core.filter_entries(entries, kind=kind, name_contains=name_contains)
        _sort_label, sort_by = _SORT_CHOICES[self.sort_combo.currentIndex()]
        filtered = gallery_core.sort_entries(filtered, sort_by)  # type: ignore[arg-type]

        by_path = {g.entry.path: g for g in self._all_entries}
        rows = [by_path[e.path] for e in filtered]
        self.model.set_rows(rows)
        total = len(self._all_entries)
        shown = len(rows)
        if total == 0:
            self.status_label.setText("No files here.")
        elif shown == total:
            self.status_label.setText(f"{total} file(s).")
        else:
            self.status_label.setText(f"{shown} of {total} file(s) match the filter.")
        self._schedule_thumbnail_load()
        self.signals.entries_loaded.emit()

    # --- Thumbnail size / zoom ------------------------------------------------------------------

    def _on_thumb_size_changed(self, value: int) -> None:
        self.thumb_size = value
        self.list_view.setIconSize(QSize(value, value))
        self._store.set(SettingsKey.GALLERY_THUMB_SIZE, value)
        self._schedule_thumbnail_load()

    def _on_zoom_requested(self, delta: int) -> None:
        new_value = min(max(self.size_slider.value() + delta, _MIN_THUMB_SIZE), _MAX_THUMB_SIZE)
        self.size_slider.setValue(new_value)

    # --- Lazy thumbnail decode ------------------------------------------------------------------

    def _schedule_thumbnail_load(self, *_args: object) -> None:
        self._thumb_timer.start()

    def _visible_row_range(self) -> tuple[int, int] | None:
        count = self.model.rowCount()
        if count == 0:
            return None
        viewport = self.list_view.viewport()
        if viewport is None or viewport.width() <= 0 or viewport.height() <= 0:
            return 0, count - 1
        # Sample at the horizontal center, not the left edge: IconMode leaves a small margin
        # before the first column, so x=0 can miss every item and make this always fall back
        # to "the whole grid" — silently defeating virtualization.
        sample_x = viewport.width() // 2
        top = self.list_view.indexAt(QPoint(sample_x, 0))
        bottom = self.list_view.indexAt(QPoint(sample_x, viewport.height() - 1))
        first = top.row() if top.isValid() else 0
        last = bottom.row() if bottom.isValid() else count - 1
        if last < first:
            last = count - 1
        span = max(last - first + 1, 1)
        first = max(0, first - span)
        last = min(count - 1, last + span)
        return first, last

    def _load_visible_thumbnails(self) -> None:
        root = self._root
        if root is None:
            return
        rng = self._visible_row_range()
        if rng is None:
            return
        first, last = rng
        pending_paths: list[Path] = []
        for row in range(first, last + 1):
            grid_entry = self.model.entry_at(row)
            if grid_entry is None or grid_entry.icon is not None:
                continue
            path = grid_entry.entry.path
            if path in self._pending_thumb_paths:
                continue
            pending_paths.append(path)
            self._pending_thumb_paths.add(path)
        if not pending_paths:
            return

        generation = self._entries_generation
        size = (thumbnails.THUMB_SIZE[0], thumbnails.THUMB_SIZE[1])
        captured: dict[Path, thumbnails.Thumbnail] = {}

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            for path in pending_paths:
                if cancel.is_cancelled():
                    break
                captured[path] = thumbnails.get_thumbnail(root, path, size=size)
            return OperationResult(processed=len(captured))

        def on_done(_result: object) -> None:
            _reap(worker)
            if worker in self._thumb_workers:
                self._thumb_workers.remove(worker)
            for path in pending_paths:
                self._pending_thumb_paths.discard(path)
            if generation != self._entries_generation:
                return
            for row, grid_entry in enumerate(self.model.rows()):
                if grid_entry.icon is not None:
                    continue
                thumb = captured.get(grid_entry.entry.path)
                if thumb is not None:
                    self.model.set_icon(row, QIcon(str(thumb.path)))
            self.signals.thumbnails_loaded.emit()

        def on_failed(message: str) -> None:
            _reap(worker)
            if worker in self._thumb_workers:
                self._thumb_workers.remove(worker)
            for path in pending_paths:
                self._pending_thumb_paths.discard(path)
            logger.warning("Thumbnail decode failed: %s", message)
            self.signals.thumbnails_loaded.emit()

        worker = Worker(job, QtProgressReporter())
        self._thumb_workers.append(worker)
        worker.finished.connect(on_done)
        worker.failed.connect(on_failed)
        worker.start()

    # --- Grid interactions --------------------------------------------------------------------

    def _on_activate(self, index: QModelIndex) -> None:
        if index.isValid():
            self._open_preview(index.row())

    def _on_context_menu(self, pos: QPoint) -> None:
        index = self.list_view.indexAt(pos)
        if not index.isValid():
            return
        grid_entry = self.model.entry_at(index.row())
        if grid_entry is None:
            return
        menu = QMenu(self.list_view)
        open_action = menu.addAction("Open in default app")
        folder_action = menu.addAction("Show in file manager")
        viewport = self.list_view.viewport()
        global_pos = viewport.mapToGlobal(pos) if viewport is not None else pos
        chosen = menu.exec(global_pos)
        if chosen == open_action:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(grid_entry.entry.path)))
        elif chosen == folder_action:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(grid_entry.entry.path.parent)))

    # --- Preview overlay -----------------------------------------------------------------------

    def _open_preview(self, row: int) -> None:
        if self.model.entry_at(row) is None:
            return
        self._preview_row = row
        self._preview_open = True
        self.stack.setCurrentIndex(1)
        self.preview_widget.setFocus()
        self._show_preview_at(row)

    def _close_preview(self) -> None:
        self._preview_open = False
        self.stack.setCurrentIndex(0)
        self.list_view.setFocus()

    def _preview_next(self) -> None:
        count = self.model.rowCount()
        if count == 0:
            return
        self._preview_row = min(self._preview_row + 1, count - 1)
        self._show_preview_at(self._preview_row)

    def _preview_prev(self) -> None:
        if self.model.rowCount() == 0:
            return
        self._preview_row = max(self._preview_row - 1, 0)
        self._show_preview_at(self._preview_row)

    def _show_preview_at(self, row: int) -> None:
        grid_entry = self.model.entry_at(row)
        root = self._root
        if grid_entry is None or root is None:
            return
        entry = grid_entry.entry
        is_video = entry.kind is MediaKind.VIDEO
        self.preview_player_btn.setVisible(is_video)
        self.preview_open_btn.setVisible(not is_video)

        low = " (low confidence)" if entry.date_source in ("filesystem", "now") else ""
        taken_text = entry.taken.strftime("%Y-%m-%d %H:%M:%S") + low if entry.taken else "unknown"
        camera = _camera_model(entry.path) if not is_video else None
        dims = _dimensions(entry.path)
        dims_text = f"{dims[0]}x{dims[1]}" if dims else "unknown"
        parts = [
            entry.path.name,
            f"Taken: {taken_text}",
            f"Dimensions: {dims_text}",
            f"Size: {humanize.naturalsize(entry.size)}",
        ]
        if camera:
            parts.insert(2, f"Camera: {camera}")
        self.preview_exif_label.setText("  |  ".join(parts))

        if is_video:
            self.preview_image.setText("Video — use 'Open in system player' below.")
            self.preview_image.setPixmap(QIcon().pixmap(QSize(1, 1)))
            return

        captured: list[thumbnails.Thumbnail] = []

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            captured.append(thumbnails.get_preview(root, entry.path))
            return OperationResult(processed=1)

        def on_done(_result: object) -> None:
            _reap(worker)
            if worker in self._thumb_workers:
                self._thumb_workers.remove(worker)
            if self._preview_row != row or not self._preview_open or not captured:
                return
            self._set_preview_pixmap(captured[0].path)

        def on_failed(message: str) -> None:
            _reap(worker)
            if worker in self._thumb_workers:
                self._thumb_workers.remove(worker)
            logger.warning("Preview decode failed for %s: %s", entry.path, message)

        worker = Worker(job, QtProgressReporter())
        self._thumb_workers.append(worker)
        worker.finished.connect(on_done)
        worker.failed.connect(on_failed)
        worker.start()

    def _set_preview_pixmap(self, path: Path) -> None:
        from PySide6.QtGui import QPixmap

        pixmap = QPixmap(str(path))
        if pixmap.isNull():
            self.preview_image.setText("Could not load preview.")
            return
        label_size = self.preview_image.size()
        if label_size.width() > 0 and label_size.height() > 0:
            pixmap = pixmap.scaled(
                label_size,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        self.preview_image.setPixmap(pixmap)

    def _current_preview_path(self) -> Path | None:
        grid_entry = self.model.entry_at(self._preview_row)
        return grid_entry.entry.path if grid_entry is not None else None

    def _on_preview_open_default(self) -> None:
        path = self._current_preview_path()
        if path is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _on_preview_show_in_folder(self) -> None:
        path = self._current_preview_path()
        if path is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))
