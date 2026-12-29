"""One job at a time for each library.

A sync, an import or a deletion trusts that nobody else moves the files it works on. The app can run
several jobs, though, and so can a second window or a terminal. Emptying the trash while a deletion
was being undone, for example, lost the files that hadn't been put back yet. So every job that
changes a library, or that would be misled by a change, first takes the library for itself with
:func:`working_on` or :func:`one_at_a_time`. If another job has it, :class:`LibraryBusyError` says
which one, before anything is changed.

Looking at photos and searching for them needs no lock, and neither does updating the index.

The operating system holds the lock and lets go of it when the program ends, also after a crash. The
file for it is on this computer: a drive with an open file on it couldn't be removed safely.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import inspect
import logging
import operator
import os
import sys
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import IO, Final, ParamSpec, TypeVar

from photorganizer.core import disks, library
from photorganizer.logging_setup import default_log_dir

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

logger = logging.getLogger(__name__)

_P = ParamSpec("_P")
_R = TypeVar("_R")

#: Wait this many seconds for the other job, which may be about to finish.
_PATIENCE: Final = 3.0
_POLL: Final = 0.1
#: Where Windows locks the file. The name of the job, at the start of it, stays readable.
_LOCKED_BYTE: Final = 1 << 20

#: The libraries that the running job has already. A job is made of smaller ones: a backup imports.
_mine: ContextVar[frozenset[Path]] = ContextVar("libraries_of_this_job", default=frozenset())


class LibraryBusyError(OSError):
    """Another job is working on the library. Nothing was changed."""


@contextlib.contextmanager
def working_on(what: str, *folders: Path) -> Iterator[None]:
    """Keep every other job away from the libraries that ``folders`` belong to.

    ``what`` is what this job is called, such as "a backup". Threads that a job starts don't belong
    to it by themselves: run them in a copy of its context (:func:`contextvars.copy_context`).
    """
    mine = _mine.get()
    wanted = sorted({_library_of(folder) for folder in folders} - mine)
    locks: list[IO[str]] = []
    try:
        for place in wanted:
            if (lock := _take(place, what)) is not None:
                locks.append(lock)
        before = _mine.set(mine.union(wanted))
        try:
            yield
        finally:
            _mine.reset(before)
    finally:
        for lock in locks:
            lock.close()


def one_at_a_time(what: str, *folders: str) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]:
    """Run the function under :func:`working_on`.

    ``folders`` names the arguments with the folders, such as ``"root"`` or ``"plan.library"``. An
    argument that is ``None`` or was left out doesn't count.
    """

    def decorate(job: Callable[_P, _R]) -> Callable[_P, _R]:
        signature = inspect.signature(job)

        @functools.wraps(job)
        def locked(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            given = signature.bind(*args, **kwargs).arguments
            places = []
            for name in folders:
                argument, _, attribute = name.partition(".")
                value = given.get(argument)
                if attribute:
                    value = operator.attrgetter(attribute)(value)
                if value is not None:
                    places.append(value)
            with working_on(what, *places):
                return job(*args, **kwargs)

        return locked

    return decorate


def _library_of(folder: Path) -> Path:
    folder = folder.absolute()
    with contextlib.suppress(OSError):
        folder = folder.resolve()
    return library.home_of(folder)


def _take(place: Path, what: str) -> IO[str] | None:
    """The locked file for ``place``, or ``None`` if this computer has nowhere to keep one."""
    name = hashlib.blake2b(os.fsencode(place), digest_size=16).hexdigest()
    path = default_log_dir().parent / "locks" / f"{name}.lock"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock = path.open("a+", encoding="utf-8")
    except OSError as exc:  # working without is better than not at all
        logger.info("Can't keep other jobs away from %s: %s", place, exc)
        return None
    try:
        give_up_at = time.monotonic() + _PATIENCE
        while not _lock(lock):
            if time.monotonic() >= give_up_at:
                lock.seek(0)
                other = lock.read().strip() or "another job"
                raise LibraryBusyError(
                    f"{_name(place)} is in use by {other}. Nothing was changed. Try again when "
                    "that has finished."
                )
            time.sleep(_POLL)
        lock.seek(0)
        lock.truncate()
        lock.write(what)
        lock.flush()
    except BaseException:
        lock.close()
        raise
    return lock


def _name(place: Path) -> str:
    drive = disks.drive_name(place)
    return str(place) if drive == "This computer" else drive


def _lock(file: IO[str]) -> bool:
    """Try to lock ``file``. ``False`` if another job has it."""
    if sys.platform == "win32":
        file.seek(_LOCKED_BYTE)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    except OSError as exc:  # some network folders can't do this
        logger.info("Can't lock %s: %s", file.name, exc)
    return True
