"""Typed data models shared across the core, CLI, and GUI layers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Literal

# --- Supported formats ----------------------------------------------------------------
#
# A superset of what the legacy tool handled. Being listed here means "this is a photo or
# video: scan, date, organize, and import it" — not that every feature can decode it (e.g. a
# HEIC thumbnail falls back to a placeholder when Pillow has no HEIF plugin).

IMAGE_FORMATS: frozenset[str] = frozenset(
    {
        ".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".tiff", ".tif", ".bmp", ".gif",
        ".webp", ".heic", ".heif", ".avif",
    }
)  # fmt: skip
RAW_FORMATS: frozenset[str] = frozenset(
    {
        ".dng", ".raw", ".cr2", ".cr3", ".crw", ".nef", ".nrw", ".arw", ".srf", ".sr2",
        ".orf", ".rw2", ".raf", ".pef", ".srw", ".x3f", ".3fr", ".gpr",
    }
)  # fmt: skip
VIDEO_FORMATS: frozenset[str] = frozenset(
    {
        ".mov", ".mp4", ".m4v", ".avi", ".3gp", ".3g2", ".mkv", ".webm", ".mts", ".m2ts",
        ".mpg", ".mpeg", ".wmv",
    }
)  # fmt: skip

#: Every suffix the app will scan/organize, lower-cased and dot-prefixed.
SUPPORTED: frozenset[str] = IMAGE_FORMATS | RAW_FORMATS | VIDEO_FORMATS


class MediaKind(Enum):
    """Coarse classification of a media file, derived from its suffix."""

    IMAGE = "image"
    RAW = "raw"
    VIDEO = "video"

    @classmethod
    def from_suffix(cls, suffix: str) -> MediaKind | None:
        """Map a file suffix (e.g. ``.JPG``) to a kind, or ``None`` if unsupported."""
        s = suffix.lower()
        if s in IMAGE_FORMATS:
            return cls.IMAGE
        if s in RAW_FORMATS:
            return cls.RAW
        if s in VIDEO_FORMATS:
            return cls.VIDEO
        return None


class DuplicatePolicy(Enum):
    """How the organizer resolves a destination filename collision.

    Mirrors the legacy ``--duplicates`` choices.
    """

    SKIP = "skip"
    RENAME = "rename"
    REPLACE = "replace"


#: Where a resolved capture date came from — useful for flagging low-confidence dates.
#: ``"xmp"`` (prompt 09) is a same-basename ``.xmp`` sidecar; ``"filename"`` is a timestamp
#: embedded in the name (``IMG-20190615-WA0001.jpg``). Both sit between exiftool and filesystem
#: in the fallback chain; low confidence remains exactly ``{"filesystem", "now"}``.
DateSource = Literal["exif", "exiftool", "xmp", "filename", "filesystem", "now"]

#: The concrete action planned/performed for a single file.
FileAction = Literal["copy", "move", "skip"]


@dataclass(frozen=True, slots=True)
class MediaFile:
    """A discovered media file plus the cheap metadata gathered during scanning."""

    path: Path
    size: int
    kind: MediaKind


@dataclass(frozen=True, slots=True)
class DateResult:
    """The resolved capture datetime and the source it was derived from."""

    taken: datetime
    source: DateSource


@dataclass(frozen=True, slots=True)
class PlannedMove:
    """A single intended organize operation, produced by ``Organizer.plan``.

    ``plan`` is pure: building a list of these touches no destination files, which makes
    dry-run previews and tests trivial.

    ``group_primary``/``companion_count`` (prompt 09) record companion-group membership when
    RAW+JPG/Live-Photo/sidecar pairing is enabled: every member of a group (the primary and its
    companions) shares ``group_primary`` (the primary's own ``source``) and the primary's
    resolved ``taken``/``date_source``; only the primary's row carries a nonzero
    ``companion_count`` (how many *other* members ride along with it), which previews use to
    render grouped rows ("+ 2 companions"). Both default to values that make an ungrouped move
    (pairing disabled, or a file with no companions) indistinguishable from before this field
    existed.
    """

    source: Path
    dest: Path
    taken: datetime
    date_source: DateSource
    action: FileAction
    group_primary: Path | None = None
    companion_count: int = 0


@dataclass(slots=True)
class OperationResult:
    """Aggregate outcome of an execute/clean/convert run."""

    processed: int = 0
    skipped: int = 0
    failed: int = 0
    total_bytes: int = 0
    duration_seconds: float = 0.0
    failed_files: list[Path] = field(default_factory=list)
    #: Trash operation id, set when this result's deletions were routed through the trash
    #: (see ``core/trash.py``) — lets a frontend print/wire the exact undo command.
    operation_id: str | None = None
    #: The run was stopped before it was finished; the counts cover only what was done.
    cancelled: bool = False

    @property
    def average_speed_bps(self) -> float:
        """Average throughput in bytes/second (0 when duration is unknown)."""
        if self.duration_seconds <= 0:
            return 0.0
        return self.total_bytes / self.duration_seconds
