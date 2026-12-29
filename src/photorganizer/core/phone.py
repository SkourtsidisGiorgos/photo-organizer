"""Import photos and videos straight from a phone connected with a USB cable.

The phone is read through ``gio``, the command-line tool of the desktop's own phone support, so
nothing extra has to be installed on Linux desktops that show phones in their file manager. The
phone is only ever read.

Three steps: :func:`find_phones`, :func:`scan_phone` (what is there, and what is new), and
:func:`import_from_phone`. The last one copies files to this computer in batches while the batch
before is being imported into the library with :mod:`photorganizer.core.importer`, which checks
every copy and recognises photos the library already has.

**What was imported before is not copied again.** Reading 100 GB from a phone to find that all of
it is in the library takes an hour, so each library remembers what it got from which phone. That
also keeps pictures the user deleted from the library from coming back with the next import.

**Listing a folder is slow** (about a minute for 6,000 files), and copying a file needs its
folder's list. The desktop keeps that list, but forgets it when a new photo appears on the phone,
and then reads all of it again for every single file. :class:`_Copier` notices, and has it read
once more instead.
"""

from __future__ import annotations

import contextlib
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Final, Protocol, TypeVar
from urllib.parse import quote, unquote, urlsplit

from photorganizer.core import history, records, templates
from photorganizer.core.busy import one_at_a_time
from photorganizer.core.importer import execute_import, plan_import
from photorganizer.core.index import CancellableToken, IndexDB, _null_token
from photorganizer.core.scan import STATE_DIR
from photorganizer.events import NULL_REPORTER, ProgressReporter, log_and_report
from photorganizer.models import MediaKind

logger = logging.getLogger(__name__)

#: How the desktop addresses phones: Android, then the two ways it offers iPhones.
_SCHEMES: Final = ("mtp://", "gphoto2://", "afc://")
_MOUNT_LINE = re.compile(r"^\s*Mount\(\d+\): (?P<name>.*) -> (?P<uri>\S+)$")
_VOLUME_LINE = re.compile(r"^\s*Volume\(\d+\): (?P<name>.*)$")
_ACTIVATION_LINE = re.compile(r"^\s*activation_root=(?P<uri>\S+)$")

#: Files are copied to this computer and imported in batches of about this size.
_BATCH_BYTES: Final = 4_000_000_000
_BATCH_FILES: Final = 1000
#: Never fill this computer's disk beyond this.
_KEEP_FREE: Final = 2_000_000_000
#: Give up on a file when nothing arrived for this many seconds.
_PATIENCE: Final = 150.0
#: Listing a folder with tens of thousands of photos can take minutes, but not this long.
_LIST_TIMEOUT: Final = 900.0
#: A file is slow when it takes this many seconds more than it would at 10 MB/s.
_SLOW_SECONDS: Final = 8.0
#: So many files in a row that can't be copied mean the phone is gone.
_MAX_FAILURES_IN_A_ROW: Final = 5

NOT_READY: Final = (
    "The phone is connected but doesn't share its files. Unlock it, tap its USB notification, and "
    "choose “File transfer”. If that doesn't help, unplug the cable and plug it in again."
)


class PhoneError(OSError):
    """The phone can't be read. The message says what to do."""


class PhoneSilentError(PhoneError):
    """The phone is still there but nothing comes from it any more. Trying again won't help."""


class PhoneCancelled(Exception):
    """The user stopped the job."""


@dataclass(frozen=True, slots=True)
class Phone:
    """A connected phone."""

    name: str
    uri: str

    @property
    def key(self) -> str:
        """Identifies the phone in a library's import history."""
        return re.sub(r"[^A-Za-z0-9._-]+", "_", urlsplit(self.uri).netloc or self.name) or "phone"


@dataclass(frozen=True, slots=True)
class PhoneGroup:
    """Files that belong together: where they are on a phone, and where they go."""

    key: str
    label: str
    #: Folders on the phone, without the storage's name.
    folders: tuple[str, ...]
    #: Folder template in the library, or ``None`` for the library's usual one.
    template: str | None = None
    #: Whether to suggest importing it.
    suggested: bool = True


_WHATSAPP = "Android/media/com.whatsapp/WhatsApp/Media"

#: The first match wins. "Other" takes what no group before it claims.
GROUPS: Final[tuple[PhoneGroup, ...]] = (
    PhoneGroup(
        "screenshots",
        "Screenshots",
        ("DCIM/Screenshots", "Pictures/Screenshots", "DCIM/ScreenRecorder", "Movies/ScreenRecords"),
        f"{templates.SCREENSHOTS_FOLDER}/{{year}}/{{month}}",
    ),
    PhoneGroup(
        "whatsapp",
        "WhatsApp",
        (
            f"{_WHATSAPP}/WhatsApp Images",
            f"{_WHATSAPP}/WhatsApp Video",
            f"{_WHATSAPP}/WhatsApp Animated Gifs",
            "Pictures/WhatsApp",
            "Movies/WhatsApp",
        ),
        f"{templates.CHATS_FOLDER}/WhatsApp/{{year}}",
        suggested=False,
    ),
    PhoneGroup(
        "viber",
        "Viber",
        ("Pictures/Viber", "Movies/Viber"),
        f"{templates.CHATS_FOLDER}/Viber/{{year}}",
        suggested=False,
    ),
    PhoneGroup(
        "messenger",
        "Messenger",
        ("Pictures/Messenger", "Movies/Messenger"),
        f"{templates.CHATS_FOLDER}/Messenger/{{year}}",
        suggested=False,
    ),
    PhoneGroup(
        "telegram",
        "Telegram",
        ("Pictures/Telegram", "Movies/Telegram"),
        f"{templates.CHATS_FOLDER}/Telegram/{{year}}",
        suggested=False,
    ),
    PhoneGroup("camera", "Camera", ("DCIM/Camera",)),
    PhoneGroup(
        "gopro",
        "GoPro and camera apps",
        ("Pictures/Image Sync", "Pictures/GoPro-Exports", "Movies/GoPro-Exports"),
    ),
    PhoneGroup("other", "Other apps", ("DCIM", "Pictures", "Movies"), suggested=False),
)
#: Camera folders with a counter in their name, as on iPhones: DCIM/100APPLE.
_NUMBERED_CAMERA = re.compile(r"^DCIM/\d{3}[^/]*/")


@dataclass(frozen=True, slots=True)
class PhoneFile:
    """One photo or video on the phone."""

    path: str
    """Relative to the storage it is on, such as ``DCIM/Camera/IMG_1.jpg``."""
    size: int
    modified: int
    #: The storage's name, which depends on the phone's language. iPhones have none.
    storage: str = ""

    @property
    def location(self) -> str:
        """The full path on the phone."""
        return _join(self.storage, self.path)


@dataclass(slots=True)
class GroupScan:
    """What :func:`scan_phone` found of one group."""

    group: PhoneGroup
    new: list[PhoneFile] = field(default_factory=list)
    imported_before: int = 0

    @property
    def new_bytes(self) -> int:
        return sum(f.size for f in self.new)


class _Grouped(Protocol):
    @property
    def group(self) -> PhoneGroup: ...


_HasGroup = TypeVar("_HasGroup", bound=_Grouped)


@dataclass(slots=True)
class PhoneScan:
    """What is on the phone, by group. Groups without files are left out."""

    phone: Phone
    library: Path
    groups: list[GroupScan] = field(default_factory=list)
    complete: bool = True


@dataclass(slots=True)
class PhoneImportResult:
    """Outcome of :func:`import_from_phone`."""

    imported: int = 0
    #: Copied from the phone, but the library had the same content.
    already_in_library: int = 0
    total_bytes: int = 0
    duration_seconds: float = 0.0
    cancelled: bool = False
    #: ``{path on the phone: why it isn't in the library}``
    failed: dict[str, str] = field(default_factory=dict)
    #: Why the import ended early, if it did.
    stopped: str | None = None


# --- Talking to the phone ------------------------------------------------------------------


def _join(*parts: str) -> str:
    return "/".join(part for part in parts if part)


#: Calls the user cancelled, which are left to end by themselves. See :func:`_gio`.
_abandoned: list[subprocess.Popen[str]] = []


def _wait_for_abandoned(token: CancellableToken) -> None:
    """The phone does one thing at a time, so what was cancelled has to end first."""
    until = time.monotonic() + _LIST_TIMEOUT
    while _abandoned:
        if _abandoned[0].poll() is not None or time.monotonic() > until:
            _abandoned.pop(0)
        elif token.is_cancelled():
            raise PhoneCancelled
        else:
            time.sleep(0.1)


def _gio(
    *args: str,
    token: CancellableToken = _null_token,
    watch: Path | None = None,
    timeout: float | None = None,
) -> str:
    """Run ``gio`` and return its output.

    ``watch`` is the file being written: when it stops growing for :data:`_PATIENCE` seconds,
    the call is given up. Raises :class:`PhoneError`, or :class:`PhoneCancelled`.

    Cancelling returns at once but lets the call end by itself. Cutting it off can leave the
    phone's connection stuck until the cable is unplugged.
    """
    if token.is_cancelled():
        raise PhoneCancelled
    _wait_for_abandoned(token)
    try:
        process = subprocess.Popen(
            ["gio", *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "LC_ALL": "C.UTF-8"},
        )
    except OSError as exc:
        raise PhoneError(
            "This computer can't read phones: the program “gio” is missing (on Ubuntu and "
            "Debian it is in the package libglib2.0-bin)."
        ) from exc
    started = changed = time.monotonic()
    size = -1
    while True:
        try:
            out, err = process.communicate(timeout=0.2)
            break
        except subprocess.TimeoutExpired:
            now = time.monotonic()
            if watch is not None:
                with contextlib.suppress(OSError):
                    if (current := watch.stat().st_size) != size:
                        size, changed = current, now
            given_up = (watch is not None and now - changed > _PATIENCE) or (
                timeout is not None and now - started > timeout
            )
            if given_up:
                process.kill()
                process.communicate()
                raise PhoneSilentError("The phone stopped answering.") from None
            if token.is_cancelled():
                # Someone has to read its output, or it would wait forever to write it.
                threading.Thread(target=process.communicate, daemon=True).start()
                _abandoned.append(process)
                raise PhoneCancelled from None
    if process.returncode != 0:
        lines = [line for line in err.strip().splitlines() if line]
        raise PhoneError(lines[-1].removeprefix("gio: ") if lines else "The phone can't be read.")
    return out


@dataclass(frozen=True, slots=True)
class _Entry:
    name: str
    is_folder: bool
    size: int
    modified: int


def _address(phone: Phone, path: str) -> str:
    return phone.uri.rstrip("/") + "/" + quote(path)


def _list(phone: Phone, path: str, token: CancellableToken = _null_token) -> list[_Entry]:
    """The files and folders in a folder on the phone."""
    address = _address(phone, path)
    out = _gio(
        "list", "-l", "-u", "-a", "time::modified", address, token=token, timeout=_LIST_TIMEOUT
    )
    entries = []
    for line in out.splitlines():
        # The address is percent-encoded, so no file name can contain the separators.
        location, size, kind, *attributes = line.split("\t")
        modified = re.search(r"time::modified=(\d+)", " ".join(attributes))
        entries.append(
            _Entry(
                name=unquote(location.rstrip("/").rpartition("/")[2]),
                is_folder=kind == "(directory)",
                size=int(size),
                modified=int(modified.group(1)) if modified else 0,
            )
        )
    return entries


def find_phones() -> list[Phone]:
    """Every phone that is connected, whether or not it shares its files yet."""
    out = _gio("mount", "--list", "--detail", timeout=20)
    found: dict[str, str] = {}
    name = ""
    for line in out.splitlines():
        if match := _VOLUME_LINE.match(line):
            name = match["name"]
        elif match := _ACTIVATION_LINE.match(line):
            if match["uri"].startswith(_SCHEMES):
                found.setdefault(match["uri"], name)
        elif (match := _MOUNT_LINE.match(line)) and match["uri"].startswith(_SCHEMES):
            found.setdefault(match["uri"], match["name"])
    return [Phone(name=name or "Phone", uri=uri) for uri, name in found.items()]


def _connect(phone: Phone, token: CancellableToken) -> list[str]:
    """Open the phone and return the names of its storages. Raises if it shares nothing.

    iPhones have no storages but show their folders directly; the name is empty then.
    """
    try:
        storages = _list(phone, "", token)
    except PhoneError:
        logger.info("Connecting to %s", phone.name)
        try:
            _gio("mount", phone.uri, token=token, timeout=60)
            storages = _list(phone, "", token)
        except PhoneError as exc:
            logger.info("Cannot connect to %s: %s", phone.name, exc)
            raise PhoneError(NOT_READY) from exc
    names = [e.name for e in storages if e.is_folder]
    if not names:
        raise PhoneError(NOT_READY)
    return [""] if "DCIM" in names else names


# --- Import history ------------------------------------------------------------------------


def _history_path(library: Path, phone: Phone) -> Path:
    return library / STATE_DIR / "phones" / f"{phone.key}.jsonl"


@dataclass(frozen=True, slots=True)
class ImportRecord:
    """What a library remembers about a file it got from a phone."""

    size: int
    modified: int
    #: The content's checksum in hex, and the storage it was on. Not in the oldest records.
    checksum: str | None = None
    storage: str | None = None


def remember_imported(
    library: Path, phone: Phone, files: Sequence[tuple[PhoneFile, bytes | None]]
) -> None:
    """Record that these files, given with their checksums, are in the library.

    The next import leaves them out, and :mod:`photorganizer.core.phone_space` can tell which
    backup belongs to which file on the phone.
    """
    records.append(
        _history_path(library, phone),
        (
            _to_line(
                file.path,
                ImportRecord(
                    file.size,
                    file.modified,
                    checksum.hex() if checksum is not None else None,
                    file.storage,
                ),
            )
            for file, checksum in files
        ),
    )


def _to_line(path: str, record: ImportRecord) -> dict[str, object]:
    return {"path": path, **asdict(record)}


def read_history(library: Path, phone: Phone) -> dict[str, ImportRecord]:
    """Everything ``library`` ever got from ``phone``: ``{path on the phone: record}``."""
    return _read_records(_history_path(library, phone))


def _read_records(file: Path) -> dict[str, ImportRecord]:
    known: dict[str, ImportRecord] = {}
    # A line cut off by a crash only means that this file is copied once more.
    for record in records.read(file):
        checksum, storage = record.get("checksum"), record.get("storage")
        with contextlib.suppress(ValueError, KeyError):
            known[str(record["path"])] = ImportRecord(
                int(str(record["size"])),
                int(str(record["modified"])),
                str(checksum) if checksum is not None else None,
                str(storage) if storage is not None else None,
            )
    return known


def copy_missing_records(source: Path, dest: Path) -> int:
    """Tell the library at ``dest`` what the one at ``source`` got from phones.

    Either drive can then take over if the other one fails. A file that ``source`` has and ``dest``
    lacks is left out: its record would keep it from being imported there. One that neither has
    was deleted, and its record keeps it from coming back. The oldest records don't say which file
    they are about, so they wait until ``dest`` has everything. Goes by the indexes, which must be
    up to date. Returns the number of new records. Raises ``OSError``.
    """
    added = 0
    only_in_source: set[str] | None = None
    for file in sorted((source / STATE_DIR / "phones").glob("*.jsonl")):
        target = dest / STATE_DIR / "phones" / file.name
        known = _read_records(target)
        missing = {
            path: record
            for path, record in _read_records(file).items()
            if (old := known.get(path)) is None
            or (old.modified, old.checksum is not None)
            < (record.modified, record.checksum is not None)
        }
        if not missing:
            continue
        if only_in_source is None:
            only_in_source = _checksums(source) - _checksums(dest)
        lines = [
            _to_line(path, record)
            for path, record in missing.items()
            if (record.checksum not in only_in_source if record.checksum else not only_in_source)
        ]
        records.append(target, lines)
        added += len(lines)
    return added


def _checksums(root: Path) -> set[str]:
    with IndexDB(root) as db:
        return {entry.digest.hex() for entry in db.get_all_entries()}


def imported_groups(library: Path) -> set[str]:
    """The keys of the groups that ``library`` ever got files of, from any phone."""
    found = set()
    for file in (library / STATE_DIR / "phones").glob("*.jsonl"):
        with contextlib.suppress(OSError):
            for path in _read_records(file):
                if (group := _group_of(path)) is not None:
                    found.add(group.key)
    return found


def is_unchanged(file: PhoneFile, record: ImportRecord | None) -> bool:
    """Whether ``file`` is still the one that was imported."""
    if record is None:
        return False
    # Phones give local times, so all of them shift when a clock change or a trip moves the zone.
    return record.size == file.size and (file.modified - record.modified) % 900 == 0


# --- Scan ----------------------------------------------------------------------------------


def _group_of(path: str) -> PhoneGroup | None:
    """The group for a path without the storage's name."""
    camera = next(g for g in GROUPS if g.key == "camera")
    if _NUMBERED_CAMERA.match(path):
        return camera
    for group in GROUPS:
        if any(path.startswith(folder + "/") for folder in group.folders):
            return group
    return None


def walk_media(
    phone: Phone,
    *,
    reporter: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> Iterator[tuple[PhoneGroup, PhoneFile]]:
    """Every photo and video on the phone with its group.

    Hidden folders (trash, thumbnails) are skipped, and so are downloads and documents. Raises
    :class:`PhoneError` if the phone can't be read, and :class:`PhoneCancelled`.
    """
    token = is_cancelled if is_cancelled is not None else _null_token
    tops = {folder.partition("/")[0] for group in GROUPS for folder in group.folders} - {"Android"}

    def walk(storage: str, folder: str) -> Iterator[tuple[PhoneGroup, PhoneFile]]:
        for entry in _list(phone, _join(storage, folder), token):
            path = f"{folder}/{entry.name}"
            if entry.name.startswith("."):
                continue
            if entry.is_folder:
                yield from walk(storage, path)
            elif (
                entry.size > 0
                and MediaKind.from_suffix(PurePosixPath(path).suffix) is not None
                and (group := _group_of(path)) is not None
            ):
                yield group, PhoneFile(path, entry.size, entry.modified, storage)

    for storage in _connect(phone, token):
        log_and_report(
            logger,
            reporter,
            logging.INFO,
            f"Reading the list of files on {phone.name}. With thousands of photos this takes "
            "a minute or two.",
        )
        present = {e.name for e in _list(phone, storage, token) if e.is_folder}
        for top in sorted(tops & present):
            yield from walk(storage, top)
        if "Android" in present:
            names: set[str] = set()
            with contextlib.suppress(PhoneError):  # WhatsApp isn't installed
                names = {e.name for e in _list(phone, _join(storage, _WHATSAPP), token)}
            for folder in ("WhatsApp Images", "WhatsApp Video", "WhatsApp Animated Gifs"):
                if folder in names:
                    yield from walk(storage, f"{_WHATSAPP}/{folder}")


def in_order(groups: Iterable[_HasGroup]) -> list[_HasGroup]:
    """The camera first, other apps last."""
    order = {"camera": 0, "other": 2}
    return sorted(groups, key=lambda g: order.get(g.group.key, 1))


def scan_phone(
    phone: Phone,
    library: Path,
    *,
    again: bool = False,
    reporter: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> PhoneScan:
    """List the photos and videos on the phone and tell new ones from those imported before.

    ``again`` treats everything as new. See :func:`walk_media` for what is left out. Raises
    :class:`PhoneError` if the phone can't be read.
    """
    scan = PhoneScan(phone, library)
    known = {} if again else read_history(library, phone)
    found = {group.key: GroupScan(group) for group in GROUPS}
    try:
        for group, file in walk_media(phone, reporter=reporter, is_cancelled=is_cancelled):
            if is_unchanged(file, known.get(file.path)):
                found[group.key].imported_before += 1
            else:
                found[group.key].new.append(file)
    except PhoneCancelled:
        scan.complete = False
    scan.groups = in_order(g for g in found.values() if g.new or g.imported_before)
    return scan


# --- Copying -------------------------------------------------------------------------------


@dataclass(slots=True)
class _Batch:
    template: str
    files: list[PhoneFile]
    folder: Path
    copied: list[PhoneFile] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)


class _Stoppable:
    """Cancelled when the user cancels, or when the other half of the import has ended."""

    def __init__(self, token: CancellableToken) -> None:
        self._token = token
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def is_cancelled(self) -> bool:
        return self._stop.is_set() or self._token.is_cancelled()


class _Copier:
    """Copies files off the phone, and keeps the desktop's folder lists fresh."""

    def __init__(
        self,
        phone: Phone,
        leftovers: dict[str, Path],
        reporter: ProgressReporter,
        token: CancellableToken,
    ) -> None:
        self._phone = phone
        self._leftovers = leftovers
        self._reporter = reporter
        self._token = token
        self._slow = 0
        self._just_listed = False

    def copy(self, file: PhoneFile, dest: Path) -> None:
        """Copy one file. Raises :class:`PhoneError`, or :class:`PhoneCancelled`."""
        if self._token.is_cancelled():
            raise PhoneCancelled
        dest.parent.mkdir(parents=True, exist_ok=True)
        leftover = self._leftovers.pop(file.location, None)
        if leftover is not None and leftover.is_file():
            stat = leftover.stat()
            # The time is set last, so with both right the copy was complete.
            if (stat.st_size, int(stat.st_mtime)) == (file.size, file.modified):
                leftover.replace(dest)
                return
        started = time.monotonic()
        try:
            self._fetch(file, dest)
        except PhoneSilentError:
            raise
        except PhoneError:
            self._read_list_again(file)
            self._fetch(file, dest)
        self._watch_speed(file, time.monotonic() - started)

    def _fetch(self, file: PhoneFile, dest: Path) -> None:
        try:
            _gio(
                "copy",
                _address(self._phone, file.location),
                str(dest),
                token=self._token,
                watch=dest,
            )
            size = dest.stat().st_size
            # Android can't tell sizes from 4 GB on, and reports the largest number it has.
            if size != file.size and not (file.size >= 0xFFFFFFFF and size >= file.size):
                raise PhoneError(f"Only {size:,} of {file.size:,} bytes arrived.")
            os.utime(dest, (file.modified, file.modified))
        except BaseException:
            dest.unlink(missing_ok=True)
            raise

    def _watch_speed(self, file: PhoneFile, seconds: float) -> None:
        if seconds <= _SLOW_SECONDS + file.size / 10_000_000:
            self._slow, self._just_listed = 0, False
            return
        self._slow += 1
        # If the fresh list didn't help, the phone is slow for another reason.
        if self._slow >= 2 and not self._just_listed:
            self._read_list_again(file)
            self._slow, self._just_listed = 0, True

    def _read_list_again(self, file: PhoneFile) -> None:
        folder = str(PurePosixPath(file.location).parent)
        log_and_report(
            logger, self._reporter, logging.INFO, f"Reading the phone's list of {folder} again"
        )
        with contextlib.suppress(PhoneError):
            _list(self._phone, folder, self._token)


def _make_batches(
    selected: Sequence[tuple[str, Sequence[PhoneFile]]], staging: Path, limit: int
) -> Iterator[_Batch]:
    """Split the files into batches, keeping the parts of one shot (RAW and JPG) together."""
    run = int(time.time())
    number = 0
    for template, files in selected:
        batch: list[PhoneFile] = []
        size = 0
        previous = ""
        for file in sorted(files, key=lambda f: str(PurePosixPath(f.location).with_suffix(""))):
            shot = str(PurePosixPath(file.location).with_suffix(""))
            full = size + file.size > limit or len(batch) >= _BATCH_FILES
            if batch and full and shot != previous:
                yield _Batch(template, batch, staging / f"{run}-{number:04d}")
                number += 1
                batch, size = [], 0
            batch.append(file)
            size += file.size
            previous = shot
        if batch:
            yield _Batch(template, batch, staging / f"{run}-{number:04d}")
            number += 1


def default_staging() -> Path:
    """Where files from a phone wait until they are in the library."""
    cache = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(cache) / "photorganizer" / "phone"


def _collect_leftovers(staging: Path, waiting: Path) -> dict[str, Path]:
    """Files an interrupted import had copied already: ``{path on the phone: local copy}``."""
    if staging.is_dir():
        waiting.mkdir(exist_ok=True)
        for batch in list(staging.iterdir()):
            batch.replace(waiting / batch.name)
    if not waiting.is_dir():
        return {}
    return {
        path.relative_to(batch).as_posix(): path
        for batch in waiting.iterdir()
        for path in batch.rglob("*")
        if path.is_file()
    }


@one_at_a_time("an import from the phone", "scan.library")
def import_from_phone(
    scan: PhoneScan,
    groups: Sequence[str],
    *,
    template: str = templates.DEFAULT_TEMPLATE,
    pair_companions: bool = True,
    staging: Path | None = None,
    reporter: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> PhoneImportResult:
    """Copy the new files of the chosen ``groups`` (their keys) into the library.

    Progress counts files as they arrive from the phone. Whatever happens, files that made it
    into the library stay and are remembered; files that were only copied to this computer are
    used by the next import. Raises what :func:`~photorganizer.core.importer.plan_import` and
    :func:`~photorganizer.core.importer.execute_import` raise about the library.
    """
    user = is_cancelled if is_cancelled is not None else _null_token
    token = _Stoppable(user)
    result = PhoneImportResult()
    started = time.time()
    selected = [
        (g.group.template or template, g.new)
        for g in scan.groups
        if g.group.key in groups and g.new
    ]
    files = [f for _, new in selected for f in new]
    reporter.on_start(len(files), sum(f.size for f in files))
    if not files:
        return result

    home = (staging or default_staging()) / scan.phone.key
    work, waiting = home / "batches", home / "waiting"
    home.mkdir(parents=True, exist_ok=True)
    leftovers = _collect_leftovers(work, waiting)
    limit = int(min(_BATCH_BYTES, (shutil.disk_usage(home).free - _KEEP_FREE) / 3))
    if limit <= 0:
        raise PhoneError(
            "This computer's disk is almost full. Importing from a phone needs a few GB of free "
            f"space for a short time, in {home}."
        )
    batches: queue.Queue[_Batch | BaseException | None] = queue.Queue(maxsize=1)
    copier = _Copier(scan.phone, leftovers, reporter, token)

    def hand_over(item: _Batch | BaseException | None) -> None:
        while not token.is_cancelled():
            with contextlib.suppress(queue.Full):
                batches.put(item, timeout=0.2)
                return

    def copy_all() -> None:
        try:
            for batch in _make_batches(selected, work, limit):
                _copy_batch(batch, copier, reporter, hand_over)
        except PhoneCancelled:
            pass
        except Exception as exc:
            hand_over(exc)
        else:
            hand_over(None)

    thread = threading.Thread(target=copy_all, name="phone-copy", daemon=True)
    thread.start()
    try:
        while not user.is_cancelled():
            try:
                item = batches.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                break
            if isinstance(item, BaseException):
                result.stopped = str(item)
                logger.info("Phone import stopped", exc_info=item)
                break
            _import_batch(item, scan, result, pair_companions, token)
    finally:
        token.stop()
        thread.join()

    result.cancelled = user.is_cancelled()
    result.duration_seconds = time.time() - started
    if not (result.cancelled or result.stopped):  # else the next import uses what is there
        shutil.rmtree(home, ignore_errors=True)
    log_and_report(
        logger,
        reporter,
        logging.WARNING if result.failed or result.stopped else logging.INFO,
        f"Phone import {'stopped' if result.cancelled or result.stopped else 'done'}: "
        f"{result.imported} imported, {result.already_in_library} already in the library, "
        f"{len(result.failed)} failed." + (f" {result.stopped}" if result.stopped else ""),
    )
    if result.imported or result.failed:
        text = f"{history.count(result.imported)} copied from {scan.phone.name}."
        if result.failed:
            text += f" {history.count(len(result.failed))} failed."
        if result.cancelled or result.stopped:
            text += " Stopped before the end."
        problem = bool(result.failed or result.stopped)
        history.note(text, scan.library, problem=problem)
    return result


def _copy_batch(
    batch: _Batch,
    copier: _Copier,
    reporter: ProgressReporter,
    hand_over: Callable[[_Batch], None],
) -> None:
    """Copy one batch to this computer and hand it over, even if the phone goes away midway."""
    free = shutil.disk_usage(batch.folder.parent.parent).free
    if free < _KEEP_FREE + max(f.size for f in batch.files):
        raise PhoneError("This computer's disk is almost full.")
    in_a_row = 0
    for file in batch.files:
        try:
            copier.copy(file, batch.folder / file.location)
        except PhoneError as exc:
            batch.failed[file.location] = str(exc)
            in_a_row += 1
            if in_a_row >= _MAX_FAILURES_IN_A_ROW or isinstance(exc, PhoneSilentError):
                hand_over(batch)
                raise PhoneError(
                    "The phone stopped sending files. Unlock it, check the cable, and start "
                    "again: it continues where it stopped."
                ) from exc
        else:
            in_a_row = 0
            batch.copied.append(file)
        reporter.on_file(Path(file.location), file.size)
    hand_over(batch)


def _import_batch(
    batch: _Batch,
    scan: PhoneScan,
    result: PhoneImportResult,
    pair_companions: bool,
    token: CancellableToken,
) -> None:
    result.failed.update(batch.failed)
    if not batch.copied:
        return
    plan = plan_import(
        batch.folder,
        scan.library,
        template=batch.template,
        pair_companions=pair_companions,
        is_cancelled=token,
    )
    if not plan.complete:
        return
    outcome = execute_import(plan, is_cancelled=token, in_history=False)
    errors = {f.source: f.error for f in outcome.failed_files}
    errors.update(dict.fromkeys(plan.scan_failures, "Could not be read"))
    by_path = {f.location: f for f in batch.copied}
    done = []
    for item in plan.items:
        path = item.source.relative_to(batch.folder).as_posix()
        if item.source in errors:
            continue
        if outcome.cancelled and item.classification == "new" and not item.dest.is_file():
            continue
        done.append((by_path[path], item.digest))
        if item.classification == "new":
            result.imported += 1
        else:
            result.already_in_library += 1
    for source, error in errors.items():
        result.failed[source.relative_to(batch.folder).as_posix()] = error
    remember_imported(scan.library, scan.phone, done)
    result.total_bytes += sum(f.size for f, _checksum in done)
    if len(done) == len(batch.copied):
        shutil.rmtree(batch.folder)
