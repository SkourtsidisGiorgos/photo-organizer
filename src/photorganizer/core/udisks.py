"""Ask UDisks, the Linux service that looks after drives, without a password.

The file manager uses the same service to open and eject drives. Everything here goes through the
``busctl`` program that comes with systemd, so there is no extra dependency.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import Any, Final

SERVICE: Final = "org.freedesktop.UDisks2"
MANAGER: Final = "/org/freedesktop/UDisks2"
BLOCK_DEVICES: Final = "/org/freedesktop/UDisks2/block_devices/"
_TIMEOUT: Final = 10.0
_PROGRAM = "busctl"


class UDisksError(OSError):
    """UDisks said no, or didn't answer. ``busy`` tells that a program still uses the drive."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.busy = "busy" in message.lower()


def available() -> bool:
    """Whether there is anything to ask."""
    return shutil.which(_PROGRAM) is not None


def call(path: str, interface: str, method: str, *args: str, timeout: float = _TIMEOUT) -> Any:
    """Call a method with ``args`` as ``busctl`` wants them: the signature, then the values.

    Returns the first value of the answer, or ``None`` if there is none. Raises
    :class:`UDisksError`, or ``ValueError`` for an answer that makes no sense.
    """
    command = [_PROGRAM, "--system", "--json=short", f"--timeout={timeout:.0f}", "call"]
    command += [SERVICE, path, interface, method, *args]
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, timeout=timeout + 5, check=False
        )
    except subprocess.TimeoutExpired as exc:
        raise UDisksError("The system service for drives doesn't answer.") from exc
    except OSError as exc:
        raise UDisksError(f"Can't ask the system service for drives: {exc}") from exc
    if done.returncode != 0:
        text = done.stderr.strip().removeprefix("Call failed:").strip()
        raise UDisksError(text or f"{_PROGRAM} ended with {done.returncode}")
    data = json.loads(done.stdout)["data"] if done.stdout.strip() else []
    return data[0] if data else None


def properties(path: str, interface: str) -> dict[str, Any]:
    """All properties of one interface of an object. Raises like :func:`call`."""
    found = call(path, "org.freedesktop.DBus.Properties", "GetAll", "s", f"{SERVICE}.{interface}")
    return {name: value["data"] for name, value in found.items()}


def everything() -> dict[str, dict[str, dict[str, Any]]]:
    """``{object: {interface: {property: value}}}`` for all drives and partitions."""
    found = call(MANAGER, "org.freedesktop.DBus.ObjectManager", "GetManagedObjects")
    prefix = f"{SERVICE}."
    return {
        path: {
            name.removeprefix(prefix): {key: value["data"] for key, value in values.items()}
            for name, values in interfaces.items()
        }
        for path, interfaces in found.items()
    }


def text(value: Any) -> str:
    """UDisks sends paths as lists of bytes that end with a zero."""
    return bytes(value).rstrip(b"\0").decode("utf-8", errors="surrogateescape")
