"""Resolve the capture date of a media file (EXIF -> exiftool -> filesystem -> now).

To be implemented in prompt 02 (``02-core-dates.md``). This is the most important behavior
in the app: the resolved date drives the YEAR/MM folder layout.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# TODO(prompt-02): implement ``resolve_taken_date(path: Path) -> DateResult``.
