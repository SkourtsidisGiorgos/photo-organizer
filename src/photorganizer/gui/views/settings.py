"""Settings view — persist user preferences and defaults (prompt 10).

This module owns two things:

* :class:`SettingsStore` — a tiny JSON-backed preferences store written to a
  platform-appropriate per-user config directory. It is the read/write API the other views
  use to remember last-used directories and default options across restarts. It is plain
  Python (no Qt) so it is trivially unit-testable and importable headless.
* :class:`SettingsView` — the Settings screen. It edits the persisted defaults and exposes a
  log-level selector that calls :func:`photorganizer.logging_setup.set_level` live.

The store deliberately keeps a flat, JSON-serialisable shape: scalar values keyed by stable
string keys (see :class:`SettingsKey`). Unknown keys round-trip untouched, so a newer build's
keys survive an older build reading/writing the same file.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, TypeVar

import humanize

from photorganizer import desktop, logging_setup
from photorganizer.core import library, templates, thumbnails, trash
from photorganizer.core.thumbnails import EvictionReport
from photorganizer.core.trash import TrashOperationSummary, UndoReport
from photorganizer.models import MediaKind, OperationResult

_T = TypeVar("_T")

#: Sample date/kind used to render a live example of the organize folder template.
_TEMPLATE_EXAMPLE_DATE = datetime(2023, 7, 4, 10, 30, 0)

if TYPE_CHECKING:
    from PySide6.QtWidgets import QLineEdit

    from photorganizer.gui.app import MainWindow

logger = logging.getLogger(__name__)


class SettingsKey:
    """Stable string keys used in the persisted settings file."""

    LAST_ORGANIZE_SOURCE: Final = "last_organize_source"
    LAST_ORGANIZE_DEST: Final = "last_organize_dest"
    LAST_CLEAN_DIR: Final = "last_clean_dir"
    LAST_CONVERT_SOURCE: Final = "last_convert_source"
    LAST_CONVERT_DEST: Final = "last_convert_dest"
    LAST_SYNC_ROOT_A: Final = "last_sync_root_a"
    LAST_SYNC_ROOT_B: Final = "last_sync_root_b"
    SYNC_MODE: Final = "sync_mode"
    LAST_IMPORT_SOURCE: Final = "last_import_source"
    LAST_IMPORT_LIBRARY: Final = "last_import_library"
    RECENT_IMPORT_SOURCES: Final = "recent_import_sources"
    IMPORT_DUPLICATE_POLICY: Final = "import_duplicate_policy"
    DUPLICATE_POLICY: Final = "duplicate_policy"
    DUPLICATE_BULK_STRATEGY: Final = "duplicate_bulk_strategy"
    ORGANIZE_TEMPLATE: Final = "organize_template"
    PAIR_COMPANIONS: Final = "pair_companions"
    PHONE_KEEP_DAYS: Final = "phone_keep_days"
    #: Groups to import with a backup, or ``None`` until the user has chosen.
    BACKUP_PHONE_GROUPS: Final = "backup_phone_groups"
    BACKUP_FREE_SPACE: Final = "backup_free_space"
    #: What was last seen on the two drives, for reminders while they aren't connected.
    KNOWN_DRIVES: Final = "known_drives"
    BLUR_THRESHOLD: Final = "blur_threshold"
    SMALL_DIMENSION: Final = "small_dimension"
    QUALITY: Final = "quality"
    LOG_LEVEL: Final = "log_level"
    THEME: Final = "theme"
    LAST_TRASH_ROOT: Final = "last_trash_root"
    TRASH_RETENTION_DAYS: Final = "trash_retention_days"
    LAST_DASHBOARD_ROOT: Final = "last_dashboard_root"
    LAST_GALLERY_ROOT: Final = "last_gallery_root"
    GALLERY_THUMB_SIZE: Final = "gallery_thumb_size"
    GALLERY_SORT: Final = "gallery_sort"
    GALLERY_CACHE_MAX_MB: Final = "gallery_cache_max_mb"
    GALLERY_OTHER_ROOT: Final = "gallery_other_root"
    GALLERY_DELETE_ON_BOTH: Final = "gallery_delete_on_both"
    WINDOW_GEOMETRY: Final = "window_geometry"
    SHOW_LOG: Final = "show_log"


_DEFAULTS: dict[str, Any] = {
    SettingsKey.LAST_ORGANIZE_SOURCE: "",
    SettingsKey.LAST_ORGANIZE_DEST: "",
    SettingsKey.LAST_CLEAN_DIR: "",
    SettingsKey.LAST_CONVERT_SOURCE: "",
    SettingsKey.LAST_CONVERT_DEST: "",
    SettingsKey.LAST_SYNC_ROOT_A: "",
    SettingsKey.LAST_SYNC_ROOT_B: "",
    SettingsKey.SYNC_MODE: "additive",
    SettingsKey.LAST_IMPORT_SOURCE: "",
    SettingsKey.LAST_IMPORT_LIBRARY: "",
    SettingsKey.RECENT_IMPORT_SOURCES: [],
    SettingsKey.IMPORT_DUPLICATE_POLICY: "rename",
    SettingsKey.DUPLICATE_POLICY: "skip",
    SettingsKey.DUPLICATE_BULK_STRATEGY: "suggested",
    SettingsKey.ORGANIZE_TEMPLATE: templates.DEFAULT_TEMPLATE,
    SettingsKey.PAIR_COMPANIONS: True,
    SettingsKey.PHONE_KEEP_DAYS: 30,
    SettingsKey.BACKUP_PHONE_GROUPS: None,
    SettingsKey.BACKUP_FREE_SPACE: True,
    SettingsKey.KNOWN_DRIVES: [],
    SettingsKey.BLUR_THRESHOLD: 100.0,
    SettingsKey.SMALL_DIMENSION: 400,
    SettingsKey.QUALITY: 95,
    SettingsKey.LOG_LEVEL: "Info",
    SettingsKey.THEME: "Light",
    SettingsKey.LAST_TRASH_ROOT: "",
    SettingsKey.TRASH_RETENTION_DAYS: 30,
    SettingsKey.LAST_DASHBOARD_ROOT: "",
    SettingsKey.LAST_GALLERY_ROOT: "",
    SettingsKey.GALLERY_THUMB_SIZE: 160,
    SettingsKey.GALLERY_SORT: "taken",
    SettingsKey.GALLERY_CACHE_MAX_MB: thumbnails.DEFAULT_MAX_CACHE_BYTES // (1024 * 1024),
    SettingsKey.GALLERY_OTHER_ROOT: "",
    SettingsKey.GALLERY_DELETE_ON_BOTH: True,
    SettingsKey.WINDOW_GEOMETRY: "",
    SettingsKey.SHOW_LOG: False,
}

#: Log-level names offered by the Settings selector, mapped to ``logging`` levels.
LOG_LEVELS: tuple[tuple[str, int], ...] = (
    ("Debug", logging.DEBUG),
    ("Info", logging.INFO),
    ("Warning", logging.WARNING),
    ("Error", logging.ERROR),
)

THEMES: tuple[str, ...] = ("Light", "Dark")


def default_config_path() -> Path:
    """Resolve the path of the JSON settings file.

    Honors ``PHOTORGANIZER_CONFIG_DIR`` if set (used by tests to stay hermetic), otherwise a
    per-user config directory: ``%APPDATA%`` on Windows, ``$XDG_CONFIG_HOME`` or
    ``~/.config`` elsewhere.
    """
    env = os.environ.get("PHOTORGANIZER_CONFIG_DIR")
    if env:
        base = Path(env)
    elif os.name == "nt":
        base = Path(os.environ.get("APPDATA") or Path.home()) / "photorganizer"
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        base = (Path(xdg) if xdg else Path.home() / ".config") / "photorganizer"
    return base / "settings.json"


class SettingsStore:
    """JSON-backed preferences store; the read/write API shared by every view.

    Reads are served from an in-memory dict loaded on construction; writes update memory and
    persist the whole file. Defaults fill in any missing keys so callers always get a value.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_config_path()
        self._data: dict[str, Any] = self._load()
        self._unsaved: dict[str, Any] = {}

    def _load(self) -> dict[str, Any]:
        data = dict(_DEFAULTS)
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return data
        except (OSError, ValueError) as exc:
            logger.warning("Could not read settings %s: %s; using defaults", self.path, exc)
            return data
        if isinstance(raw, dict):
            data.update(raw)
        return data

    def get(self, key: str, default: Any = None) -> Any:
        """Return the stored value for ``key`` (falling back to its built-in default)."""
        if key in self._data:
            return self._data[key]
        return _DEFAULTS.get(key, default)

    def get_str(self, key: str) -> str:
        return str(self.get(key, ""))

    def get_int(self, key: str) -> int:
        return int(self.get(key, 0))

    def get_float(self, key: str) -> float:
        return float(self.get(key, 0.0))

    def get_bool(self, key: str) -> bool:
        return bool(self.get(key, False))

    def get_list(self, key: str) -> list[str]:
        value = self.get(key, [])
        return [str(v) for v in value] if isinstance(value, list) else []

    def library(self, key: str) -> str:
        """The folder saved for ``key``, or else the library on drive A.

        A page that was never used, or whose folder is gone because the drive has another name now,
        then starts with the right folder.
        """
        saved, main = self.get_str(key), self.get_str(SettingsKey.LAST_SYNC_ROOT_A)
        if saved and (Path(saved).is_dir() or not Path(main).is_dir()):
            return saved
        return main

    def synced_partner(self, root: str) -> str:
        """The folder on the other drive that ``root`` was last synced with, or ``""``."""
        a, b = (
            self.get_str(SettingsKey.LAST_SYNC_ROOT_A),
            self.get_str(SettingsKey.LAST_SYNC_ROOT_B),
        )
        if not (a and b and root) or Path(a) == Path(b):
            return ""
        # As paths: a slash at the end makes no difference.
        return {Path(a): b, Path(b): a}.get(library.home_of(Path(root)), "")

    def set(self, key: str, value: Any) -> None:
        """Set ``key`` to ``value`` and persist immediately."""
        self.update({key: value})

    def update(self, values: dict[str, Any]) -> None:
        """Set several keys at once and persist once.

        What another window of the app saved in the meantime is kept.
        """
        self._unsaved.update(values)
        self._data |= self._saved_elsewhere() | self._unsaved
        self._save()

    def _saved_elsewhere(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def _save(self) -> None:
        # Under another name first: a crash halfway would cost all settings.
        path = self.path.resolve()  # it can be a link to a file that is kept elsewhere
        new = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with new.open("w", encoding="utf-8") as file:
                json.dump(self._data, file, indent=2, sort_keys=True)
                file.flush()
                os.fsync(file.fileno())
            new.replace(path)
            self._unsaved.clear()
        except OSError as exc:
            logger.warning("Could not write settings %s: %s", self.path, exc)
            with contextlib.suppress(OSError):
                new.unlink(missing_ok=True)


def follow_library(
    shell: MainWindow, section: str, edit: QLineEdit, find: Callable[[], str]
) -> None:
    """Fill ``edit`` with the folder that ``find`` knows, now and when ``section`` is opened.

    A folder that is there stays: only an empty field, or a folder that is gone, is replaced.
    """

    def update() -> None:
        now, found = edit.text().strip(), find()
        if found and found != now and not (now and Path(now).is_dir()):
            edit.setText(found)

    update()
    shell.when_shown(section, update)


class SettingsView:
    """The Settings screen. Build it, then read :attr:`widget` to mount it in the shell."""

    def __init__(self, shell: MainWindow, store: SettingsStore) -> None:
        from PySide6.QtWidgets import (
            QAbstractItemView,
            QCheckBox,
            QComboBox,
            QDoubleSpinBox,
            QFormLayout,
            QGroupBox,
            QHBoxLayout,
            QLabel,
            QLineEdit,
            QPushButton,
            QSpinBox,
            QTableWidget,
            QVBoxLayout,
            QWidget,
        )

        from photorganizer.gui.widgets import (
            fit_columns,
            make_header,
            mark_variant,
            polish_table,
            say_when_empty,
        )

        self._shell = shell
        self._store = store
        # Only the answer to the latest request is shown.
        self._trash_request = 0
        self._cache_request = 0

        self.widget = QWidget()
        root = QVBoxLayout(self.widget)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)

        root.addWidget(
            make_header(
                "Settings",
                "What the other pages start with. Press Save at the end of the page to keep your "
                "changes. Theme and log level change right away.",
            )
        )

        defaults_box = QGroupBox("Defaults")
        form = QFormLayout(defaults_box)

        self.duplicate_combo = QComboBox()
        for value in ("skip", "rename", "replace"):
            self.duplicate_combo.addItem(value.capitalize(), value)
        self._select_data(self.duplicate_combo, store.get_str(SettingsKey.DUPLICATE_POLICY))
        form.addRow("If a file exists already:", self.duplicate_combo)

        self.blur_spin = QDoubleSpinBox()
        self.blur_spin.setRange(0.0, 100000.0)
        self.blur_spin.setValue(store.get_float(SettingsKey.BLUR_THRESHOLD))
        form.addRow("Blurry below a sharpness of:", self.blur_spin)

        self.small_spin = QSpinBox()
        self.small_spin.setRange(1, 100000)
        self.small_spin.setSuffix(" pixels")
        self.small_spin.setValue(store.get_int(SettingsKey.SMALL_DIMENSION))
        form.addRow("Small images are up to:", self.small_spin)

        self.quality_spin = QSpinBox()
        self.quality_spin.setRange(1, 100)
        self.quality_spin.setValue(store.get_int(SettingsKey.QUALITY))
        form.addRow("JPG quality of converted photos:", self.quality_spin)

        root.addWidget(defaults_box)

        organize_box = QGroupBox("Organize")
        organize_form = QFormLayout(organize_box)

        self.template_edit = QLineEdit(store.get_str(SettingsKey.ORGANIZE_TEMPLATE))
        self.template_edit.setPlaceholderText(templates.DEFAULT_TEMPLATE)
        self.template_edit.textChanged.connect(self._on_template_changed)
        organize_form.addRow("Folder template:", self.template_edit)

        self.template_example_label = QLabel("")
        self.template_example_label.setWordWrap(True)
        organize_form.addRow("Example:", self.template_example_label)
        self._on_template_changed()

        self.pair_companions_check = QCheckBox("Keep RAW+JPG, Live Photos, and sidecars together")
        self.pair_companions_check.setToolTip(
            "Group same-basename companions (RAW+JPG, HEIC/JPG+.mov, .xmp/.aae sidecars) so "
            "they file into the same folder and rename together on collision."
        )
        self.pair_companions_check.setChecked(store.get_bool(SettingsKey.PAIR_COMPANIONS))
        organize_form.addRow(self.pair_companions_check)

        root.addWidget(organize_box)

        appearance_box = QGroupBox("Appearance && logging")
        app_form = QFormLayout(appearance_box)

        self.theme_combo = QComboBox()
        self.theme_combo.addItems(list(THEMES))
        self.theme_combo.setCurrentText(store.get_str(SettingsKey.THEME))
        self.theme_combo.currentIndexChanged.connect(self._on_theme_changed)
        app_form.addRow("Theme:", self.theme_combo)

        self.log_level_combo = QComboBox()
        for level_name, level_value in LOG_LEVELS:
            self.log_level_combo.addItem(level_name, level_value)
        self.log_level_combo.setCurrentText(store.get_str(SettingsKey.LOG_LEVEL))
        # Apply the persisted level immediately and live on every change.
        self._apply_log_level()
        self.log_level_combo.currentIndexChanged.connect(self._on_log_level_changed)
        app_form.addRow("Log level:", self.log_level_combo)

        menu_row = QHBoxLayout()
        self.menu_btn = QPushButton("Add to the applications menu")
        self.menu_btn.setToolTip("Open the app with an icon, without a terminal")
        self.menu_btn.clicked.connect(self._on_add_to_menu)
        self.menu_label = QLabel("")
        self.menu_label.setWordWrap(True)
        menu_row.addWidget(self.menu_btn)
        menu_row.addWidget(self.menu_label, 1)
        if sys.platform.startswith("linux"):
            app_form.addRow("Icon:", menu_row)

        root.addWidget(appearance_box)

        trash_box = QGroupBox("Trash")
        trash_layout = QVBoxLayout(trash_box)

        trash_root_row = QHBoxLayout()
        self.trash_root_edit = QLineEdit(store.get_str(SettingsKey.LAST_TRASH_ROOT))
        self.trash_root_edit.setPlaceholderText("Choose a library folder to see its trash")
        trash_browse = QPushButton("Browse…")
        trash_browse.clicked.connect(self._on_trash_browse)
        trash_refresh = QPushButton("Refresh")
        trash_refresh.clicked.connect(self._refresh_trash)
        trash_root_row.addWidget(QLabel("Folder:"))
        trash_root_row.addWidget(self.trash_root_edit, 1)
        trash_root_row.addWidget(trash_browse)
        trash_root_row.addWidget(trash_refresh)
        trash_layout.addLayout(trash_root_row)

        trash_form = QFormLayout()
        self.trash_retention_spin = QSpinBox()
        self.trash_retention_spin.setRange(1, 3650)
        self.trash_retention_spin.setSuffix(" day(s)")
        self.trash_retention_spin.setValue(store.get_int(SettingsKey.TRASH_RETENTION_DAYS))
        trash_form.addRow("Keep trash for:", self.trash_retention_spin)
        trash_note = QLabel(
            "Each time the app starts, it deletes older trash in the folder above for good. "
            "Without a folder it deletes nothing by itself."
        )
        trash_note.setObjectName("viewSubtitle")
        trash_note.setWordWrap(True)
        trash_form.addRow(trash_note)
        trash_layout.addLayout(trash_form)

        self.trash_table = QTableWidget(0, 6)
        self.trash_table.setHorizontalHeaderLabels(
            ["Operation", "Kind", "When", "Files", "Size", ""]
        )
        self.trash_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.trash_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        polish_table(self.trash_table)
        fit_columns(self.trash_table, 0)
        self.trash_table.setMinimumHeight(180)
        say_when_empty(self.trash_table, "No trash to show.")
        trash_layout.addWidget(self.trash_table)

        self.trash_size_label = QLabel("")
        trash_layout.addWidget(self.trash_size_label)

        root.addWidget(trash_box)

        cache_box = QGroupBox("Small pictures for the Gallery")
        cache_layout = QVBoxLayout(cache_box)

        cache_root_row = QHBoxLayout()
        self.cache_root_edit = QLineEdit(store.get_str(SettingsKey.LAST_GALLERY_ROOT))
        self.cache_root_edit.setPlaceholderText("Your library folder")
        find = functools.partial(store.library, SettingsKey.LAST_GALLERY_ROOT)
        follow_library(shell, "Settings", self.cache_root_edit, find)
        cache_browse = QPushButton("Browse…")
        cache_browse.clicked.connect(self._on_cache_browse)
        cache_refresh = QPushButton("Refresh")
        cache_refresh.clicked.connect(self._refresh_cache_size)
        cache_root_row.addWidget(QLabel("Folder:"))
        cache_root_row.addWidget(self.cache_root_edit, 1)
        cache_root_row.addWidget(cache_browse)
        cache_root_row.addWidget(cache_refresh)
        cache_layout.addLayout(cache_root_row)

        cache_form = QFormLayout()
        self.cache_max_spin = QSpinBox()
        self.cache_max_spin.setRange(16, 1_000_000)
        self.cache_max_spin.setSuffix(" MB")
        self.cache_max_spin.setValue(store.get_int(SettingsKey.GALLERY_CACHE_MAX_MB))
        cache_form.addRow("Use at most:", self.cache_max_spin)
        cache_layout.addLayout(cache_form)

        self.cache_size_label = QLabel("")
        cache_layout.addWidget(self.cache_size_label)

        evict_row = QHBoxLayout()
        evict_btn = QPushButton("Delete what is over the limit now")
        evict_btn.clicked.connect(self._on_evict_cache)
        evict_row.addWidget(evict_btn)
        evict_row.addStretch(1)
        cache_layout.addLayout(evict_row)

        root.addWidget(cache_box)

        self.save_btn = QPushButton("Save")
        mark_variant(self.save_btn, "primary")
        self.save_btn.clicked.connect(self._on_save)
        save_row = QHBoxLayout()
        save_row.addWidget(self.save_btn)
        save_row.addStretch(1)
        root.addLayout(save_row)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)
        root.addStretch(1)
        self.refresh()

    # --- helpers --------------------------------------------------------------------------

    @staticmethod
    def _select_data(combo: object, data: str) -> None:
        from PySide6.QtWidgets import QComboBox

        assert isinstance(combo, QComboBox)
        index = combo.findData(data)
        if index >= 0:
            combo.setCurrentIndex(index)

    def _on_trash_browse(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        chosen = QFileDialog.getExistingDirectory(
            self.widget, "Select library folder", self.trash_root_edit.text()
        )
        if chosen:
            self.trash_root_edit.setText(chosen)
            self._store.set(SettingsKey.LAST_TRASH_ROOT, chosen)
            self._refresh_trash()

    def _trash_root(self) -> Path | None:
        text = self.trash_root_edit.text().strip()
        if not text:
            return None
        path = Path(text)
        return path if path.is_dir() else None

    def refresh(self) -> None:
        """Read the trash and the thumbnail cache size again."""
        self._refresh_trash()
        self._refresh_cache_size()

    def _in_background(
        self, job: Callable[[], _T], on_done: Callable[[_T], None], *, quiet: bool = True
    ) -> None:
        """Run ``job`` off the UI thread: these folders are on external drives.

        ``quiet`` jobs only look something up, so closing the window doesn't ask about them.
        """
        from photorganizer.gui.workers import CancelToken, QtProgressReporter, Worker

        captured: list[_T] = []

        def run(_reporter: QtProgressReporter, _cancel: CancelToken) -> OperationResult:
            captured.append(job())
            return OperationResult()

        worker = Worker(run, QtProgressReporter(), background=quiet)
        worker.deliver_to(self.widget, lambda _result: on_done(captured[0]), self._on_failed)
        worker.start()

    def _on_failed(self, message: str) -> None:
        logger.error("Settings: %s", message)
        self.trash_table.setEnabled(True)
        self.status_label.setText(f"⚠ {message}")

    def _refresh_trash(self) -> None:
        root = self._trash_root()
        self._trash_request += 1
        request = self._trash_request
        self.trash_table.setRowCount(0)
        if root is None:
            self.trash_size_label.setText("Select a folder to see its trash.")
            return
        self.trash_size_label.setText("Reading the trash…")

        def show(found: tuple[list[TrashOperationSummary], int]) -> None:
            if request == self._trash_request:  # else another folder was chosen meanwhile
                self._show_trash(root, *found)

        self._in_background(lambda: (trash.list_operations(root), trash.trash_size(root)), show)

    def _show_trash(self, root: Path, operations: list[TrashOperationSummary], size: int) -> None:
        from PySide6.QtWidgets import QPushButton, QTableWidgetItem

        self.trash_table.setRowCount(len(operations))
        for row, op in enumerate(operations):
            values = [
                op.operation_id,
                op.kind,
                op.created_at.astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                str(op.file_count),
                humanize.naturalsize(op.total_bytes),
            ]
            for col, text in enumerate(values):
                self.trash_table.setItem(row, col, QTableWidgetItem(text))
            restore_btn = QPushButton("Restore")
            restore_btn.clicked.connect(
                lambda _checked=False, op_id=op.operation_id: self._on_restore(root, op_id)
            )
            self.trash_table.setCellWidget(row, 5, restore_btn)

        self.trash_size_label.setText(f"Trash size: {humanize.naturalsize(size)}")

    def _on_restore(self, root: Path, operation_id: str) -> None:
        def show(report: UndoReport) -> None:
            logger.info(
                "Restored trash operation %s: %d restored, %d renamed, %d failed.",
                operation_id,
                report.restored,
                report.renamed,
                report.failed,
            )
            self.status_label.setText(
                f"Restored {report.restored} file(s) from {operation_id} "
                f"({report.renamed} renamed, {report.failed} failed)."
            )
            self.trash_table.setEnabled(True)
            self._refresh_trash()

        self.trash_table.setEnabled(False)
        self.status_label.setText(f"Restoring {operation_id}…")
        self._in_background(lambda: trash.undo(root, operation_id), show, quiet=False)

    def _on_cache_browse(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        chosen = QFileDialog.getExistingDirectory(
            self.widget, "Select library folder", self.cache_root_edit.text()
        )
        if chosen:
            self.cache_root_edit.setText(chosen)
            self._store.set(SettingsKey.LAST_GALLERY_ROOT, chosen)
            self._refresh_cache_size()

    def _cache_root(self) -> Path | None:
        text = self.cache_root_edit.text().strip()
        if not text:
            return None
        path = Path(text)
        return path if path.is_dir() else None

    def _refresh_cache_size(self) -> None:
        root = self._cache_root()
        if root is None:
            self.cache_size_label.setText(
                "Choose a folder to see how much space its small pictures take."
            )
            return
        self._cache_request += 1
        request = self._cache_request

        def show(size: int) -> None:
            if request == self._cache_request:
                self.cache_size_label.setText(f"They take {humanize.naturalsize(size)} now.")

        self._in_background(lambda: thumbnails.cache_size(root), show)

    def _on_evict_cache(self) -> None:
        root = self._cache_root()
        if root is None:
            logger.warning("Select a folder to evict its thumbnail cache first.")
            return
        max_bytes = self.cache_max_spin.value() * 1024 * 1024
        self._store.set(SettingsKey.GALLERY_CACHE_MAX_MB, self.cache_max_spin.value())

        def show(report: EvictionReport) -> None:
            logger.info(
                "Thumbnail cache eviction under %s: removed %d file(s), freed %d bytes "
                "(scanned %d file(s), %d bytes).",
                root,
                report.evicted_files,
                report.evicted_bytes,
                report.scanned_files,
                report.scanned_bytes,
            )
            self.status_label.setText(
                f"Deleted {report.evicted_files:,} small picture(s), "
                f"{humanize.naturalsize(report.evicted_bytes)} freed."
            )
            self._refresh_cache_size()

        self._in_background(lambda: thumbnails.evict_lru(root, max_bytes=max_bytes), show)

    def _on_template_changed(self) -> None:
        text = self.template_edit.text().strip() or templates.DEFAULT_TEMPLATE
        try:
            rendered = templates.render_template(text, _TEMPLATE_EXAMPLE_DATE, MediaKind.IMAGE)
        except templates.TemplateError as exc:
            self.template_example_label.setText(f"Invalid template: {exc}")
            return
        self.template_example_label.setText(f"{rendered.as_posix()}/IMG_1234.jpg")

    def _on_add_to_menu(self) -> None:
        try:
            desktop.add_to_menu()
        except OSError as exc:
            self.menu_label.setText(str(exc))
            logger.warning("Can't add the app to the menu: %s", exc)
        else:
            self.menu_label.setText("Done. Look for “Photo Organizer” in your applications.")

    def _on_log_level_changed(self) -> None:
        self._apply_log_level()
        # Persist the level immediately so it survives even without an explicit Save.
        self._store.set(SettingsKey.LOG_LEVEL, self.log_level_combo.currentText())

    def _on_theme_changed(self) -> None:
        from PySide6.QtWidgets import QApplication

        from photorganizer.gui.theme import apply_theme

        theme = self.theme_combo.currentText()
        app = QApplication.instance()
        if app is not None:
            apply_theme(app, theme)
        # Persist immediately so the choice survives even without an explicit Save.
        self._store.set(SettingsKey.THEME, theme)

    def _apply_log_level(self) -> None:
        level = int(self.log_level_combo.currentData())
        logging_setup.set_level(level)
        logger.info("Log level set to %s.", self.log_level_combo.currentText())

    def _on_save(self) -> None:
        template_text = self.template_edit.text().strip() or templates.DEFAULT_TEMPLATE
        try:
            templates.validate_template(template_text)
        except templates.TemplateError as exc:
            self.status_label.setText(f"Not saved — invalid folder template: {exc}")
            return

        self._store.update(
            {
                SettingsKey.DUPLICATE_POLICY: self.duplicate_combo.currentData(),
                SettingsKey.BLUR_THRESHOLD: self.blur_spin.value(),
                SettingsKey.SMALL_DIMENSION: self.small_spin.value(),
                SettingsKey.QUALITY: self.quality_spin.value(),
                SettingsKey.ORGANIZE_TEMPLATE: template_text,
                SettingsKey.PAIR_COMPANIONS: self.pair_companions_check.isChecked(),
                SettingsKey.THEME: self.theme_combo.currentText(),
                SettingsKey.LOG_LEVEL: self.log_level_combo.currentText(),
                SettingsKey.TRASH_RETENTION_DAYS: self.trash_retention_spin.value(),
                SettingsKey.LAST_TRASH_ROOT: self.trash_root_edit.text().strip(),
                SettingsKey.GALLERY_CACHE_MAX_MB: self.cache_max_spin.value(),
                SettingsKey.LAST_GALLERY_ROOT: self.cache_root_edit.text().strip(),
            }
        )
        logger.info("Settings saved to %s.", self._store.path)
        self.status_label.setText(f"Saved to {self._store.path}")
