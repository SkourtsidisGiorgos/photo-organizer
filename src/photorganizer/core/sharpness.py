"""How sharp pictures are, measured once and then remembered.

The measure is the variance of the Laplacian: how much neighbouring dots differ, over the whole
picture. Lower is blurrier. It needs every dot, so every picture has to be read in full, which takes
long on a hard disk. In a library the results are therefore kept by checksum, in
``<root>/.photorganizer/sharpness.sqlite3``. They stay right when files are moved or renamed, and
a picture that was edited is a new one.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import sqlite3
from collections import deque
from collections.abc import Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Final

import cv2
import numpy as np

from photorganizer.core import index, library
from photorganizer.core.index import CancellableToken, entry_lookup
from photorganizer.core.scan import STATE_DIR
from photorganizer.events import ProgressReporter

logger = logging.getLogger(__name__)

_FILE_NAME: Final = "sharpness.sqlite3"
#: Raise it when sharpness is measured differently, so that old results are dropped.
_VERSION: Final = 1
_WORKERS: Final = 4
_SAVE_EVERY: Final = 100


def measure(data: bytes) -> float | None:
    """The sharpness of the picture in ``data``, or ``None`` if it isn't one."""
    if not data:
        return None
    try:
        picture = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE)
    except cv2.error as exc:  # larger than OpenCV allows, for example
        logger.debug("OpenCV: %s", exc)
        return None
    if picture is None:
        return None
    return float(cv2.Laplacian(picture, cv2.CV_64F).var())


class _Memory:
    """The saved results of a library. Without a library, or if it can't be written, none."""

    def __init__(self, root: Path | None) -> None:
        self._db: sqlite3.Connection | None = None
        #: ``None`` stands for a file that isn't a picture.
        self.known: dict[bytes, float | None] = {}
        self._new: dict[bytes, float | None] = {}
        if root is None:
            return
        path = root / STATE_DIR / _FILE_NAME
        try:
            self._open(path)
        except sqlite3.OperationalError as exc:  # a read-only or full drive
            self._give_up(exc)
        except sqlite3.DatabaseError as exc:
            logger.warning("Starting over with %s: %s", path, exc)
            try:
                path.unlink(missing_ok=True)
                self._open(path)
            except (OSError, sqlite3.Error) as again:
                self._give_up(again)

    def _open(self, path: Path) -> None:
        self._db = sqlite3.connect(path)
        try:
            with self._db:
                if self._db.execute("PRAGMA user_version").fetchone()[0] != _VERSION:
                    self._db.execute("DROP TABLE IF EXISTS sharpness")
                    self._db.execute(f"PRAGMA user_version = {_VERSION}")
                self._db.execute(
                    "CREATE TABLE IF NOT EXISTS sharpness (digest BLOB PRIMARY KEY, score REAL) "
                    "WITHOUT ROWID"
                )
            self.known = dict(self._db.execute("SELECT digest, score FROM sharpness"))
        except sqlite3.Error:
            self._db.close()
            self._db = None
            raise

    def _give_up(self, reason: Exception) -> None:
        logger.warning("The sharpness of the pictures can't be remembered: %s", reason)
        self.close()

    def add(self, digest: bytes, score: float | None) -> None:
        self.known[digest] = score
        self._new[digest] = score
        if len(self._new) >= _SAVE_EVERY:
            self.save()

    def save(self) -> None:
        if self._db is None or not self._new:
            return
        try:
            with self._db:
                self._db.executemany(
                    "INSERT OR REPLACE INTO sharpness VALUES (?, ?)", self._new.items()
                )
        except sqlite3.Error as exc:
            self._give_up(exc)
        self._new.clear()

    def close(self) -> None:
        if self._db is not None:
            with contextlib.suppress(sqlite3.Error):
                self._db.close()
            self._db = None


def _read_and_measure(data: bytes, digest: bytes | None) -> tuple[bytes, float | None]:
    if digest is None:
        digest = hashlib.blake2b(data, digest_size=index._DIGEST_SIZE).digest()
    return digest, measure(data)


def scores(
    directory: Path, files: Sequence[Path], reporter: ProgressReporter, token: CancellableToken
) -> Iterator[tuple[Path, float]]:
    """The sharpness of each of ``files``, all of which are in ``directory``, in their order.

    Files that can't be read or aren't pictures are left out. What was measured is remembered, also
    if this is stopped halfway. Raises ``OSError`` if the whole folder is gone, as when the drive is
    unplugged.
    """
    root = library.find_root(directory)
    find = entry_lookup(root) if root is not None else None
    memory = _Memory(root)
    waiting: deque[tuple[Path, Future[tuple[bytes, float | None]] | float | None]] = deque()

    def finish(
        path: Path, result: Future[tuple[bytes, float | None]] | float | None
    ) -> float | None:
        if isinstance(result, Future):
            digest, result = result.result()
            memory.add(digest, result)
            if result is None:
                logger.warning("Not a picture that can be measured: %s", path)
        reporter.on_file(path, 0)
        return result

    reporter.on_start(total_files=len(files), total_bytes=0)
    # One thread reads, in the order of the folders, as that is what hard disks are good at.
    pool = ThreadPoolExecutor(_WORKERS, thread_name_prefix="sharpness")
    try:
        for path in files:
            if token.is_cancelled():
                break
            entry = find(path) if find is not None else None
            if entry is not None and entry.digest in memory.known:
                waiting.append((path, memory.known[entry.digest]))
            else:
                try:
                    data = path.read_bytes()
                except OSError as exc:
                    if not directory.is_dir():
                        raise OSError(f"The folder is gone: {directory}") from exc
                    logger.warning("Cannot read %s: %s", path, exc)
                    waiting.append((path, None))
                else:
                    digest = entry.digest if entry is not None else None
                    waiting.append((path, pool.submit(_read_and_measure, data, digest)))
            while len(waiting) >= _WORKERS * 3 or (
                waiting and not isinstance(waiting[0][1], Future)
            ):
                done, result = waiting.popleft()
                if (score := finish(done, result)) is not None:
                    yield done, score
        while waiting:
            done, result = waiting.popleft()
            if (score := finish(done, result)) is not None:
                yield done, score
    finally:
        pool.shutdown(cancel_futures=True)
        memory.save()
        memory.close()
