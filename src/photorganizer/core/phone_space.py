"""Free up space on a phone by deleting photos that are safely on both drives.

Deleting from a phone can't be undone, so a file only goes if all of this holds:

* it was imported before, and is still the same file on the phone (place, size and time);
* its content, by checksum, is in the library and on the other drive;
* the two folders are on two different disks;
* both copies have just been read back from their disks, from beginning to end, and are right.

Everything else stays on the phone, and the result says why. Files are checked and deleted in
small batches, so the job can be stopped at any time.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Final

import humanize

from photorganizer.core import disks, history, index, phone
from photorganizer.core.busy import one_at_a_time
from photorganizer.core.index import CancellableToken
from photorganizer.core.phone import (
    ImportRecord,
    Phone,
    PhoneCancelled,
    PhoneError,
    PhoneFile,
    PhoneGroup,
    PhoneSilentError,
)
from photorganizer.events import NULL_REPORTER, ProgressReporter, log_and_report

logger = logging.getLogger(__name__)

#: Checked and deleted together: at most so much.
_BATCH_FILES: Final = 100
_BATCH_BYTES: Final = 2_000_000_000
#: Files per call of the desktop's tool. A few, so that a slow phone is noticed soon.
_FILES_PER_CALL: Final = 10
#: Such a call is slow when it takes longer than this. Normal is one or two seconds.
_SLOW_SECONDS: Final = 15.0
_CALL_TIMEOUT: Final = 900.0
_MAX_FAILURES_IN_A_ROW: Final = 3

NOT_IMPORTED: Final = "not imported yet, or changed since"
NO_CHECKSUM: Final = "imported by an older version of the app, which kept no checksum"
TOO_NEW: Final = "newer than you chose"
NOT_IN_LIBRARY: Final = "not in the library any more"
NOT_ON_OTHER: Final = "not on the other drive yet (sync first)"


@dataclass(frozen=True, slots=True)
class BackedUpFile:
    """A file on the phone whose content both drives should have."""

    file: PhoneFile
    checksum: bytes
    #: Files with that content in the library and on the other drive.
    in_library: tuple[Path, ...]
    on_other: tuple[Path, ...]


@dataclass(slots=True)
class SpaceGroup:
    """What can be deleted of one group."""

    group: PhoneGroup
    files: list[BackedUpFile] = field(default_factory=list)

    @property
    def total_bytes(self) -> int:
        return sum(f.file.size for f in self.files)


@dataclass(slots=True)
class SpacePlan:
    """What :func:`find_backed_up` found. Groups with nothing to delete are left out."""

    phone: Phone
    library: Path
    other: Path
    groups: list[SpaceGroup] = field(default_factory=list)
    #: Why files stay on the phone: ``{reason: how many}``.
    kept: Counter[str] = field(default_factory=Counter)
    complete: bool = True


@dataclass(slots=True)
class SpaceResult:
    """Outcome of :func:`free_space`."""

    deleted: int = 0
    freed_bytes: int = 0
    #: ``{path on the phone: why it is still there}``
    kept: dict[str, str] = field(default_factory=dict)
    cancelled: bool = False
    #: Why the job ended early, if it did.
    stopped: str | None = None


def _check_drives(library: Path, other: Path) -> None:
    for root in (library, other):
        if not root.is_dir():
            raise ValueError(f"This folder isn't there. Is the drive connected? {root}")
    same = disks.on_same_disk(library, other)
    if same is not False:
        raise ValueError(
            "Both folders are on the same disk. If it fails, both copies are gone, so nothing is "
            "deleted from the phone."
            if same
            else "The app can't tell whether the two folders are on different disks, so nothing "
            "is deleted from the phone."
        )


def _places(root: Path) -> dict[bytes, tuple[Path, ...]]:
    """Where a drive has which content, according to its index."""
    places: dict[bytes, tuple[Path, ...]] = {}
    with index.IndexDB(root) as db:
        for entry in db.get_all_entries():
            places[entry.digest] = (*places.get(entry.digest, ()), root / entry.relative_path)
    return places


def find_backed_up(
    phone_: Phone,
    library: Path,
    other: Path,
    *,
    keep_days: int = 0,
    reporter: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> SpacePlan:
    """Find the files on the phone that both drives have. Deletes nothing.

    ``keep_days`` leaves files that recent on the phone. Raises ``ValueError`` if the two folders
    aren't on two connected disks, and :class:`~photorganizer.core.phone.PhoneError` if the phone
    can't be read.
    """
    token = is_cancelled if is_cancelled is not None else index._null_token
    _check_drives(library, other)
    plan = SpacePlan(phone_, library, other)
    for root in (library, other):
        index.update(root, progress=reporter, is_cancelled=token)
        if token.is_cancelled():
            plan.complete = False
            return plan
    in_library, on_other = _places(library), _places(other)
    records = {**phone.read_history(other, phone_), **phone.read_history(library, phone_)}
    newest = time.time() - keep_days * 86400 if keep_days else None
    groups = {group.key: SpaceGroup(group) for group in phone.GROUPS}

    def judge(file: PhoneFile, record: ImportRecord | None) -> BackedUpFile | str:
        if record is None or not phone.is_unchanged(file, record):
            return NOT_IMPORTED
        if record.checksum is None:
            return NO_CHECKSUM
        if record.storage != file.storage:  # the same name on the memory card, say
            return NOT_IMPORTED
        if newest is not None and file.modified > newest:
            return TOO_NEW
        checksum = bytes.fromhex(record.checksum)
        if checksum not in in_library:
            return NOT_IN_LIBRARY
        if checksum not in on_other:
            return NOT_ON_OTHER
        return BackedUpFile(file, checksum, in_library[checksum], on_other[checksum])

    try:
        for group, file in phone.walk_media(phone_, reporter=reporter, is_cancelled=token):
            found = judge(file, records.get(file.path))
            if isinstance(found, str):
                plan.kept[found] += 1
            else:
                groups[group.key].files.append(found)
    except PhoneCancelled:
        plan.complete = False
    plan.groups = phone.in_order(g for g in groups.values() if g.files)
    return plan


def _batches(files: Sequence[BackedUpFile]) -> Iterator[list[BackedUpFile]]:
    batch: list[BackedUpFile] = []
    size = 0
    for item in files:
        if batch and (len(batch) >= _BATCH_FILES or size + item.file.size > _BATCH_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(item)
        size += item.file.size
    if batch:
        yield batch


def _is_readable(paths: Sequence[Path], checksum: bytes, token: CancellableToken) -> bool:
    """Whether one of ``paths`` has that content, read from the disk and not from memory."""
    for path in paths:
        try:
            index.drop_page_cache(path)
            if index._hash_file(path, token) == checksum:
                return True
            logger.error("The content of %s has changed or is damaged", path)
        except OSError as exc:
            logger.error("Cannot read %s: %s", path, exc)
    return False


class _DriveGoneError(Exception):
    """A drive was unplugged during the job."""


def _check_still_there(*roots: Path) -> None:
    for root in roots:
        try:
            next(root.iterdir(), None)
        except OSError as exc:
            raise _DriveGoneError(
                f"A drive is gone, so nothing more is deleted. Connect it and start again: {root}"
            ) from exc


class _Remover:
    """Deletes files from the phone and finds out which ones are gone."""

    def __init__(self, phone_: Phone) -> None:
        self._phone = phone_
        self._failures = 0
        self._just_listed = False

    @property
    def gave_up(self) -> bool:
        return self._failures >= _MAX_FAILURES_IN_A_ROW

    def files_in(self, folder: str) -> dict[str, tuple[int, int]]:
        entries = phone._list(self._phone, folder)
        if not entries:  # a locked phone shows empty folders too; this raises if it is locked
            phone._connect(self._phone, index._null_token)
        return {e.name: (e.size, e.modified) for e in entries if not e.is_folder}

    def remove(self, folder: str, files: Sequence[PhoneFile]) -> dict[str, str]:
        """Delete files of one folder. Returns what is still there: ``{location: why}``.

        This is never interrupted: cutting the phone off can leave its connection stuck.
        """
        started = time.monotonic()
        addresses = [phone._address(self._phone, f.location) for f in files]
        try:
            phone._gio("remove", *addresses, timeout=_CALL_TIMEOUT)
        except PhoneSilentError:
            raise
        except PhoneError as exc:
            self._failures += 1
            left = self.files_in(folder)  # raises if the phone is gone
            return {f.location: str(exc) for f in files if PurePosixPath(f.path).name in left}
        self._failures = 0
        # The desktop forgets the folder's list now and then, and then reads it for every file.
        if time.monotonic() - started <= _SLOW_SECONDS:
            self._just_listed = False
        elif not self._just_listed:
            self.files_in(folder)
            self._just_listed = True
        return {}


@one_at_a_time("freeing space on the phone", "plan.library", "plan.other")
def free_space(
    plan: SpacePlan,
    groups: Sequence[str],
    *,
    reporter: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> SpaceResult:
    """Check both copies of every file in the chosen ``groups``, then delete it from the phone.

    Raises ``ValueError`` if a drive is gone. Trouble with the phone ends the job early, with the
    reason in :attr:`SpaceResult.stopped`; what was deleted until then is counted.
    """
    token = is_cancelled if is_cancelled is not None else index._null_token
    _check_drives(plan.library, plan.other)
    result = SpaceResult()
    folders: dict[str, list[BackedUpFile]] = {}
    for found in plan.groups:
        if found.group.key in groups:
            for item in found.files:
                folder = str(PurePosixPath(item.file.location).parent)
                folders.setdefault(folder, []).append(item)
    everything = [item for items in folders.values() for item in items]
    reporter.on_start(len(everything), sum(item.file.size for item in everything))
    remover = _Remover(plan.phone)
    try:
        if everything:
            phone._connect(plan.phone, index._null_token)
        with ThreadPoolExecutor(2, thread_name_prefix="check-copies") as pool:
            for folder, items in folders.items():
                _free_folder(folder, items, plan, result, remover, pool, reporter, token)
    except (index._Cancelled, PhoneCancelled):
        result.cancelled = True
    except PhoneError as exc:
        logger.info("Freeing phone space stopped", exc_info=exc)
        result.stopped = (
            f"The phone stopped answering. Unlock it, check the cable, and start again. ({exc})"
        )
    except _DriveGoneError as exc:
        result.stopped = str(exc)
    log_and_report(
        logger,
        reporter,
        logging.WARNING if result.kept or result.stopped else logging.INFO,
        f"Deleted {result.deleted} file(s) from {plan.phone.name}, {len(result.kept)} kept.",
    )
    if result.deleted:
        text = (
            f"{history.count(result.deleted)} deleted from {plan.phone.name}, "
            f"{humanize.naturalsize(result.freed_bytes)} freed. "
            f"{history.names(plan.library, plan.other)} have them."
        )
        history.note(text, plan.library, plan.other)
    return result


def _free_folder(
    folder: str,
    items: list[BackedUpFile],
    plan: SpacePlan,
    result: SpaceResult,
    remover: _Remover,
    pool: ThreadPoolExecutor,
    reporter: ProgressReporter,
    token: CancellableToken,
) -> None:
    def keep(item: BackedUpFile, why: str) -> None:
        result.kept[item.file.location] = why
        reporter.on_file(Path(item.file.location), item.file.size)

    if token.is_cancelled():
        raise index._Cancelled
    now = remover.files_in(folder)
    unchanged = []
    for item in items:
        if now.get(PurePosixPath(item.file.path).name) == (item.file.size, item.file.modified):
            unchanged.append(item)
        else:
            keep(item, "changed or deleted on the phone meanwhile")

    unchanged.sort(key=lambda item: -item.file.size)  # what frees most comes first
    gone: list[BackedUpFile] = []
    for batch in _batches(unchanged):

        def check(on_other: bool, batch: list[BackedUpFile] = batch) -> list[bool]:
            return [
                _is_readable(i.on_other if on_other else i.in_library, i.checksum, token)
                for i in batch
            ]

        here, there = pool.submit(check, False), pool.submit(check, True)
        checked = list(zip(batch, here.result(), there.result(), strict=True))
        _check_still_there(plan.library, plan.other)
        good = []
        for item, fine_here, fine_there in checked:
            if fine_here and fine_there:
                good.append(item)
            else:
                bad = plan.other if fine_here else plan.library
                keep(item, f"damaged or unreadable copy in {bad}")
        for start in range(0, len(good), _FILES_PER_CALL):
            if token.is_cancelled():
                raise index._Cancelled
            part = good[start : start + _FILES_PER_CALL]
            left = remover.remove(folder, [item.file for item in part])
            for item in part:
                if item.file.location in left:
                    keep(item, left[item.file.location])
                    continue
                gone.append(item)
                result.deleted += 1
                result.freed_bytes += item.file.size
                reporter.on_file(Path(item.file.location), item.file.size)
            if remover.gave_up:
                raise PhoneError("Deleting failed several times in a row")

    # Count only what is really gone, whatever the phone said. One look per folder is enough.
    still_there = remover.files_in(folder) if gone else {}
    for item in gone:
        if PurePosixPath(item.file.path).name in still_there:
            result.deleted -= 1
            result.freed_bytes -= item.file.size
            result.kept[item.file.location] = "the phone did not delete it"
