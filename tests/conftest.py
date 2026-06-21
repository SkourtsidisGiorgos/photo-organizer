"""Shared pytest fixtures.

The synthetic-media fixtures (Pillow-generated JPEGs with real EXIF, blurry/sharp/small
images, DNG+JPG pairs, and a messy ``photo_tree``) are defined in prompt 11
(``11-tests.md``). This placeholder keeps the test package importable in the meantime.
"""

from __future__ import annotations

import pytest


@pytest.fixture(scope="session", autouse=True)
def _isolate_log_dir(tmp_path_factory: pytest.TempPathFactory) -> None:
    """Redirect log files to a throwaway dir so file-logging tests stay hermetic.

    The CLI (and GUI) enable file logging, which would otherwise write to the developer's
    real per-user state directory during the test run.
    """
    import os

    os.environ["PHOTORGANIZER_LOG_DIR"] = str(tmp_path_factory.mktemp("logs"))
