"""The choice to delete from the other drive too, which every page of Clean offers."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import humanize
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QGridLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QWidget,
)

from photorganizer.core import library
from photorganizer.gui.views.settings import SettingsKey, SettingsStore

if TYPE_CHECKING:
    from photorganizer.gui.app import MainWindow


class OtherDrive:
    """The box and the folder of the other drive, next to the folder that is cleaned."""

    def __init__(self, shell: MainWindow, store: SettingsStore, dir_edit: QLineEdit) -> None:
        self._store = store
        self._dir_edit = dir_edit
        self.check = QCheckBox("Also delete from:")
        self.check.clicked.connect(
            lambda on: store.set(SettingsKey.GALLERY_DELETE_ON_BOTH, bool(on))
        )
        self.edit = QLineEdit(self._partner())
        self.edit.setPlaceholderText("The same library folder on the other drive")
        self.browse_btn = QPushButton("Browse…")
        self.browse_btn.clicked.connect(self._on_browse)
        dir_edit.textChanged.connect(lambda _text: self.edit.setText(self._partner()))
        self.update()
        shell.when_shown("Clean", self.update)

    def rows(self, browse: QPushButton, start: QPushButton, cancel: QPushButton) -> QGridLayout:
        """Both folders under each other, with the buttons that belong to them."""
        grid = QGridLayout()
        for row, widgets in enumerate(
            (
                (QLabel("Folder:"), self._dir_edit, browse, start),
                (self.check, self.edit, self.browse_btn, cancel),
            )
        ):
            for column, widget in enumerate(widgets):
                grid.addWidget(widget, row, column)
        return grid

    def update(self) -> None:
        """Show what was chosen on another page, or where the drive is now."""
        self.check.setChecked(self._store.get_bool(SettingsKey.GALLERY_DELETE_ON_BOTH))
        now, partner = self.edit.text().strip(), self._partner()
        if partner and partner != now and not (now and Path(now).is_dir()):
            self.edit.setText(partner)

    def path_for(self, scanned: Path) -> Path | None:
        """Where to delete too what was found in ``scanned``. ``None``: nowhere."""
        if not self.check.isChecked():
            return None
        text = self.edit.text().strip()
        if self._dir_edit.text().strip() != str(scanned):
            text = self._partner(str(scanned))  # the fields show another folder by now
        return Path(text) if text else None

    def ask(self, parent: QWidget, scanned: Path, files: int, size: int) -> bool:
        """Ask before deleting, saying from where."""
        other = self.path_for(scanned)
        text = f"Move {files:,} file(s), {humanize.naturalsize(size)}, to the trash"
        if other is None:
            text += (
                " of this folder only? The other drive keeps its copies, and the Sync page lists "
                "them under “Deleted”."
            )
        elif other.is_dir():
            text += " on both drives?"
        else:
            text += (
                f"? The other drive isn't connected ({other}), so it keeps its copies for now. "
                "Later, the Sync page lists them under “Deleted”."
            )
        reply = QMessageBox.question(
            parent,
            "Delete photos",
            text + " You can undo this.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _partner(self, folder: str | None = None) -> str:
        """The copy of the library that ``folder`` belongs to, or "" if none is known."""
        text = self._dir_edit.text().strip() if folder is None else folder
        if not text:
            return ""
        return self._store.synced_partner(str(library.find_root(Path(text)) or text))

    def _on_browse(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self.edit, "Select the library folder on the other drive", self.edit.text()
        )
        if chosen:
            self.edit.setText(chosen)
