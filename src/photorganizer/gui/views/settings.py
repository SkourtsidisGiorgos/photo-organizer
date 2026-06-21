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

import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from photorganizer import logging_setup

if TYPE_CHECKING:
    from photorganizer.gui.app import MainWindow

logger = logging.getLogger(__name__)


class SettingsKey:
    """Stable string keys used in the persisted settings file."""

    LAST_ORGANIZE_SOURCE: Final = "last_organize_source"
    LAST_ORGANIZE_DEST: Final = "last_organize_dest"
    LAST_CLEAN_DIR: Final = "last_clean_dir"
    LAST_CONVERT_SOURCE: Final = "last_convert_source"
    LAST_CONVERT_DEST: Final = "last_convert_dest"
    DUPLICATE_POLICY: Final = "duplicate_policy"
    BLUR_THRESHOLD: Final = "blur_threshold"
    SMALL_DIMENSION: Final = "small_dimension"
    QUALITY: Final = "quality"
    LOG_LEVEL: Final = "log_level"
    THEME: Final = "theme"


_DEFAULTS: dict[str, Any] = {
    SettingsKey.LAST_ORGANIZE_SOURCE: "",
    SettingsKey.LAST_ORGANIZE_DEST: "",
    SettingsKey.LAST_CLEAN_DIR: "",
    SettingsKey.LAST_CONVERT_SOURCE: "",
    SettingsKey.LAST_CONVERT_DEST: "",
    SettingsKey.DUPLICATE_POLICY: "skip",
    SettingsKey.BLUR_THRESHOLD: 100.0,
    SettingsKey.SMALL_DIMENSION: 400,
    SettingsKey.QUALITY: 95,
    SettingsKey.LOG_LEVEL: "Info",
    SettingsKey.THEME: "Light",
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

    def set(self, key: str, value: Any) -> None:
        """Set ``key`` to ``value`` and persist immediately."""
        self._data[key] = value
        self._save()

    def update(self, values: dict[str, Any]) -> None:
        """Set several keys at once and persist once."""
        self._data.update(values)
        self._save()

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self._data, indent=2, sort_keys=True), encoding="utf-8")
        except OSError as exc:
            logger.warning("Could not write settings %s: %s", self.path, exc)


class SettingsView:
    """The Settings screen. Build it, then read :attr:`widget` to mount it in the shell."""

    def __init__(self, shell: MainWindow, store: SettingsStore) -> None:
        from PySide6.QtWidgets import (
            QComboBox,
            QDoubleSpinBox,
            QFormLayout,
            QGroupBox,
            QLabel,
            QPushButton,
            QSpinBox,
            QVBoxLayout,
            QWidget,
        )

        self._shell = shell
        self._store = store

        self.widget = QWidget()
        root = QVBoxLayout(self.widget)

        defaults_box = QGroupBox("Defaults")
        form = QFormLayout(defaults_box)

        self.duplicate_combo = QComboBox()
        for value in ("skip", "rename", "replace"):
            self.duplicate_combo.addItem(value.capitalize(), value)
        self._select_data(self.duplicate_combo, store.get_str(SettingsKey.DUPLICATE_POLICY))
        form.addRow("Duplicate policy:", self.duplicate_combo)

        self.blur_spin = QDoubleSpinBox()
        self.blur_spin.setRange(0.0, 100000.0)
        self.blur_spin.setValue(store.get_float(SettingsKey.BLUR_THRESHOLD))
        form.addRow("Blur threshold:", self.blur_spin)

        self.small_spin = QSpinBox()
        self.small_spin.setRange(1, 100000)
        self.small_spin.setValue(store.get_int(SettingsKey.SMALL_DIMENSION))
        form.addRow("Small max-dimension:", self.small_spin)

        self.quality_spin = QSpinBox()
        self.quality_spin.setRange(1, 100)
        self.quality_spin.setValue(store.get_int(SettingsKey.QUALITY))
        form.addRow("Convert quality:", self.quality_spin)

        root.addWidget(defaults_box)

        appearance_box = QGroupBox("Appearance & logging")
        app_form = QFormLayout(appearance_box)

        self.theme_combo = QComboBox()
        self.theme_combo.addItems(list(THEMES))
        self.theme_combo.setCurrentText(store.get_str(SettingsKey.THEME))
        app_form.addRow("Theme:", self.theme_combo)

        self.log_level_combo = QComboBox()
        for level_name, level_value in LOG_LEVELS:
            self.log_level_combo.addItem(level_name, level_value)
        self.log_level_combo.setCurrentText(store.get_str(SettingsKey.LOG_LEVEL))
        # Apply the persisted level immediately and live on every change.
        self._apply_log_level()
        self.log_level_combo.currentIndexChanged.connect(self._on_log_level_changed)
        app_form.addRow("Log level:", self.log_level_combo)

        root.addWidget(appearance_box)

        self.save_btn = QPushButton("Save")
        self.save_btn.clicked.connect(self._on_save)
        root.addWidget(self.save_btn)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)
        root.addStretch(1)

    # --- helpers --------------------------------------------------------------------------

    @staticmethod
    def _select_data(combo: object, data: str) -> None:
        from PySide6.QtWidgets import QComboBox

        assert isinstance(combo, QComboBox)
        index = combo.findData(data)
        if index >= 0:
            combo.setCurrentIndex(index)

    def _on_log_level_changed(self) -> None:
        self._apply_log_level()
        # Persist the level immediately so it survives even without an explicit Save.
        self._store.set(SettingsKey.LOG_LEVEL, self.log_level_combo.currentText())

    def _apply_log_level(self) -> None:
        level = int(self.log_level_combo.currentData())
        logging_setup.set_level(level)
        logger.info("Log level set to %s.", self.log_level_combo.currentText())

    def _on_save(self) -> None:
        self._store.update(
            {
                SettingsKey.DUPLICATE_POLICY: self.duplicate_combo.currentData(),
                SettingsKey.BLUR_THRESHOLD: self.blur_spin.value(),
                SettingsKey.SMALL_DIMENSION: self.small_spin.value(),
                SettingsKey.QUALITY: self.quality_spin.value(),
                SettingsKey.THEME: self.theme_combo.currentText(),
                SettingsKey.LOG_LEVEL: self.log_level_combo.currentText(),
            }
        )
        logger.info("Settings saved to %s.", self._store.path)
        self.status_label.setText(f"Saved to {self._store.path}")
