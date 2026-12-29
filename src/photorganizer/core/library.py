"""Who a library *is*, independent of where its drive happens to be mounted.

External drives swap mount points: two drives with the same label become ``/media/me/PHOTOS``
and ``/media/me/PHOTOS1`` in whichever order they were plugged in. A mirror sync identified by
path alone would then run backwards, overwriting the good copy with the old one.

So each library carries a random id in ``<root>/.photorganizer/library.json``, and a mirror's
destination also remembers the id of the library it is a copy of. That is enough to recognize
"you are about to mirror the backup onto the original", whatever the paths say.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from photorganizer.core.scan import STATE_DIR

logger = logging.getLogger(__name__)

_FILE_NAME: Final = "library.json"
#: The index, next to it. See :mod:`photorganizer.core.index`.
INDEX_FILE: Final = "index.sqlite3"


@dataclass(frozen=True, slots=True)
class LibraryIdentity:
    """The contents of ``library.json``."""

    library_id: str
    #: Id of the library this one was last mirrored *from*, if any.
    mirror_of: str | None = None
    #: When this library and another one last had all files in common.
    synced_at: datetime | None = None


def _path(root: Path) -> Path:
    return root / STATE_DIR / _FILE_NAME


def _read(root: Path) -> LibraryIdentity | None:
    try:
        data = json.loads(_path(root).read_text(encoding="utf-8"))
        synced_at = data.get("synced_at")
        return LibraryIdentity(
            str(data["library_id"]),
            data.get("mirror_of"),
            datetime.fromisoformat(synced_at) if synced_at else None,
        )
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.warning("Ignoring unreadable library identity %s: %s", _path(root), exc)
        return None


def peek(root: Path) -> LibraryIdentity | None:
    """The library's identity, if it has one already. Writes nothing."""
    return _read(root)


def peek_id(root: Path) -> str | None:
    """The library's id, if it has one already."""
    identity = _read(root)
    return identity.library_id if identity is not None else None


def _write(root: Path, identity: LibraryIdentity) -> None:
    path = _path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".porg-tmp")
    data = {
        "library_id": identity.library_id,
        "mirror_of": identity.mirror_of,
        "synced_at": identity.synced_at.isoformat() if identity.synced_at else None,
    }
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


class PartOfLibraryError(OSError, ValueError):
    """The folder belongs to a library already, so it can't become one of its own."""


def refuse_part(root: Path) -> None:
    """Raise :class:`PartOfLibraryError` if ``root`` is a folder inside a library.

    With an index and a trash of its own, it would keep secrets from the library around it: what
    was deleted there would come back with the next sync.
    """
    if not _is_library(root) and (around := find_root(root)) is not None:
        raise PartOfLibraryError(
            f"{root} is a folder inside your library. Choose the whole library instead: {around}"
        )


def identify(root: Path) -> LibraryIdentity:
    """The library's identity, created on first use. Raises :class:`PartOfLibraryError`."""
    identity = _read(root)
    if identity is None:
        refuse_part(root)
        identity = LibraryIdentity(uuid.uuid4().hex)
        _write(root, identity)
    return identity


def identify_pair(root_a: Path, root_b: Path) -> tuple[LibraryIdentity, LibraryIdentity]:
    """Identities of two libraries, guaranteed distinct.

    A drive cloned with a plain ``cp -r`` carries its twin's ``.photorganizer`` folder along,
    id included; the second one gets a fresh id.
    """
    a, b = identify(root_a), identify(root_b)
    if a.library_id == b.library_id:
        b = LibraryIdentity(uuid.uuid4().hex)
        _write(root_b, b)
    return a, b


def record_mirror(source: Path, dest: Path) -> None:
    """Remember that ``dest`` is a mirror of ``source``."""
    a, b = identify_pair(source, dest)
    if b.mirror_of != a.library_id:
        _write(dest, replace(b, mirror_of=a.library_id))
    if a.mirror_of == b.library_id:
        # The user deliberately reversed the direction; the old one no longer holds.
        _write(source, replace(a, mirror_of=None))


def record_sync(root_a: Path, root_b: Path) -> None:
    """Remember on both drives that they have the same files now."""
    now = datetime.now(UTC)
    for root, identity in zip((root_a, root_b), identify_pair(root_a, root_b), strict=True):
        _write(root, replace(identity, synced_at=now))


def find_on_drives(drives: Iterable[Path]) -> list[Path]:
    """The library on each of these drives: the drive itself, or a folder right on it.

    A drive with several libraries gives the first one by name, and one without gives nothing.
    """
    found = []
    for drive in drives:
        try:
            folders = [drive, *sorted(p for p in drive.iterdir() if p.is_dir())]
            library = next((f for f in folders if _path(f).is_file()), None)
        except OSError as exc:
            logger.info("Can't look for a library on %s: %s", drive, exc)
            continue
        if library is not None:
            found.append(library)
    return found


def _is_library(folder: Path) -> bool:
    """Whether it has an id or an index. Small pictures or a trash can be in any folder."""
    return _path(folder).is_file() or (folder / STATE_DIR / INDEX_FILE).is_file()


def find_root(folder: Path) -> Path | None:
    """The library that ``folder`` belongs to: itself or a folder above it."""
    return next((f for f in (folder, *folder.parents) if _is_library(f)), None)


def home_of(folder: Path) -> Path:
    """Where the app keeps what it has to remember about ``folder``.

    That is the library it belongs to, or the folder itself if there is none.
    """
    return find_root(folder) or folder
