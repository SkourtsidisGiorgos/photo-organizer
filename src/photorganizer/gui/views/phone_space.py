"""The "Free up phone space" page: delete from the phone what is safely on both drives.

Finding, checking and deleting is in :mod:`photorganizer.core.phone_space`. This page never ticks
anything by itself and always asks before it deletes.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import humanize
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidgetItem,
    QVBoxLayout,
)

from photorganizer.core import phone, phone_space
from photorganizer.gui.views.phone_import import HOW_TO, NO_PHONE
from photorganizer.gui.views.phone_page import (
    KEY_ROLE,
    PhonePage,
    fill_reasons,
    make_table,
    ticked,
)
from photorganizer.gui.views.settings import SettingsKey, SettingsStore
from photorganizer.gui.widgets import make_header, mark_variant
from photorganizer.gui.workers import CancelToken, QtProgressReporter
from photorganizer.models import OperationResult

if TYPE_CHECKING:
    from photorganizer.gui.app import MainWindow

_KEEP_CHOICES = (
    ("the last 7 days", 7),
    ("the last 30 days", 30),
    ("the last 90 days", 90),
    ("nothing", 0),
)


class PhoneSpacePage(PhonePage):
    """Build it, then read :attr:`widget` to mount it."""

    _job_name = "Freeing phone space"
    _almost_done = "Making sure that the files are gone…"

    def __init__(
        self, shell: MainWindow, store: SettingsStore, on_back: Callable[[], None]
    ) -> None:
        super().__init__(shell, store)
        self._plan: phone_space.SpacePlan | None = None
        #: Test seam: ``(file count, size, phone's name) -> go ahead``.
        self.confirm_delete: Callable[[int, str, str], bool] = self._confirm_dialog

        root = QVBoxLayout(self.widget)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)
        root.addWidget(
            make_header(
                "Free up phone space",
                "Deletes photos and videos from your phone that are on both drives. Both copies "
                "are read back and checked first. Everything else stays on the phone.",
            )
        )
        self.library_edit = QLineEdit(store.get_str(SettingsKey.LAST_IMPORT_LIBRARY))
        self.other_edit = QLineEdit()
        self.other_edit.setPlaceholderText("The same library folder on the other drive")
        self._browse_buttons = []
        for label, edit in (("Library:", self.library_edit), ("Other drive:", self.other_edit)):
            browse = QPushButton("Browse…")
            browse.clicked.connect(lambda _checked=False, edit=edit: self._browse(edit))
            self._browse_buttons.append(browse)
            row = QHBoxLayout()
            text = QLabel(label)
            text.setMinimumWidth(90)
            row.addWidget(text)
            row.addWidget(edit, 1)
            row.addWidget(browse)
            root.addLayout(row)
            edit.textChanged.connect(self._forget_plan)

        actions = QHBoxLayout()
        self.back_btn = QPushButton("< Back")
        self.back_btn.clicked.connect(on_back)
        self.keep_combo = QComboBox()
        for text_, days in _KEEP_CHOICES:
            self.keep_combo.addItem(text_, days)
        stored = self.keep_combo.findData(store.get_int(SettingsKey.PHONE_KEEP_DAYS))
        self.keep_combo.setCurrentIndex(stored if stored >= 0 else 1)
        self.keep_combo.currentIndexChanged.connect(self._forget_plan)
        self.find_btn = QPushButton("Find photos")
        self.find_btn.clicked.connect(self._on_find)
        self.delete_btn = QPushButton()
        mark_variant(self.delete_btn, "danger")
        self.delete_btn.clicked.connect(self._on_delete)
        actions.addWidget(self.back_btn)
        actions.addWidget(QLabel("Always keep on the phone:"))
        for control in (self.keep_combo, self.find_btn, self.phone_combo, self.delete_btn):
            actions.addWidget(control)
        actions.addWidget(self.cancel_btn)
        actions.addStretch(1)
        root.addLayout(actions)

        self.status_label.setText(HOW_TO)
        root.addWidget(self.status_label)
        self.table = make_table(("Delete from phone", "Files on both drives", "Size"))
        self.table.itemChanged.connect(self._update_delete_button)
        root.addWidget(self.table, 1)
        self.kept_table = make_table(("Still on the phone", "Why"))
        self.kept_table.setVisible(False)
        root.addWidget(self.kept_table, 1)
        self.set_library(self.library_edit.text())
        self._set_running(False)

    # --- Controls ---------------------------------------------------------------------------

    def set_library(self, library: str) -> None:
        """Use this library, and the drive it was last synced with."""
        if library:
            self.library_edit.setText(library)
        a = self._store.get_str(SettingsKey.LAST_SYNC_ROOT_A)
        b = self._store.get_str(SettingsKey.LAST_SYNC_ROOT_B)
        partner = {a: b, b: a}.get(self.library_edit.text().strip(), "")
        if partner:
            self.other_edit.setText(partner)

    def _browse(self, edit: QLineEdit) -> None:
        chosen = QFileDialog.getExistingDirectory(self.widget, "Select the folder", edit.text())
        if chosen:
            edit.setText(chosen)

    def _roots(self) -> tuple[Path, Path] | None:
        texts = [edit.text().strip() for edit in (self.library_edit, self.other_edit)]
        for text in texts:
            if not text or not Path(text).is_dir():
                self.status_label.setText(
                    f"This folder isn't there. Is the drive connected? {text}"
                    if text
                    else "Choose the library on both drives first. Both have to be connected."
                )
                return None
        return Path(texts[0]), Path(texts[1])

    def _forget_plan(self, *_args: object) -> None:
        """What may be deleted depends on every choice above, so changing one starts over."""
        self._plan = None
        self.table.setRowCount(0)
        self._update_delete_button()

    def chosen_groups(self) -> list[str]:
        """The keys of the ticked groups."""
        return ticked(self.table)

    def _chosen_size(self) -> tuple[int, str]:
        chosen = self.chosen_groups()
        groups = [g for g in (self._plan.groups if self._plan else []) if g.group.key in chosen]
        size = humanize.naturalsize(sum(g.total_bytes for g in groups))
        return sum(len(g.files) for g in groups), size

    def _update_delete_button(self, *_args: object) -> None:
        count, size = self._chosen_size()
        self.delete_btn.setText(
            f"Delete {count:,} file(s) from phone, {size}…" if count else "Delete from phone…"
        )
        self.delete_btn.setEnabled(count > 0 and self._worker is None)

    def _set_running(self, running: bool) -> None:
        for control in (
            self.back_btn,
            self.library_edit,
            self.other_edit,
            *self._browse_buttons,
            self.keep_combo,
            self.find_btn,
            self.phone_combo,
            self.table,
        ):
            control.setEnabled(not running)
        self.cancel_btn.setEnabled(running)
        self._update_delete_button()

    # --- Find -------------------------------------------------------------------------------

    def _on_find(self) -> None:
        roots = self._roots()
        if roots is None or self._worker is not None:
            return
        self._forget_plan()
        self.kept_table.setVisible(False)
        keep_days = int(self.keep_combo.currentData())
        self._store.set(SettingsKey.PHONE_KEEP_DAYS, keep_days)
        wanted = self.phone_combo.currentData()
        phones: list[phone.Phone] = []
        plans: list[phone_space.SpacePlan] = []

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            phones.extend(phone.find_phones())
            if phones:
                chosen = next((p for p in phones if p.uri == wanted), phones[0])
                plans.append(
                    phone_space.find_backed_up(
                        chosen, *roots, keep_days=keep_days, reporter=rep, is_cancelled=cancel
                    )
                )
            return OperationResult(processed=len(phones))

        def on_done(_result: object) -> None:
            self._show_phones(phones, plans[0].phone if plans else None)
            if not plans:
                self.status_label.setText(NO_PHONE)
            elif not plans[0].complete:
                self.status_label.setText("Stopped before the end. Click “Find photos” to restart.")
            else:
                self._show_plan(plans[0])
            self._finish_worker("Done")

        self._started = time.monotonic()
        self._start_worker(job, on_done, "Reading the drives and the phone…")
        self.status_label.setText(
            "Looking at both drives and the phone. With thousands of photos this takes a minute "
            "or two. Keep the phone unlocked."
        )

    def _show_plan(self, plan: phone_space.SpacePlan) -> None:
        self._plan = plan
        self.table.setRowCount(len(plan.groups))
        for row, found in enumerate(plan.groups):
            check = QTableWidgetItem(found.group.label)
            check.setData(KEY_ROLE, found.group.key)
            check.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
            check.setCheckState(Qt.CheckState.Unchecked)
            self.table.setItem(row, 0, check)
            self.table.setItem(row, 1, QTableWidgetItem(f"{len(found.files):,}"))
            self.table.setItem(row, 2, QTableWidgetItem(humanize.naturalsize(found.total_bytes)))
        lines = [
            f"Tick what you want to delete from {plan.phone.name}."
            if plan.groups
            else f"There is nothing to delete from {plan.phone.name}."
        ]
        lines += [f"{n:,} file(s) stay: {reason}." for reason, n in plan.kept.most_common()]
        self.status_label.setText("\n".join(lines))

    # --- Delete -----------------------------------------------------------------------------

    def _confirm_dialog(self, count: int, size: str, name: str) -> bool:
        reply = QMessageBox.warning(
            self.widget,
            "Delete from phone",
            f"Delete {count:,} file(s) ({size}) from {name}?\n\nThis can't be undone. Each file "
            "is deleted only after its copies on both drives were read back and are right.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _on_delete(self) -> None:
        plan, groups = self._plan, self.chosen_groups()
        if plan is None or not groups or self._worker is not None:
            return
        if not self.confirm_delete(*self._chosen_size(), plan.phone.name):
            return
        results: list[phone_space.SpaceResult] = []

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            result = phone_space.free_space(plan, groups, reporter=rep, is_cancelled=cancel)
            results.append(result)
            return OperationResult(processed=result.deleted, failed=len(result.kept))

        def on_done(_result: object) -> None:
            self._forget_plan()
            self._show_result(results[0])
            self._finish_worker("Done")

        self._started = time.monotonic()
        self._start_worker(job, on_done, "Checking copies and deleting from the phone…")
        self.status_label.setText("Checking the copies on both drives. Keep the phone unlocked.")

    def _show_result(self, result: phone_space.SpaceResult) -> None:
        text = (
            f"Deleted {result.deleted:,} file(s) from the phone and freed "
            f"{humanize.naturalsize(result.freed_bytes)}."
        )
        if result.kept:
            text += f" {len(result.kept):,} file(s) were kept, see below."
        if result.stopped:
            text += f" ⚠ {result.stopped}"
        elif result.cancelled:
            text += " Stopped early. Click “Find photos” to continue with the rest."
        self.status_label.setText(text)
        fill_reasons(self.kept_table, result.kept)
