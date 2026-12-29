"""The Backup page: how the two drives are doing, and one button for the whole routine.

The app opens here. It says when the drives were last synced and checked and what needs attention,
from memory if they aren't connected. "Back up now" copies new files from the phone to drive A,
syncs the drives, and asks before it deletes anything from the phone. The work itself is in
:mod:`photorganizer.core.backup` and :mod:`photorganizer.core.care`.
"""

from __future__ import annotations

import functools
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import humanize
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from photorganizer.core import backup, care, disks, index, phone, phone_space, plugged, sync
from photorganizer.core.backup import BackupResult, Step, StepState
from photorganizer.core.care import DriveFacts
from photorganizer.core.plugged import ClosedDrive, TakenOut
from photorganizer.core.templates import DEFAULT_TEMPLATE
from photorganizer.gui.views.phone_page import PageSignals, PhonePage
from photorganizer.gui.views.phone_space import KEEP_CHOICES
from photorganizer.gui.views.settings import SettingsKey, SettingsStore
from photorganizer.gui.widgets import make_header, mark_variant
from photorganizer.gui.workers import CancelToken, QtProgressReporter, Worker
from photorganizer.models import OperationResult

if TYPE_CHECKING:
    from photorganizer.gui.app import MainWindow

logger = logging.getLogger(__name__)

_STEPS: Final[tuple[tuple[Step, str], ...]] = (
    ("phone", "Copy new photos from the phone"),
    ("drives", "Make both drives the same"),
    ("space", "Free up space on the phone"),
)
_MARKS: Final[dict[str, str]] = {
    "waiting": "○",
    "running": "▶",
    "done": "✓",
    "skipped": "-",
    "problem": "⚠",
}
_NOTE_COLOURS: Final = {"good": "#1F8A4C", "normal": "#8A5A00", "urgent": "#C0392B"}
_CONNECTED: Final = "#2E9E5B"
_NOT_CONNECTED: Final = "#8A919C"
_WATCH_DRIVES_MS: Final = 3000
#: A check for damage that was stopped goes on where it was if it is started again this soon.
_CHECK_COUNTS_FOR: Final = timedelta(days=1)
_NOT_CHOSEN: Final = "Choose the folder with your photos on this drive."

#: ``(text, colour, button)`` of a note, with ``(label, what it does)`` for the button.
_Note = tuple[str, str, "tuple[str, Callable[[], None]] | None"]


class _Signals(PageSignals):
    #: ``(step, state, text)``, emitted by the running job.
    step = Signal(str, str, str)
    #: Emitted on the UI thread when the state of the drives is on screen.
    drives_shown = Signal()


class BackupView(PhonePage):
    """The Backup screen. Build it, call :meth:`start`, and read :attr:`widget` to mount it."""

    _job_name = "Backup"
    _hint = ""

    def __init__(self, shell: MainWindow, store: SettingsStore) -> None:
        super().__init__(shell, store)
        self.signals: _Signals = _Signals()
        self.signals.step.connect(self._on_step)
        self._facts: list[DriveFacts] = self._load_facts()
        self._look_worker: Worker | None = None
        self._look_again = False
        self._plugged_in: object = None
        self._changing = False
        self._closed: list[ClosedDrive] = []
        self._can_unplug = False
        self._damaged: sync.LibraryDiff | None = None
        self._outcome: _Note | None = None
        #: Set by the app: go to the Sync screen, and show this compare there if there is one.
        self.open_sync: Callable[[sync.LibraryDiff | None], None] = lambda _d: shell.goto("Sync")
        #: Test seam: ``(plan) -> delete these files from the phone?``.
        self.confirm_delete: Callable[[phone_space.SpacePlan], bool] = self._confirm_dialog
        #: Test seam: ``(name) -> repair this drive?``.
        self.confirm_repair: Callable[[str], bool] = self._confirm_repair_dialog

        root = QVBoxLayout(self.widget)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)
        root.addWidget(
            make_header(
                "Backup",
                "Copies new photos from your phone to drive A, and makes both drives the same. "
                "Nothing is deleted without asking you.",
            )
        )
        self.notes = QVBoxLayout()
        self.notes.setSpacing(6)
        root.addLayout(self.notes)
        root.addWidget(self._build_drives())
        root.addWidget(self._build_phone())

        actions = QHBoxLayout()
        self.backup_btn = QPushButton("Back up now")
        mark_variant(self.backup_btn, "primary")
        self.backup_btn.clicked.connect(self._on_backup)
        self.check_btn = QPushButton("Check for damaged files")
        self.check_btn.setToolTip(
            "Reads every file on the connected drives and compares it with its checksum. "
            "This can take hours. If you stop it, it can go on later the same day."
        )
        self.check_btn.clicked.connect(self._on_check)
        self.remove_btn = QPushButton("Safely remove drives")
        self.remove_btn.setToolTip(
            "Closes the drives and stops them, so they can be unplugged. Unplugging a drive while "
            "it is still in use can damage it."
        )
        self.remove_btn.clicked.connect(self._on_take_out)
        self.remove_btn.setVisible(plugged.available())
        for button in (self.backup_btn, self.check_btn, self.remove_btn, self.cancel_btn):
            actions.addWidget(button)
        actions.addStretch(1)
        root.addLayout(actions)

        self.step_labels: dict[str, QLabel] = {}
        for step, _title in _STEPS:
            label = QLabel()
            label.setWordWrap(True)
            self.step_labels[step] = label
            root.addWidget(label)
        self._show_steps(visible=False)
        root.addWidget(self.status_label)
        root.addStretch(1)

        self._timer = QTimer(self.widget)
        self._timer.setInterval(_WATCH_DRIVES_MS)
        self._timer.timeout.connect(self._watch_drives)
        shell.when_shown("Backup", self._on_shown)
        self._show_drives()
        self._set_running(False)

    def _build_drives(self) -> QGroupBox:
        box = QGroupBox("Drives")
        layout = QVBoxLayout(box)
        self.edits: list[QLineEdit] = []
        self.drive_labels: list[QLabel] = []
        self.drive_dots: list[QLabel] = []
        self._browse_buttons: list[QPushButton] = []
        keys = (SettingsKey.LAST_SYNC_ROOT_A, SettingsKey.LAST_SYNC_ROOT_B)
        for letter, key in zip("AB", keys, strict=True):
            edit = QLineEdit(self._store.get_str(key))
            edit.setPlaceholderText("The folder with your photos on this drive")
            edit.editingFinished.connect(self._on_folder_changed)
            browse = QPushButton("Browse…")
            browse.clicked.connect(lambda _checked=False, edit=edit: self._browse(edit))
            row = QHBoxLayout()
            row.addWidget(QLabel(f"Drive {letter}:"))
            row.addWidget(edit, 1)
            row.addWidget(browse)
            label = QLabel()
            label.setWordWrap(True)
            dot = QLabel()
            state = QHBoxLayout()
            state.addWidget(dot, 0, Qt.AlignmentFlag.AlignTop)
            state.addWidget(label, 1)
            layout.addLayout(row)
            layout.addLayout(state)
            self.drive_dots.append(dot)
            self.edits.append(edit)
            self._browse_buttons.append(browse)
            self.drive_labels.append(label)
        return box

    def _build_phone(self) -> QGroupBox:
        box = QGroupBox("From the phone, if it is connected")
        layout = QVBoxLayout(box)
        grid = QGridLayout()
        self.group_checks: dict[str, QCheckBox] = {}
        for i, group in enumerate(phone.GROUPS):
            check = QCheckBox(group.label)
            check.clicked.connect(self._save_groups)
            self.group_checks[group.key] = check
            grid.addWidget(check, i // 4, i % 4)
        layout.addLayout(grid)
        row = QHBoxLayout()
        self.space_check = QCheckBox(
            "Then offer to delete from the phone what is on both drives, but keep"
        )
        self.space_check.setChecked(self._store.get_bool(SettingsKey.BACKUP_FREE_SPACE))
        self.space_check.clicked.connect(
            lambda on: self._store.set(SettingsKey.BACKUP_FREE_SPACE, bool(on))
        )
        self.keep_combo = QComboBox()
        for text, days in KEEP_CHOICES:
            self.keep_combo.addItem(text, days)
        stored = self.keep_combo.findData(self._store.get_int(SettingsKey.PHONE_KEEP_DAYS))
        self.keep_combo.setCurrentIndex(stored if stored >= 0 else 1)
        self.keep_combo.activated.connect(
            lambda _i: self._store.set(SettingsKey.PHONE_KEEP_DAYS, self.keep_combo.currentData())
        )
        row.addWidget(self.space_check)
        row.addWidget(self.keep_combo)
        row.addStretch(1)
        layout.addLayout(row)
        self._tick_groups()
        return box

    # --- Choices ----------------------------------------------------------------------------

    def _tick_groups(self) -> None:
        """Tick what the user chose, or else the usual groups and those imported before."""
        chosen = self._store.get(SettingsKey.BACKUP_PHONE_GROUPS)
        if not isinstance(chosen, list):
            chosen = [g.key for g in phone.GROUPS if g.suggested]
            chosen += [key for facts in self._facts for key in facts.phone_groups]
        for key, check in self.group_checks.items():
            check.setChecked(key in chosen)

    def chosen_groups(self) -> list[str]:
        """The keys of the ticked groups."""
        return [key for key, check in self.group_checks.items() if check.isChecked()]

    def _save_groups(self) -> None:
        self._store.set(SettingsKey.BACKUP_PHONE_GROUPS, self.chosen_groups())

    def _browse(self, edit: QLineEdit) -> None:
        chosen = QFileDialog.getExistingDirectory(self.widget, "Select the folder", edit.text())
        if chosen:
            edit.setText(chosen)
            self._on_folder_changed()

    def _places(self) -> list[str]:
        return [edit.text().strip() for edit in self.edits]

    def _on_folder_changed(self) -> None:
        keys = (SettingsKey.LAST_SYNC_ROOT_A, SettingsKey.LAST_SYNC_ROOT_B)
        now = dict(zip(keys, self._places(), strict=True))
        if any(self._store.get_str(key) != place for key, place in now.items()):
            self._store.update(now)
            self._outcome = self._damaged = None  # that was about other folders
            self._show_drives()
            self.look()

    def _set_running(self, running: bool) -> None:
        for control in (
            *self.edits,
            *self._browse_buttons,
            *self.group_checks.values(),
            self.space_check,
            self.keep_combo,
            self.backup_btn,
            self.check_btn,
            self.remove_btn,
        ):
            control.setEnabled(not running)
        self.cancel_btn.setEnabled(running)

    # --- The state of the drives ------------------------------------------------------------

    def _load_facts(self) -> list[DriveFacts]:
        found = []
        saved = self._store.get(SettingsKey.KNOWN_DRIVES)
        for data in saved if isinstance(saved, list) else []:
            try:
                found.append(DriveFacts.from_dict(data))
            except (ValueError, KeyError, TypeError) as exc:
                logger.info("Ignoring what was saved about a drive: %s", exc)
        return found

    def start(self) -> None:
        """Look at the drives now, and whenever one is plugged in or taken out."""
        self._plugged_in = self._what_is_there()
        self._timer.start()
        self.look()

    @staticmethod
    def _what_is_there() -> object:
        return disks.external_drives(), disks.attached()  # lists the system keeps; no disk access

    def _watch_drives(self) -> None:
        now = self._what_is_there()
        if now != self._plugged_in:
            self._plugged_in = now
            self._changing = True  # the desktop needs a moment to open a new drive
        elif self._changing and self._worker is None:
            self._changing = False
            if self._can_unplug and self._connected():  # one is back, so that is old news
                self._outcome, self._can_unplug = None, False
            self.look()

    def _on_shown(self) -> None:
        """Look again: photos may have been imported or deleted on another page since."""
        if not self._timer.isActive() or self._worker is not None:
            return
        if self._outcome is not None and self._outcome[1] == "good" and not self._can_unplug:
            self._outcome = None  # "both drives have all your photos" may not be true any more
        self.look()

    def look(self) -> None:
        """Find out in the background how the drives are doing, then show it."""
        if self._look_worker is not None:
            self._look_again = True
            return
        wanted, known = self._places(), list(self._facts)
        places: list[str] = []
        seen: list[DriveFacts] = []
        closed: list[ClosedDrive] = []

        def job(_rep: QtProgressReporter, _cancel: CancelToken) -> OperationResult:
            places.extend(care.locate(wanted, known))
            for place in places:
                if place and Path(place).is_dir():
                    try:
                        seen.append(care.look_at(Path(place)))
                    except OSError as exc:
                        logger.warning("Can't look at %s: %s", place, exc)
            closed.extend(plugged.closed_drives())
            return OperationResult(processed=len(seen))

        def on_done(_result: object) -> None:
            self._look_worker = None
            if self._places() == wanted and places != wanted:
                for edit, place in zip(self.edits, places, strict=True):
                    edit.setText(place)
                self._store.update(
                    {
                        SettingsKey.LAST_SYNC_ROOT_A: places[0],
                        SettingsKey.LAST_SYNC_ROOT_B: places[1],
                    }
                )
            fresh = {facts.root for facts in seen}
            older = [f for f in self._facts if f.root in places and f.root not in fresh]
            self._facts = sorted([*seen, *older], key=lambda f: places.index(f.root))
            self._store.set(SettingsKey.KNOWN_DRIVES, [f.to_dict() for f in self._facts])
            self._closed = closed
            self._tick_groups()
            self._show_drives()
            again, self._look_again = self._look_again, False
            if again:
                self.look()
            else:
                self.signals.drives_shown.emit()

        def on_failed(message: str) -> None:
            self._look_worker = None
            logger.warning("Can't look at the drives: %s", message)

        self._look_worker = Worker(job, QtProgressReporter(), background=True)
        self._look_worker.deliver_to(self.widget, on_done, on_failed)
        self._look_worker.start()

    def _connected(self) -> list[Path]:
        return [Path(place) for place in self._places() if place and Path(place).is_dir()]

    def _describe(self, place: str) -> str:
        facts = next((f for f in self._facts if f.root == place), None)
        if not place:
            return _NOT_CHOSEN
        if not Path(place).is_dir():
            state = "Not connected."
        elif facts is None or not facts.files:
            return "Connected. No photos known here yet."
        else:
            state = f"Connected, {facts.files:,} files."
        if facts is None:
            return state
        now = datetime.now(UTC)
        if facts.synced_at is not None:
            state += f" Last backup {care.in_words(facts.synced_at, now)}."
        if facts.checked_at is not None:
            state += f" All files checked {care.in_words(facts.checked_at, now)}."
        return f"{state} {facts.health.text}"

    def _show_drives(self) -> None:
        for place, label, dot in zip(
            self._places(), self.drive_labels, self.drive_dots, strict=True
        ):
            label.setText(self._describe(place))
            connected = bool(place) and Path(place).is_dir()
            dot.setText("●" if connected else "○")
            dot.setStyleSheet(f"color: {_CONNECTED if connected else _NOT_CONNECTED};")
        self._clear_notes()
        if self._outcome is not None:
            self._add_note(*self._outcome)
        if self._damaged is not None:
            damaged = self._damaged
            self._add_note(
                "Files are damaged or can't be read. The Sync screen shows which, and can repair "
                "them from the other drive.",
                "urgent",
                ("Open Sync", lambda: self.open_sync(damaged)),
            )
        if len(self._connected()) < len(self._places()):
            for drive in self._closed:
                self._add_note(
                    f"{self._name_of(drive)} is connected, but not open.",
                    "normal",
                    ("Open", functools.partial(self._on_open, drive)),
                )
        places = self._places()
        known = [f for f in self._facts if f.root in places]
        due = care.reminders(known)
        for reminder in due:
            button = ("Check now", self._on_check) if reminder.topic == "check" else None
            self._add_note(reminder.text, "urgent" if reminder.urgent else "normal", button)
        if not due and len(known) == 2 and self._outcome is None and self._damaged is None:
            self._add_note("✓ Nothing is due. Back up after taking new photos.", "good")

    def _clear_notes(self) -> None:
        while self.notes.count():
            item = self.notes.takeAt(0)
            if item is not None and (old := item.widget()) is not None:
                old.hide()
                old.deleteLater()

    def _add_note(
        self, text: str, look: str, button: tuple[str, Callable[[], None]] | None = None
    ) -> None:
        frame = QFrame()
        frame.setObjectName("note")
        frame.setStyleSheet(
            f"QFrame#note {{ background: {_NOTE_COLOURS[look]}; border-radius: 6px; }}"
            "QFrame#note QLabel { color: white; font-weight: 600; background: transparent; }"
        )
        row = QHBoxLayout(frame)
        row.setContentsMargins(12, 8, 12, 8)
        label = QLabel(text)
        label.setWordWrap(True)
        row.addWidget(label, 1)
        if button is not None:
            action = QPushButton(button[0])
            action.clicked.connect(lambda _checked=False, run=button[1]: run())
            row.addWidget(action)
        self.notes.addWidget(frame)

    def note_texts(self) -> list[str]:
        """What the notes at the top say."""
        found = []
        for i in range(self.notes.count()):
            item = self.notes.itemAt(i)
            frame = item.widget() if item is not None else None
            if frame is not None:
                found += [label.text() for label in frame.findChildren(QLabel)]
        return found

    # --- Back up ----------------------------------------------------------------------------

    def _show_steps(self, *, visible: bool) -> None:
        for step, _title in _STEPS:
            self._on_step(step, "waiting", "")
            self.step_labels[step].setVisible(visible)

    def _on_step(self, step: str, state: StepState | str, text: str) -> None:
        title = dict(_STEPS)[step]  # type: ignore[index]
        self.step_labels[step].setText(f"{_MARKS[state]}  {title}" + (f": {text}" if text else ""))
        if state == "running":
            self.status_label.setText("")

    def _on_backup(self) -> None:
        if self._worker is not None:
            return
        places = self._places()
        missing = [p for p in places if not p or not Path(p).is_dir()]
        if missing:
            self.status_label.setText(
                "Connect both drives first."
                + (f" This folder isn't there: {missing[0]}" if missing[0] else "")
            )
            return
        library, other = Path(places[0]), Path(places[1])
        groups = self.chosen_groups()
        keep_days = int(self.keep_combo.currentData()) if self.space_check.isChecked() else None
        template = self._store.get_str(SettingsKey.ORGANIZE_TEMPLATE) or DEFAULT_TEMPLATE
        pair_companions = self._store.get_bool(SettingsKey.PAIR_COMPANIONS)
        self._store.set(SettingsKey.LAST_IMPORT_LIBRARY, str(library))
        results: list[BackupResult] = []

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            result = backup.back_up(
                library,
                other,
                groups=groups,
                template=template,
                pair_companions=pair_companions,
                keep_days=keep_days,
                on_step=self.signals.step.emit,
                reporter=rep,
                is_cancelled=cancel,
            )
            results.append(result)
            return OperationResult(failed=len(result.problems))

        def on_done(_result: object) -> None:
            self._finish_backup(results[0])

        self._outcome = self._damaged = None
        self._show_steps(visible=True)
        self.step_labels["space"].setVisible(keep_days is not None)
        self._start_worker(job, on_done, "Backing up…")

    def _finish_backup(self, result: BackupResult) -> None:
        self._finish_worker("Done")
        self.status_label.setText("")
        if result.cancelled:
            text = "Stopped early. Click “Back up now” to go on with the rest."
            self._outcome = (text, "normal", None)
        elif result.problems:
            text = "Not everything worked. " + " ".join(result.problems)
            self._outcome = (text, "urgent", None)
        elif result.attention:
            text = "New photos are backed up. Left alone, because only you can decide: "
            button = ("Open Sync", lambda: self.open_sync(None))
            self._outcome = (text + " ".join(result.attention), "normal", button)
        else:
            text = "✓ Backup finished. Both drives have all your photos."
            remove = ("Safely remove drives", self._on_take_out) if plugged.available() else None
            self._outcome = (text, "good", remove)
        self.look()
        if result.space is None:
            return
        if self.confirm_delete(result.space):
            self._free_space(result.space)
        else:
            self._on_step("space", "skipped", "Kept everything on the phone.")

    def _confirm_dialog(self, plan: phone_space.SpacePlan) -> bool:
        lines = [
            f"{g.group.label}: {len(g.files):,} file(s), {humanize.naturalsize(g.total_bytes)}"
            for g in plan.groups
        ]
        count = sum(len(g.files) for g in plan.groups)
        reply = QMessageBox.warning(
            self.widget,
            "Free up space on the phone",
            f"These files are on both drives now. Delete them from {plan.phone.name}?\n\n"
            + "\n".join(lines)
            + "\n\nThis can't be undone. Each of the "
            + f"{count:,} file(s) is deleted only after both copies were read back and are right.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _free_space(self, plan: phone_space.SpacePlan) -> None:
        results: list[phone_space.SpaceResult] = []

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            keys = [g.group.key for g in plan.groups]
            results.append(phone_space.free_space(plan, keys, reporter=rep, is_cancelled=cancel))
            return OperationResult(processed=results[0].deleted)

        def on_done(_result: object) -> None:
            result = results[0]
            text = (
                f"Deleted {result.deleted:,} file(s) and freed "
                f"{humanize.naturalsize(result.freed_bytes)}."
            )
            if result.kept:
                text += f" {len(result.kept):,} file(s) stay: {next(iter(result.kept.values()))}."
            if result.stopped:
                text += f" {result.stopped}"
            self._on_step("space", "problem" if result.kept or result.stopped else "done", text)
            self._finish_worker("Done")
            self.status_label.setText("")

        self._start_worker(job, on_done, "Freeing space on the phone…")
        self._on_step("space", "running", "Checking both copies, then deleting…")

    # --- Taking drives out, and opening them ------------------------------------------------

    def _on_take_out(self) -> None:
        roots = self._connected()
        if self._worker is not None:
            return
        if not roots:
            self.status_label.setText("No drive is connected.")
            return
        results: list[TakenOut] = []

        def job(_rep: QtProgressReporter, _cancel: CancelToken) -> OperationResult:
            results.extend(plugged.take_out(root) for root in roots)
            return OperationResult(failed=sum(not r.safe for r in results))

        def on_done(_result: object) -> None:
            self._finish_worker("Done")
            self.status_label.setText("")
            self._show_steps(visible=False)
            self._can_unplug = all(r.safe for r in results)
            self._outcome = (self._describe_removal(results), "good", None)
            if not self._can_unplug:
                again = ("Try again", self._on_take_out)
                self._outcome = (self._describe_removal(results), "urgent", again)
            self.look()

        self._outcome = self._damaged = None
        self._start_worker(job, on_done, "Closing the drives…")
        self.cancel_btn.setEnabled(False)
        self.status_label.setText("Closing the drives. Don't unplug them yet…")

    @staticmethod
    def _describe_removal(results: list[TakenOut]) -> str:
        safe = [r.name for r in results if r.safe]
        text = f"✓ You can unplug {' and '.join(safe)} now." if safe else ""
        for result in results:
            if result.safe:
                continue
            text += f" Don't unplug {result.name} yet. "
            if result.users:
                text += f"It is still used by {', and by '.join(result.users)}. Close that first."
            else:
                text += result.problem
        return text.strip()

    def _name_of(self, drive: ClosedDrive) -> str:
        """The name it had when it was open. Two drives of one kind often have the same label."""
        known = next((f.name for f in self._facts if f.uuid and f.uuid == drive.uuid), None)
        return known or drive.name

    def _on_open(self, drive: ClosedDrive) -> None:
        if self._worker is not None:
            return
        failed: list[tuple[str, bool]] = []

        def job(_rep: QtProgressReporter, _cancel: CancelToken) -> OperationResult:
            try:
                plugged.open_drive(drive)
            except OSError as exc:
                logger.info("Can't open %s: %s", drive.name, exc)
                failed.append((str(exc), plugged.needs_repair(drive)))
            return OperationResult()

        def on_done(_result: object) -> None:
            self._finish_worker("Done")
            self.status_label.setText("")
            if not failed:
                self.look()
                return
            reason, repairable = failed[0]
            if not repairable:
                self._outcome = (
                    f"{self._name_of(drive)} can't be opened. {reason}",
                    "urgent",
                    None,
                )
            elif self.confirm_repair(self._name_of(drive)):
                self._repair(drive)
                return
            self._show_drives()

        self._outcome = None
        self._start_worker(job, on_done, "Opening the drive…")
        self.cancel_btn.setEnabled(False)
        self.status_label.setText("Opening the drive. If it won't open, it is checked too…")

    def _confirm_repair_dialog(self, name: str) -> bool:
        reply = QMessageBox.question(
            self.widget,
            "Repair the drive",
            f"{name} wasn't closed properly the last time, so it doesn't open.\n\n"
            "Repair it now? This corrects the drive's own records and doesn't change your photos. "
            "Don't unplug the drive while it runs.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _repair(self, drive: ClosedDrive) -> None:
        problems: list[str] = []

        def job(_rep: QtProgressReporter, _cancel: CancelToken) -> OperationResult:
            try:
                if plugged.repair(drive):
                    plugged.open_drive(drive)
                else:
                    problems.append("The repair didn't solve everything.")
            except OSError as exc:
                problems.append(str(exc))
            return OperationResult(failed=len(problems))

        def on_done(_result: object) -> None:
            self._finish_worker("Done")
            self.status_label.setText("")
            name = self._name_of(drive)
            if not problems:
                text = f"✓ {name} is repaired and open. Click “Check for damaged files” to be sure."
                self._outcome = (text, "good", None)
            else:
                text = f"{name} can't be repaired here. {problems[0]}"
                if drive.filesystem == "ntfs":
                    text += " Connect it to a Windows computer and run “chkdsk” on it."
                self._outcome = (text, "urgent", None)
            self.look()

        self._start_worker(job, on_done, "Repairing the drive…")
        self.cancel_btn.setEnabled(False)
        self.status_label.setText("Repairing the drive. Don't unplug it…")

    # --- Check for damage ---------------------------------------------------------------------

    def _on_check(self) -> None:
        roots = self._connected()
        if self._worker is not None:
            return
        if not roots:
            self.status_label.setText("Connect a drive first.")
            return
        diffs: list[sync.LibraryDiff] = []
        reports: list[index.VerifyReport] = []

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            options: dict[str, Any] = {"progress": rep, "is_cancelled": cancel}
            if len(roots) == 2:
                diffs.append(
                    sync.compare(
                        roots[0],
                        roots[1],
                        deep_verify=True,
                        trust_checks_within=_CHECK_COUNTS_FOR,
                        **options,
                    )
                )
            else:
                index.update(roots[0], **options)
                if not cancel.is_cancelled():
                    reports.append(index.verify(roots[0], since=_CHECK_COUNTS_FOR, **options))
            return OperationResult()

        def on_done(_result: object) -> None:
            cancelled = self._worker is not None and self._worker.is_cancelled()
            self._finish_worker("Done")
            self.status_label.setText("")
            if diffs and diffs[0].complete:
                self._show_check(diffs[0])
            elif reports and not cancelled:
                self._show_single_check(reports[0])
            else:
                self._outcome = (
                    "Stopped. If you start again within a day, it goes on where it was.",
                    "normal",
                    None,
                )
            self.look()

        self._outcome = self._damaged = None
        self._show_steps(visible=False)
        self._start_worker(job, on_done, "Checking for damaged files…")
        self.status_label.setText("Reading every file. This can take hours.")

    def _show_check(self, diff: sync.LibraryDiff) -> None:
        count = diff.counts
        bad = count.get("corrupt_a", 0) + count.get("corrupt_b", 0) + count.get("unreadable", 0)
        if bad or diff.unreadable_dirs_a or diff.unreadable_dirs_b:
            self._damaged = diff
        else:
            text = "✓ Every file on both drives was read, and none is damaged."
            self._outcome = (text, "good", None)

    def _show_single_check(self, report: index.VerifyReport) -> None:
        if bad := report.corrupted + report.unreadable:
            text = (
                f"{bad:,} file(s) are damaged or can't be read. Connect both drives and check "
                "again, to repair them from the other drive."
            )
            self._outcome = (text, "urgent", None)
        else:
            text = "✓ Every file on this drive was read, and none is damaged."
            self._outcome = (text, "good", None)

    # --- Progress ---------------------------------------------------------------------------

    def _on_started(self, total_files: int, total_bytes: int) -> None:
        self._started = time.monotonic()  # every part of the job counts from zero
        super()._on_started(total_files, total_bytes)

    def _on_failed(self, message: str) -> None:
        super()._on_failed(message)
        self._outcome = (message, "urgent", None)
        self._show_steps(visible=False)
        self.status_label.setText("")
        self._show_drives()
