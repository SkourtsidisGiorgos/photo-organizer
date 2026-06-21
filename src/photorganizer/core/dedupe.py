"""Duplicate detection and removal — unified from the two legacy cleaners.

The legacy repo shipped two near-identical cleaners (``remove_duplicates.py`` and
``remove_duplicates_fast.py``); the only real difference was the latter's
``remove_hard_links_safely`` (with a Windows fallback). This module merges them and fixes a
**dangerous legacy behavior**: bursts such as ``IMG_0001.jpg``/``IMG_0002.jpg`` collapsed to
the same parsed ``base_name`` and, when equal in size, scored above the 0.95 confidence
threshold and were deleted *without ever reading their content*. Here, **content-hash
equality is the source of truth for deletion** — metadata confidence only tunes how much
work we do and is surfaced for review, never enough on its own to delete.

Keep rule: within a group of byte-identical files the **oldest** (smallest mtime) is kept;
ties break on path for determinism.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections import defaultdict
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from os import cpu_count
from pathlib import Path
from typing import Protocol

from photorganizer.events import NULL_REPORTER, ProgressReporter, log_and_report
from photorganizer.models import OperationResult

logger = logging.getLogger(__name__)


class _Hasher(Protocol):
    """Minimal hashing interface satisfied by both ``hashlib`` and ``xxhash``."""

    def update(self, data: bytes, /) -> None: ...
    def hexdigest(self) -> str: ...


try:  # xxhash is much faster than md5; optional, like the legacy code.
    import xxhash

    def _new_hasher() -> _Hasher:
        return xxhash.xxh64()  # type: ignore[no-any-return]

except ImportError:  # pragma: no cover - depends on environment

    def _new_hasher() -> _Hasher:
        return hashlib.blake2b(digest_size=16)


_DEFAULT_MIN_SIZE = 1024
_DEFAULT_CONFIDENCE = 0.95
_DEFAULT_MAX_VERIFY = 1000
# Files whose ctimes are within this many seconds count as "similar" for confidence.
_TIMESTAMP_TOLERANCE = 300.0
# Bytes sampled from the middle of a file for the fast pre-filter hash.
_SAMPLE_BYTES = 512
# Chunk size for streaming full-content hashes.
_HASH_CHUNK = 1 << 20

# Filename patterns that strip a trailing sequence number, ported from the legacy cleaner.
_SEQUENCE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(IMG_\d+_\d+)(?:_(\d+))?(\.[^.]+)$"),
    re.compile(r"^(.+?)(?:_(\d+)|\s+\((\d+)\))(\.[^.]+)$"),
)


@dataclass(slots=True)
class FileInfo:
    """Cheap per-file metadata gathered during scanning."""

    path: Path
    size: int
    mtime: float
    base_name: str
    sequence: int
    inode: int
    device: int


@dataclass(slots=True)
class DuplicateGroup:
    """A set of byte-identical files: ``keep`` is retained, ``duplicates`` are removable."""

    keep: FileInfo
    duplicates: list[FileInfo] = field(default_factory=list)
    confidence: float = 0.0

    @property
    def reclaimable_bytes(self) -> int:
        return sum(d.size for d in self.duplicates)


def _parse_base_and_sequence(filename: str) -> tuple[str, int]:
    """Return ``(base_name, sequence)`` for ``filename`` (ported regexes)."""
    for pattern in _SEQUENCE_PATTERNS:
        match = pattern.match(filename)
        if not match:
            continue
        groups = match.groups()
        if len(groups) == 3:  # IMG_<digits>_<digits> pattern
            base = match.group(1) + match.group(3)
            seq = int(match.group(2)) if match.group(2) else 0
        else:  # generic "_N" / " (N)" pattern
            base = match.group(1) + match.group(4)
            seq = int(match.group(2) or match.group(3) or 0)
        return base, seq
    return filename, 0


class Dedupe:
    """Find and (optionally) remove duplicate files within a directory tree."""

    def __init__(
        self,
        directory: Path,
        *,
        min_size: int = _DEFAULT_MIN_SIZE,
        confidence_threshold: float = _DEFAULT_CONFIDENCE,
        max_verify: int = _DEFAULT_MAX_VERIFY,
        workers: int | None = None,
    ) -> None:
        self.directory = directory
        self.min_size = min_size
        self.confidence_threshold = confidence_threshold
        self.max_verify = max_verify
        self.workers = workers or min(32, (cpu_count() or 1) * 4)

    # --- Discovery -------------------------------------------------------------------

    def _scan(self) -> list[FileInfo]:
        files: list[FileInfo] = []
        for path in self.directory.rglob("*"):
            try:
                if not path.is_file() or path.is_symlink():
                    continue
                stat = path.stat()
            except OSError as exc:
                logger.warning("Skipping unreadable file %s: %s", path, exc)
                continue
            if stat.st_size < self.min_size:
                continue
            base, seq = _parse_base_and_sequence(path.name)
            files.append(
                FileInfo(
                    path=path,
                    size=stat.st_size,
                    mtime=stat.st_mtime,
                    base_name=base,
                    sequence=seq,
                    inode=stat.st_ino,
                    device=stat.st_dev,
                )
            )
        return files

    @staticmethod
    def _drop_hard_links(files: Iterable[FileInfo]) -> list[FileInfo]:
        """Keep one entry per (device, inode) so hard links are never seen as duplicates."""
        seen: set[tuple[int, int]] = set()
        unique: list[FileInfo] = []
        for f in files:
            # inode 0 (e.g. some Windows filesystems) can't be trusted; keep all such files.
            key = (f.device, f.inode)
            if f.inode and key in seen:
                continue
            if f.inode:
                seen.add(key)
            unique.append(f)
        return unique

    # --- Confidence + hashing --------------------------------------------------------

    def _confidence(self, files: list[FileInfo]) -> float:
        """Metadata-only likelihood these files are duplicates (for display/sorting)."""
        if len(files) < 2:
            return 0.0
        confidence = 0.0
        if len({f.size for f in files}) == 1:
            confidence += 0.4
        if len({f.base_name for f in files}) == 1:
            confidence += 0.3
        mtimes = [f.mtime for f in files]
        if max(mtimes) - min(mtimes) < _TIMESTAMP_TOLERANCE:
            confidence += 0.2
        if self._is_burst_sequence(files):
            confidence += 0.1
        return min(confidence, 1.0)

    @staticmethod
    def _is_burst_sequence(files: list[FileInfo]) -> bool:
        """Whether filenames look like a roughly-contiguous burst sequence."""
        if len(files) < 2:
            return False
        seqs = sorted(f.sequence for f in files)
        return all(seqs[i] - seqs[i - 1] <= 10 for i in range(1, len(seqs)))

    @staticmethod
    def _sample_hash(path: Path, size: int) -> str:
        """Fast pre-filter hash: file size plus a 512-byte sample from the middle."""
        hasher = _new_hasher()
        hasher.update(str(size).encode())
        try:
            with path.open("rb") as fh:
                if size > _SAMPLE_BYTES:
                    fh.seek(size // 2)
                    hasher.update(fh.read(_SAMPLE_BYTES))
                else:
                    hasher.update(fh.read())
        except OSError:
            return f"error:{size}"
        return hasher.hexdigest()

    @staticmethod
    def _full_hash(path: Path) -> str:
        """Authoritative whole-content hash used to confirm a deletion is safe."""
        hasher = _new_hasher()
        try:
            with path.open("rb") as fh:
                while chunk := fh.read(_HASH_CHUNK):
                    hasher.update(chunk)
        except OSError:
            return f"error:{path}"
        return hasher.hexdigest()

    def _hash_many(self, paths: list[Path], hasher: Callable[[Path], str]) -> dict[Path, str]:
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            return dict(zip(paths, pool.map(hasher, paths), strict=True))

    # --- Public API ------------------------------------------------------------------

    def find(self) -> list[DuplicateGroup]:
        """Find byte-identical duplicate groups without deleting anything.

        Pipeline: scan -> drop hard links -> group by size -> fast sample-hash pre-filter
        -> authoritative full-hash confirmation. Only files with identical full content are
        ever placed in the same group, so bursts with differing content are never grouped.
        """
        files = self._drop_hard_links(self._scan())
        if not files:
            return []

        size_groups: dict[int, list[FileInfo]] = defaultdict(list)
        for f in files:
            size_groups[f.size].append(f)

        candidates = [grp for grp in size_groups.values() if len(grp) > 1]
        groups: list[DuplicateGroup] = []
        verified = 0

        for group in candidates:
            if verified >= self.max_verify:
                logger.info(
                    "Max-verify limit (%d) reached; skipping %d further candidate files",
                    self.max_verify,
                    len(group),
                )
                break
            verified += len(group)

            # 1) Cheap sample-hash pre-filter to avoid full-reading obvious non-matches.
            sampled = self._hash_many(
                [f.path for f in group], lambda p: self._sample_hash(p, p.stat().st_size)
            )
            by_sample: dict[str, list[FileInfo]] = defaultdict(list)
            for f in group:
                by_sample[sampled[f.path]].append(f)

            # 2) Authoritative full-hash within each pre-filter bucket.
            for bucket in by_sample.values():
                if len(bucket) < 2:
                    continue
                full = self._hash_many([f.path for f in bucket], self._full_hash)
                by_content: dict[str, list[FileInfo]] = defaultdict(list)
                for f in bucket:
                    by_content[full[f.path]].append(f)
                for identical in by_content.values():
                    if len(identical) < 2:
                        continue
                    identical.sort(key=lambda f: (f.mtime, str(f.path)))
                    groups.append(
                        DuplicateGroup(
                            keep=identical[0],
                            duplicates=identical[1:],
                            confidence=self._confidence(identical),
                        )
                    )
        return groups

    def apply(
        self,
        groups: list[DuplicateGroup],
        *,
        delete: bool = False,
        reporter: ProgressReporter = NULL_REPORTER,
    ) -> OperationResult:
        """Report (and, when ``delete`` is True, remove) the duplicates in ``groups``.

        Deletion is irreversible, so it only happens when ``delete=True`` is passed
        explicitly; every removal is logged at INFO. Each group's keeper is never touched.
        """
        result = OperationResult()
        total_dupes = sum(len(g.duplicates) for g in groups)
        reclaimable = sum(g.reclaimable_bytes for g in groups)
        result.total_bytes = reclaimable

        verb = "Deleting" if delete else "Would delete (dry run)"
        log_and_report(
            logger,
            reporter,
            logging.INFO,
            f"{verb} {total_dupes} duplicate file(s) across {len(groups)} group(s), "
            f"reclaiming up to {reclaimable} bytes",
        )
        reporter.on_start(total_files=total_dupes, total_bytes=reclaimable)

        for group in groups:
            logger.info(
                "Group keep=%s (confidence %.0f%%): %d duplicate(s)",
                group.keep.path.name,
                group.confidence * 100,
                len(group.duplicates),
            )
            for dup in group.duplicates:
                if delete:
                    try:
                        dup.path.unlink()
                        log_and_report(logger, reporter, logging.INFO, f"Deleted {dup.path}")
                        result.processed += 1
                    except OSError as exc:
                        log_and_report(
                            logger,
                            reporter,
                            logging.ERROR,
                            f"Failed to delete {dup.path}: {exc}",
                        )
                        result.failed += 1
                        result.failed_files.append(dup.path)
                else:
                    log_and_report(logger, reporter, logging.INFO, f"Would delete {dup.path}")
                    result.processed += 1
                reporter.on_file(dup.path, dup.size)

        reporter.on_done(result)
        return result
