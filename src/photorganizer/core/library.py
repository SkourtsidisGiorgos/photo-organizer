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
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final

from photorganizer.core.scan import STATE_DIR

logger = logging.getLogger(__name__)

_FILE_NAME: Final = "library.json"


@dataclass(frozen=True, slots=True)
class LibraryIdentity:
    """The contents of ``library.json``."""

    library_id: str
    #: Id of the library this one was last mirrored *from*, if any.
    mirror_of: str | None = None


def _path(root: Path) -> Path:
    return root / STATE_DIR / _FILE_NAME


def _read(root: Path) -> LibraryIdentity | None:
    try:
        data = json.loads(_path(root).read_text(encoding="utf-8"))
        return LibraryIdentity(str(data["library_id"]), data.get("mirror_of"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.warning("Ignoring unreadable library identity %s: %s", _path(root), exc)
        return None


def _write(root: Path, identity: LibraryIdentity) -> None:
    path = _path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".porg-tmp")
    tmp.write_text(
        json.dumps({"library_id": identity.library_id, "mirror_of": identity.mirror_of}, indent=2),
        encoding="utf-8",
    )
    tmp.replace(path)


def identify(root: Path) -> LibraryIdentity:
    """The library's identity, created on first use."""
    identity = _read(root)
    if identity is None:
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
