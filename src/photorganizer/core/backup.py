"""The whole routine in one go: phone to drive A, drive A to drive B, and back.

It only ever adds files. What needs a decision is left alone and reported: files that differ or
are damaged, and files that were deleted from or moved on one drive only. Freeing space on the
phone deletes, so this only finds out what could go; the caller asks and then calls
:func:`photorganizer.core.phone_space.free_space`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal

from photorganizer.core import disks, history, index, phone, phone_space, sync, templates
from photorganizer.core.busy import one_at_a_time
from photorganizer.core.index import CancellableToken
from photorganizer.events import NULL_REPORTER, ProgressReporter

logger = logging.getLogger(__name__)

Step = Literal["phone", "drives", "space"]
#: ``skipped`` means that there was nothing to do it with, and is not a problem.
StepState = Literal["running", "done", "skipped", "problem"]
StepListener = Callable[[Step, StepState, str], None]

NO_PHONE: Final = "No phone connected."


@dataclass(slots=True)
class BackupResult:
    """What :func:`back_up` did."""

    device: phone.Phone | None = None
    imported: phone.PhoneImportResult | None = None
    synced: sync.SyncReport | None = None
    #: What could be deleted from the phone now, if anything.
    space: phone_space.SpacePlan | None = None
    #: What went wrong, one sentence each.
    problems: list[str] = field(default_factory=list)
    #: What was left alone and needs a decision in the Sync screen.
    attention: list[str] = field(default_factory=list)
    cancelled: bool = False


def _needs_attention(diff: sync.LibraryDiff) -> list[str]:
    count = diff.counts
    deleted = count.get("deleted_in_a", 0) + count.get("deleted_in_b", 0)
    damaged = count.get("corrupt_a", 0) + count.get("corrupt_b", 0)
    unreadable = (
        count.get("unreadable", 0) + len(diff.unreadable_dirs_a) + len(diff.unreadable_dirs_b)
    )
    found = (
        (damaged, "are damaged on one drive"),
        (unreadable, "can't be read, which can be an early sign of a failing drive"),
        (count.get("mismatch", 0), "have the same name but different content"),
        (deleted, "were deleted from one drive only"),
        (count.get("moved", 0), "are in different folders on the two drives"),
        (len(diff.case_conflicts), "have names that differ only in upper and lower case"),
    )
    return [f"{number:,} file(s) {what}." for number, what in found if number]


def _import(
    library: Path,
    groups: Sequence[str],
    template: str,
    pair_companions: bool,
    result: BackupResult,
    on_step: StepListener,
    reporter: ProgressReporter,
    token: CancellableToken,
) -> None:
    on_step("phone", "running", "Looking for a phone…")
    try:
        phones = phone.find_phones()
        if not phones:
            on_step("phone", "skipped", NO_PHONE)
            return
        result.device = phones[0]
        on_step("phone", "running", f"Reading the list of files on {phones[0].name}…")
        scan = phone.scan_phone(phones[0], library, reporter=reporter, is_cancelled=token)
        if not scan.complete:
            return
        on_step("phone", "running", f"Copying new files from {phones[0].name}…")
        done = phone.import_from_phone(
            scan,
            groups,
            template=template,
            pair_companions=pair_companions,
            reporter=reporter,
            is_cancelled=token,
        )
    except OSError as exc:  # a locked phone is no reason not to sync the drives
        logger.info("The phone part of the backup failed", exc_info=True)
        result.problems.append(f"Phone: {exc}")
        on_step("phone", "problem", str(exc))
        return
    result.imported = done
    text = f"{done.imported:,} new file(s) copied from {phones[0].name}."
    left = sum(len(g.new) for g in scan.groups if g.group.key not in groups)
    if left:
        text += f" {left:,} new file(s) in groups that aren't ticked stay on the phone only."
    if done.stopped:
        result.problems.append(f"Phone: {done.stopped}")
    if done.failed:
        result.problems.append(f"{len(done.failed):,} file(s) could not be copied from the phone.")
    on_step("phone", "problem" if done.stopped or done.failed else "done", text)


def _sync(
    library: Path,
    other: Path,
    result: BackupResult,
    on_step: StepListener,
    reporter: ProgressReporter,
    token: CancellableToken,
) -> bool:
    """Returns whether every file that is on one drive is on the other one now."""
    on_step("drives", "running", "Comparing the two drives…")
    try:
        diff = sync.compare(library, other, progress=reporter, is_cancelled=token)
        if not diff.complete:
            return False
        plan = sync.plan(diff, "additive")
        if plan.items:
            on_step("drives", "running", "Copying what is missing…")
        report = sync.execute(plan, progress=reporter, is_cancelled=token)
    except (OSError, ValueError, sync.RiskyPlanError) as exc:
        logger.info("The sync part of the backup failed", exc_info=True)
        result.problems.append(f"Drives: {exc}")
        on_step("drives", "problem", str(exc))
        return False
    result.synced = report
    result.attention = _needs_attention(diff)
    if report.cancelled:
        return False
    if report.failed:
        first = report.failed_files[0]
        result.problems.append(
            f"{report.failed:,} file(s) could not be copied between the drives, such as "
            f"{first.relative_path}: {first.error}"
        )
    text = (
        f"{report.copied:,} file(s) copied between the drives."
        if report.copied or report.failed
        else "Both drives had everything already."
    )
    on_step("drives", "problem" if report.failed else "done", text)
    return not report.failed


def _note_if_nothing_new(library: Path, other: Path, result: BackupResult, synced: bool) -> None:
    """The import and the sync write to the history themselves, but only if they did something."""
    if result.synced is None or not synced or result.synced.copied:
        return
    if result.imported is not None and result.imported.imported:
        return
    same = f"{history.names(library, other)} have the same files."
    text = f"Backup: nothing new to copy. {' '.join(result.attention) or same}"
    history.note(text, library, other, problem=bool(result.attention))


@one_at_a_time("a backup", "library", "other")
def back_up(
    library: Path,
    other: Path,
    *,
    groups: Sequence[str],
    template: str = templates.DEFAULT_TEMPLATE,
    pair_companions: bool = True,
    keep_days: int | None = None,
    on_step: StepListener = lambda _step, _state, _text: None,
    reporter: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> BackupResult:
    """Import the ``groups`` from the phone, if one is connected, and sync the two drives.

    With ``keep_days``, also finds out what can be deleted from the phone afterwards, apart from
    files of that many last days. ``on_step`` hears about every step, from the calling thread.
    Raises ``ValueError`` if a drive isn't there or both folders are on one disk.
    """
    token = is_cancelled if is_cancelled is not None else index._null_token
    for root in (library, other):
        if not root.is_dir():
            raise ValueError(f"This folder isn't there. Is the drive connected? {root}")
    if disks.on_same_disk(library, other):
        raise ValueError(
            "Both folders are on the same disk. If it fails, both copies are gone. Choose a "
            "folder on another drive."
        )
    result = BackupResult()
    _import(library, groups, template, pair_companions, result, on_step, reporter, token)
    synced = not token.is_cancelled() and _sync(library, other, result, on_step, reporter, token)
    _note_if_nothing_new(library, other, result, synced)
    if token.is_cancelled():
        result.cancelled = True
        return result
    if keep_days is None or result.device is None or result.imported is None or not synced:
        on_step("space", "skipped", "")
        return result

    on_step("space", "running", "Looking for files on the phone that are on both drives…")
    try:
        found = phone_space.find_backed_up(
            result.device,
            library,
            other,
            keep_days=keep_days,
            reporter=reporter,
            is_cancelled=token,
        )
    except (OSError, ValueError) as exc:
        logger.info("Can't free phone space", exc_info=True)
        result.problems.append(f"Phone space: {exc}")
        on_step("space", "problem", str(exc))
        return result
    result.cancelled = token.is_cancelled()
    found.groups = [g for g in found.groups if g.group.key in groups]
    if found.groups and found.complete:
        result.space = found
        on_step("space", "running", "Waiting for your answer…")
    elif found.complete:
        on_step("space", "done", "Nothing to delete from the phone.")
    return result
