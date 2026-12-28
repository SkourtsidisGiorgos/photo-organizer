"""Keep the computer from falling asleep while it works on a long job."""

from __future__ import annotations

import contextlib
import shutil
import subprocess
from collections.abc import Iterator


@contextlib.contextmanager
def keep_awake(why: str) -> Iterator[None]:
    """Hold off automatic sleep for as long as the block runs, where the system allows that.

    Closing a laptop's lid still puts it to sleep; the job continues when it wakes up. Uses
    systemd, so it does nothing on other systems.
    """
    process = None
    if shutil.which("systemd-inhibit"):
        with contextlib.suppress(OSError):
            # "cat" ends when its input is closed, so this can't outlive the app.
            process = subprocess.Popen(
                [
                    "systemd-inhibit",
                    "--what=sleep:idle",
                    "--who=Photo Organizer",
                    f"--why={why}",
                    "cat",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    try:
        yield
    finally:
        if process is not None and process.stdin is not None:
            with contextlib.suppress(OSError):
                process.stdin.close()
            process.wait()
