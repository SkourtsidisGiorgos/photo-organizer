"""Find photos that look the same without being the same file.

Two kinds, told apart because they need different care:

* **copies**: one picture in several versions, such as a photo and what WhatsApp made of it;
* **series**: photos of one view, taken within seconds of each other.

Each picture is shrunk to 64x64 grey dots and 8x8 colours, its "look". Two looks are compared by
correlation, which ignores small differences in brightness and compression. The limits come from
a real library of 14,000 pictures. Copies sent by chat apps score 0.996 and more. But two
screenshots of one app can come close to that and still say different things, so what is found
here is a suggestion for a person to look at, never something to delete unseen.

Looks are kept in ``<root>/.photorganizer/looks.sqlite3`` by checksum, so only the first run has to
read every picture. Videos and RAW files are left out.
"""

from __future__ import annotations

import contextlib
import io
import logging
import sqlite3
from collections import deque
from collections.abc import Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import cv2
import numpy as np
from PIL import Image, ImageOps

from photorganizer.core import index, remove
from photorganizer.core.busy import one_at_a_time
from photorganizer.core.dedupe import GroupSelection, MemberInfo, ReviewGroup
from photorganizer.core.index import CancellableToken, IndexEntry
from photorganizer.core.scan import STATE_DIR
from photorganizer.events import NULL_REPORTER, ProgressReporter, log_and_report
from photorganizer.models import IMAGE_FORMATS

logger = logging.getLogger(__name__)

COPIES: Final = "Same picture"
SERIES: Final = "Taken within seconds"

_FILE_NAME: Final = "looks.sqlite3"
#: Raise it when looks are made differently, so that old ones are redone.
_LOOK_VERSION: Final = 1
_SIDE: Final = 64
_COLOURS: Final = 8

#: Limits for "the same picture": correlation, colour difference (0-255), and proportions.
_COPY_MATCH: Final = 0.995
_COPY_COLOUR: Final = 4.0
_COPY_SHAPE: Final = 0.03
#: Limits for "the same view". Only for photos whose camera wrote down the time.
_SERIES_SECONDS: Final = 30.0
_SERIES_MATCH: Final = 0.90
_SERIES_COLOUR: Final = 20.0
#: Pictures with less contrast than this (a black frame, a blank page) all look alike.
_MIN_CONTRAST: Final = 8.0

_WORKERS: Final = 4
_ROWS_AT_ONCE: Final = 1024
_COMMIT_EVERY: Final = 200


@dataclass(frozen=True, slots=True)
class Look:
    """What is compared, and what decides which picture of a group is the best."""

    width: int
    height: int
    sharpness: float
    grey: bytes
    colours: bytes


@dataclass(slots=True)
class SimilarReport:
    """The result of :func:`find_similar`."""

    #: The best picture comes first in each group. ``note`` is :data:`COPIES` or :data:`SERIES`.
    groups: list[ReviewGroup] = field(default_factory=list)
    pictures: int = 0
    unreadable: int = 0
    complete: bool = True


def _look_at(data: bytes) -> Look:
    """Raises whatever Pillow raises for a file that isn't a picture."""
    with Image.open(io.BytesIO(data)) as opened:
        width, height = opened.size
        opened.draft("RGB", (512, 512))  # JPEGs: decode only as much as is needed
        img = ImageOps.exif_transpose(opened).convert("RGB")
    if (img.width > img.height) != (width > height):
        width, height = height, width
    grey = img.convert("L")
    small = np.asarray(grey.resize((_SIDE, _SIDE), Image.Resampling.BOX))
    colours = np.asarray(img.resize((_COLOURS, _COLOURS), Image.Resampling.BOX))
    grey.thumbnail((512, 512))
    sharpness = float(cv2.Laplacian(np.asarray(grey), cv2.CV_64F).var())
    return Look(width, height, sharpness, small.tobytes(), colours.tobytes())


class _Looks:
    """The saved looks of a library."""

    def __init__(self, root: Path) -> None:
        #: Not written yet. Written one by one, they would keep other searches out of the file.
        self._new: list[tuple[object, ...]] = []
        self._path = root / STATE_DIR / _FILE_NAME
        try:
            self._db = self._open()
        except sqlite3.DatabaseError as exc:
            logger.warning("Starting over with %s: %s", self._path, exc)
            self._path.unlink(missing_ok=True)
            self._db = self._open()

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(self._path)
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] != _LOOK_VERSION:
                db.execute("DROP TABLE IF EXISTS looks")
                db.execute(f"PRAGMA user_version = {_LOOK_VERSION}")
            db.execute(
                "CREATE TABLE IF NOT EXISTS looks (digest BLOB PRIMARY KEY, width INTEGER, "
                "height INTEGER, sharpness REAL, grey BLOB, colours BLOB) WITHOUT ROWID"
            )
        except sqlite3.DatabaseError:
            db.close()
            raise
        return db

    def __enter__(self) -> _Looks:
        return self

    def __exit__(self, *_exc: object) -> None:
        with contextlib.suppress(sqlite3.Error):
            self.commit()
        self._db.close()

    def load(self) -> dict[bytes, Look]:
        rows = self._db.execute("SELECT digest, width, height, sharpness, grey, colours FROM looks")
        return {row[0]: Look(*row[1:]) for row in rows}

    def save(self, digest: bytes, look: Look) -> None:
        self._new.append((digest, look.width, look.height, look.sharpness, look.grey, look.colours))

    def commit(self) -> None:
        self._db.executemany("INSERT OR REPLACE INTO looks VALUES (?, ?, ?, ?, ?, ?)", self._new)
        self._db.commit()
        self._new.clear()


def _read_looks(
    root: Path,
    entries: Sequence[IndexEntry],
    report: SimilarReport,
    reporter: ProgressReporter,
    token: CancellableToken,
) -> dict[bytes, Look]:
    """The look of every picture, by checksum. Reads only those that aren't saved yet."""
    with _Looks(root) as saved:
        looks = saved.load()
        missing = {e.digest: e for e in entries if e.digest not in looks}
        todo = sorted(missing.values(), key=lambda e: e.relative_path)
        reporter.on_start(len(todo), sum(e.size for e in todo))
        waiting: deque[tuple[IndexEntry, Future[Look]]] = deque()
        done = 0

        def take_first() -> None:
            nonlocal done
            entry, future = waiting.popleft()
            try:
                look = future.result()
            except Exception as exc:  # Pillow raises almost anything for a broken file
                logger.info("Can't look at %s: %s", entry.relative_path, exc)
                report.unreadable += 1
            else:
                looks[entry.digest] = look
                saved.save(entry.digest, look)
                done += 1
                if done % _COMMIT_EVERY == 0:
                    saved.commit()
            reporter.on_file(root / entry.relative_path, entry.size)

        # One thread reads, in the order of the folders, as that is what hard disks are good at.
        with ThreadPoolExecutor(_WORKERS, thread_name_prefix="look") as pool:
            for entry in todo:
                if token.is_cancelled():
                    report.complete = False
                    break
                try:
                    data = (root / entry.relative_path).read_bytes()
                except OSError as exc:
                    logger.warning("Cannot read %s: %s", entry.relative_path, exc)
                    report.unreadable += 1
                    reporter.on_file(root / entry.relative_path, entry.size)
                    continue
                waiting.append((entry, pool.submit(_look_at, data)))
                if len(waiting) >= _WORKERS * 3:
                    take_first()
            while waiting:
                take_first()
    return looks


def _normalised(pictures: np.ndarray[Any, Any]) -> np.ndarray[Any, Any]:
    """Rows whose dot product is their correlation."""
    rows = pictures.astype(np.float32)
    rows -= rows.mean(axis=1, keepdims=True)
    rows /= np.maximum(np.linalg.norm(rows, axis=1, keepdims=True), 1e-6)
    return rows


def _candidates(
    grey: np.ndarray[Any, Any], token: CancellableToken
) -> Iterator[tuple[int, np.ndarray[Any, Any]]]:
    """For each picture, the later ones that may look like it, judged by 16x16 dots."""
    count = len(grey)
    step = _SIDE // 16
    coarse = grey.reshape(count, 16, step, 16, step).mean(axis=(2, 4)).reshape(count, -1)
    rows = _normalised(coarse)
    for start in range(0, count, _ROWS_AT_ONCE):
        if token.is_cancelled():
            return
        block = rows[start : start + _ROWS_AT_ONCE] @ rows[start:].T
        for i, match in enumerate(block >= _SERIES_MATCH):
            found = np.flatnonzero(match[i + 1 :])
            if len(found):
                yield start + i, found + start + i + 1


def _seconds(entry: IndexEntry) -> float:
    """When the camera says the photo was taken, or not-a-number."""
    if entry.date_source != "exif" or entry.taken_at is None:
        return float("nan")
    return entry.taken_at.timestamp()


def _group(
    entries: Sequence[IndexEntry], looks: Sequence[Look], token: CancellableToken
) -> list[tuple[str, list[int]]]:
    """Groups of positions in ``entries``, which has the best pictures first.

    Every member looks like the first one of its group, not just like some other member. Else a
    slow pan would become one group, from the first view to the last.
    """
    count = len(entries)
    if count < 2:
        return []
    grey = np.frombuffer(b"".join(look.grey for look in looks), np.uint8).reshape(count, -1)
    colours = (
        np.frombuffer(b"".join(look.colours for look in looks), np.uint8)
        .reshape(count, -1)
        .astype(np.int16)
    )
    shape = np.array([look.width / max(look.height, 1) for look in looks])
    taken = np.array([_seconds(entry) for entry in entries])
    has_contrast = grey.std(axis=1) >= _MIN_CONTRAST

    def compare(
        first: int, others: np.ndarray[Any, Any]
    ) -> tuple[np.ndarray[Any, Any], np.ndarray[Any, Any]]:
        """Which of ``others`` are copies of ``first``, and which are of the same series."""
        rows = _normalised(grey[np.concatenate(([first], others))])
        match = rows[1:] @ rows[0]
        colour = np.abs(colours[others] - colours[first]).mean(axis=1)
        same_shape = np.abs(shape[others] / shape[first] - 1) <= _COPY_SHAPE
        copies = (match >= _COPY_MATCH) & (colour <= _COPY_COLOUR) & same_shape
        with np.errstate(invalid="ignore"):  # not-a-number is never close to anything
            close = np.abs(taken[others] - taken[first]) <= _SERIES_SECONDS
        series = close & (match >= _SERIES_MATCH) & (colour <= _SERIES_COLOUR) & same_shape
        return others[copies], others[series & ~copies]

    pairs = []
    for first, others in _candidates(grey, token):
        others = others[has_contrast[others]]
        if has_contrast[first] and len(others):
            pairs.append((first, *compare(first, others)))

    # Copies first, so that a photo in a series brings its copies along.
    groups: dict[int, list[int]] = {}
    used = np.zeros(count, dtype=bool)
    for first, copies, _series in pairs:
        members = copies[~used[copies]]
        if not used[first] and len(members):
            used[members] = True
            groups[first] = [first, *(int(m) for m in members)]
    in_series: set[int] = set()
    for first, _copies, series in pairs:
        members = series[~used[series]]
        if not used[first] and len(members):
            used[members] = True
            in_series.add(first)
            group = groups.setdefault(first, [first])
            for member in members:
                group += groups.pop(int(member), [int(member)])
    return [(SERIES if first in in_series else COPIES, m) for first, m in groups.items()]


def _member(root: Path, entry: IndexEntry, look: Look) -> MemberInfo:
    taken = entry.taken_at or datetime.fromtimestamp(entry.mtime_ns / 1e9, UTC).replace(tzinfo=None)
    return MemberInfo(
        path=root / entry.relative_path,
        size=entry.size,
        dimensions=(look.width, look.height),
        taken=taken,
        date_source=entry.date_source or "filesystem",
    )


def find_similar(
    root: Path,
    *,
    within: Path | None = None,
    reporter: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> SimilarReport:
    """Find groups of pictures that look alike in the library at ``root``. Deletes nothing.

    ``within`` looks only at a folder of the library. The best picture is the one with the most
    dots, then the sharpest. Cancelling keeps what was read, for the next time.
    """
    token = is_cancelled if is_cancelled is not None else index._null_token
    report = SimilarReport()
    index.update(root, progress=reporter, is_cancelled=token)
    if token.is_cancelled():
        report.complete = False
        return report
    with index.IndexDB(root) as db:
        entries = [
            e for e in db.get_all_entries() if Path(e.relative_path).suffix.lower() in IMAGE_FORMATS
        ]
    if within is not None and within != root:
        entries = [e for e in entries if (root / e.relative_path).is_relative_to(within)]
    report.pictures = len(entries)
    looks = _read_looks(root, entries, report, reporter, token)
    if not report.complete:
        return report

    def quality(entry: IndexEntry) -> tuple[int, float, int, str]:
        look = looks[entry.digest]
        return (-look.width * look.height, -look.sharpness, -entry.size, entry.relative_path)

    entries = sorted((e for e in entries if e.digest in looks), key=quality)
    found = _group(entries, [looks[e.digest] for e in entries], token)
    if token.is_cancelled():
        report.complete = False
        return report
    report.groups = [
        ReviewGroup(
            members=[_member(root, entries[i], looks[entries[i].digest]) for i in positions],
            suggested_keeper=0,
            confidence=1.0 if note == COPIES else 0.5,
            note=note,
        )
        for note, positions in found
    ]
    report.groups.sort(key=lambda g: (g.note != COPIES, -g.total_bytes))
    log_and_report(
        logger,
        reporter,
        logging.INFO,
        f"Looked at {report.pictures:,} picture(s): {len(report.groups):,} group(s) look alike"
        + (f", {report.unreadable:,} could not be read." if report.unreadable else "."),
    )
    return report


def smaller_copies(group: ReviewGroup) -> set[int]:
    """The members that are the first one's picture with fewer dots, so nothing is lost."""
    if group.note != COPIES:
        return set()
    first = group.members[0].dimensions or (0, 0)
    return {
        i
        for i, member in enumerate(group.members[1:], start=1)
        if member.dimensions is not None
        and member.dimensions[0] * member.dimensions[1] < first[0] * first[1]
    }


@one_at_a_time("a deletion", "root", "other_root")
def delete_reviewed(
    root: Path,
    groups: Sequence[ReviewGroup],
    selections: Sequence[GroupSelection],
    *,
    other_root: Path | None = None,
    reporter: ProgressReporter = NULL_REPORTER,
) -> remove.RemoveReport:
    """Move what was not selected to be kept to the trash, on both drives if there is another.

    A group is left alone if none of the files to keep is there any more.
    """
    doomed: dict[Path, list[Path]] = {}
    for group, selection in zip(groups, selections, strict=True):
        going = selection.to_delete(group)
        kept = [m for i, m in enumerate(group.members) if i in selection.kept]
        if going and not any(m.path.is_file() for m in kept):
            log_and_report(
                logger,
                reporter,
                logging.WARNING,
                f"Left {len(going)} file(s) alone: the picture to keep is gone "
                f"({kept[0].path.name if kept else 'none'})",
            )
            continue
        doomed.update({m.path: [k.path for k in kept] for m in going})
    return remove.delete_selected(
        root, list(doomed), other_root=other_root, kept=doomed, reporter=reporter
    )
