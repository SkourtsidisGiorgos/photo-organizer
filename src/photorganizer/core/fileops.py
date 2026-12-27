"""The one way this app copies a file: temp copy, verify from disk, atomic rename.

Sync, import and organize all move irreplaceable photos between drives. They share this
implementation so the safety ordering can't drift between them:

1. stream the source into ``<name><tmp_suffix>`` next to the destination, hashing as we go;
2. ``fsync`` and drop the page cache, so the next step reads the *disk*, not RAM;
3. re-hash the copy and compare it with what was read from the source;
4. only then rename it into place.

At no point does a half-written file carry a real photo's name, and an existing destination
is untouched unless the caller explicitly opts into replacing it.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Final

from photorganizer.core import index
from photorganizer.core.index import CancellableToken, drop_page_cache

_COPY_CHUNK: Final = 1 << 20


class VerifyFailedError(Exception):
    """The copied bytes are not the bytes that were supposed to be copied."""


class DestinationExistsError(FileExistsError):
    """Something already lives at the destination and replacing it was not requested."""


class InsufficientSpaceError(RuntimeError):
    """The destination drive lacks the free space the operation requires."""


def check_free_space(root: Path, needed: int) -> None:
    """Raise :class:`InsufficientSpaceError` if ``needed`` bytes won't fit under ``root``."""
    free = shutil.disk_usage(root).free
    if needed > free:
        raise InsufficientSpaceError(
            f"Not enough free space on {root}: {needed:,} bytes needed but only {free:,} are free"
        )


def fsync_dir(path: Path) -> None:
    """Best-effort fsync of a directory (may be unsupported on FAT-family mounts)."""
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def copy_verified(
    source: Path,
    dest: Path,
    *,
    tmp_suffix: str,
    expected_digest: bytes | None = None,
    token: CancellableToken | None = None,
    replace: bool = False,
    before_replace: Callable[[Path], object] | None = None,
) -> bytes:
    """Copy ``source`` to ``dest`` and return the verified digest.

    ``expected_digest`` is the source digest recorded earlier (at compare/scan time); a
    mismatch means the source changed since, and nothing is installed. With ``replace=False``
    an existing destination raises :class:`DestinationExistsError`. With ``replace=True``,
    ``before_replace(dest)`` runs once the new copy is verified and just before it takes the
    old file's place — callers use it to move the old file to the trash.

    Raises :class:`VerifyFailedError`, ``OSError``, or ``index._Cancelled``; in every case the
    temp file is removed and the original destination file still exists (in place, or wherever
    ``before_replace`` put it).
    """
    if not replace and os.path.lexists(dest):
        raise DestinationExistsError(f"Destination already exists: {dest}")

    tmp = dest.with_name(dest.name + tmp_suffix)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        src_stat = source.stat()
        hasher = hashlib.blake2b(digest_size=index._DIGEST_SIZE)
        with source.open("rb") as fsrc, tmp.open("wb") as fdst:
            while chunk := fsrc.read(_COPY_CHUNK):
                if token is not None and token.is_cancelled():
                    raise index._Cancelled()
                hasher.update(chunk)
                fdst.write(chunk)
            fdst.flush()
            os.fsync(fdst.fileno())
        read_digest = hasher.digest()

        if expected_digest is not None and read_digest != expected_digest:
            raise VerifyFailedError(
                f"Verification failed for {source.name}: the source no longer matches the "
                f"checksum recorded earlier (it changed, or could not be read reliably). "
                f"Destination untouched."
            )

        drop_page_cache(tmp)
        if index._hash_file(tmp, token) != read_digest:
            raise VerifyFailedError(
                f"Verification failed for {source.name}: the bytes read back from the "
                f"destination differ from the source (write error). Destination untouched."
            )

        # Preserve the source timestamp; best effort (FAT/exFAT truncates precision).
        with contextlib.suppress(OSError):
            os.utime(tmp, ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns))

        if os.path.lexists(dest):
            if not replace:
                raise DestinationExistsError(f"Destination appeared during the copy: {dest}")
            if before_replace is not None:
                before_replace(dest)
        tmp.replace(dest)
        fsync_dir(dest.parent)
        return read_digest
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
