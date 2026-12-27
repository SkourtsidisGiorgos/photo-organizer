"""Walk a directory tree and decide which files count.

Two questions are answered here, once, for the whole app:

* **What is noise?** The app's own ``.photorganizer/`` state directory, operating-system
  litter (``Thumbs.db``, recycle bins, macOS ``._*`` AppleDouble companions) and this app's
  in-flight temp files are never library content. :func:`walk_files` skips them at *any*
  depth, so pointing a command at a parent of a library can't pick up its trash or
  thumbnails.
* **What is media?** :func:`scan` yields files whose suffix is in
  :data:`photorganizer.models.SUPPORTED`. Everything else that isn't noise is reported by
  :func:`find_unsupported`, so callers can tell the user what was left behind instead of
  silently ignoring it.

Unreadable entries are reported (via ``on_error``) or logged, never silently dropped.
"""

from __future__ import annotations

import logging
import os
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Final

from photorganizer.models import SUPPORTED, MediaFile, MediaKind

logger = logging.getLogger(__name__)

#: The app's per-library state directory (index, trash, thumbnails).
STATE_DIR: Final = ".photorganizer"

#: Suffixes of in-flight copies. A file carrying one is by definition incomplete.
TEMP_SUFFIXES: Final[tuple[str, ...]] = (
    ".psync-tmp",
    ".pimport-tmp",
    ".porg-tmp",
    ".trash-tmp",
)

_JUNK_NAMES: Final = frozenset({".ds_store", "thumbs.db", "ehthumbs.db", "desktop.ini"})
_JUNK_DIRS: Final = frozenset(
    {
        STATE_DIR,
        "$recycle.bin",
        "system volume information",
        ".trashes",
        ".spotlight-v100",
        ".fseventsd",
        "@eadir",
    }
)

#: First bytes of a macOS AppleDouble file: Finder metadata, not a photo, whatever its name.
_APPLE_DOUBLE_MAGIC: Final = b"\x00\x05\x16\x07"
#: AppleDouble files are a few KB; anything bigger is not worth opening to check.
_APPLE_DOUBLE_MAX_SIZE: Final = 64 * 1024


def is_junk_name(name: str) -> bool:
    """Whether a file name marks OS litter or one of this app's in-flight temp files."""
    lowered = name.lower()
    return (
        lowered in _JUNK_NAMES
        or lowered.startswith("._")
        or lowered.endswith(TEMP_SUFFIXES)
        or ".porg-tmp." in lowered
    )


def is_junk_dir(name: str) -> bool:
    """Whether a directory never holds library content (state dir, recycle bins, ...)."""
    lowered = name.lower()
    return lowered in _JUNK_DIRS or lowered.startswith(".trash-")


def is_apple_double(path: Path, size: int) -> bool:
    """Whether ``path`` is macOS metadata wearing a photo's file name.

    Copying a folder from a Mac to an NTFS/exFAT drive leaves a ``._IMG_1.DNG`` next to every
    ``IMG_1.DNG``. Other tools then rename those to ``IMG_1_1.DNG``, at which point only the
    content tells them apart from a real RAW file.
    """
    if size > _APPLE_DOUBLE_MAX_SIZE:
        return False
    try:
        with path.open("rb") as fh:
            return fh.read(len(_APPLE_DOUBLE_MAGIC)) == _APPLE_DOUBLE_MAGIC
    except OSError:
        return False


def walk_files(root: Path, *, on_error: Callable[[OSError], None] | None = None) -> Iterator[Path]:
    """Yield every non-junk file path under ``root``, in a stable (sorted) order.

    Directory symlinks are not followed (loop risk). A folder that cannot be listed is passed
    to ``on_error``; without one it is logged as a warning. Callers that make decisions based
    on a file being *absent* must supply ``on_error`` — "could not look" is not "not there".
    """

    def _default_on_error(exc: OSError) -> None:
        logger.warning("Skipping unreadable folder %s: %s", exc.filename, exc)

    handler = on_error if on_error is not None else _default_on_error
    for dirpath, dirnames, filenames in os.walk(root, onerror=handler, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not is_junk_dir(d))
        base = Path(dirpath)
        for name in sorted(filenames):
            if not is_junk_name(name):
                yield base / name


def scan(root: Path, *, on_error: Callable[[OSError], None] | None = None) -> Iterator[MediaFile]:
    """Yield every supported media file under ``root`` (recursively).

    Files with an unsupported suffix are ignored (see :func:`find_unsupported`). Folders that
    cannot be listed and files that cannot be stat-ed go to ``on_error``, or are skipped with a
    warning without one.
    """
    for path in walk_files(root, on_error=on_error):
        kind = MediaKind.from_suffix(path.suffix)
        if kind is None:
            continue
        try:
            if not path.is_file():
                continue
            size = path.stat().st_size
        except OSError as exc:
            if on_error is not None:
                on_error(exc)
            else:
                logger.warning("Skipping unreadable file %s: %s", path, exc)
            continue
        if is_apple_double(path, size):
            logger.debug("Skipping macOS metadata file %s", path)
            continue
        yield MediaFile(path=path, size=size, kind=kind)


def scan_to_list(
    root: Path, *, on_error: Callable[[OSError], None] | None = None
) -> list[MediaFile]:
    """Eagerly collect :func:`scan` into a list.

    The organizer needs a total file count and total byte size up front (for the disk-space
    check and the progress bar total), so it materialises one scan pass with this helper.
    """
    return list(scan(root, on_error=on_error))


def find_unsupported(root: Path) -> list[Path]:
    """Files under ``root`` that are not photos or videos as far as this app knows.

    Used to warn the user about what an import or organize run leaves behind — someone about
    to wipe a memory card must hear about every file that was *not* copied.
    """
    return [
        path
        for path in walk_files(root, on_error=lambda _exc: None)
        if path.suffix.lower() not in SUPPORTED
    ]


def describe_types(paths: Iterable[Path]) -> str:
    """Summarize files by type, most common first: ``"12 .aae, 3 .xmp, 1 without extension"``."""
    counts = Counter(path.suffix.lower() or "without extension" for path in paths)
    return ", ".join(f"{count} {suffix}" for suffix, count in counts.most_common())
