"""Small files that only ever grow: one JSON record per line.

A crash or an unplugged drive can cut off the last line. That costs this one record and never the
ones before or after it.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterable, Mapping
from pathlib import Path

logger = logging.getLogger(__name__)


def append(path: Path, records: Iterable[Mapping[str, object]]) -> None:
    """Add ``records`` and wait until they are on the disk. Raises ``OSError``."""
    text = "".join(json.dumps(record) + "\n" for record in records)
    if not text:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab+") as f:
        if f.seek(0, os.SEEK_END):
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":  # cut off; without this, the next record would be lost too
                text = "\n" + text
        f.write(text.encode("ascii"))
        f.flush()
        os.fsync(f.fileno())


def read(path: Path) -> list[dict[str, object]]:
    """All records, oldest first; none if there is no such file. Raises ``OSError``."""
    try:
        text = path.read_text(encoding="utf-8", errors="surrogateescape")
    except FileNotFoundError:
        return []
    records: list[dict[str, object]] = []
    for line in text.split("\n"):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            logger.warning("Ignoring unreadable line in %s", path)
            continue
        if isinstance(record, dict):
            records.append(record)
    return records
