"""A pretend phone for tests, see ``fake_gio.py``."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

STORAGE = "Internal shared storage"
WHATSAPP = "Android/media/com.whatsapp/WhatsApp/Media"


class FakePhone:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.files = root / "files"
        (root / "is").mkdir(parents=True)
        (self.files / STORAGE).mkdir(parents=True)
        program = root / "bin" / "gio"
        program.parent.mkdir()
        script = Path(__file__).with_name("fake_gio.py")
        program.write_text(f'#!/bin/sh\nexec "{sys.executable}" -S -E "{script}" "$@"\n')
        program.chmod(0o755)
        monkeypatch.setenv("FAKE_PHONE", str(root))
        monkeypatch.setenv("PATH", f"{program.parent}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("XDG_CACHE_HOME", str(root / "cache"))

    def put(
        self, path: str, content: bytes | None = None, *, modified: int = 1_770_000_000
    ) -> Path:
        file = self.files / STORAGE / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content if content is not None else f"content of {path}".encode())
        os.utime(file, (modified, modified))
        return file

    def set(self, what: str, value: str = "") -> None:
        (self.root / "is" / what).write_text(value)

    def clear(self, what: str) -> None:
        (self.root / "is" / what).unlink(missing_ok=True)

    def calls(self, command: str) -> list[str]:
        path = self.root / "calls"
        lines = path.read_text().splitlines() if path.exists() else []
        return [line for line in lines if line.startswith(command + " ")]

    def forget_calls(self) -> None:
        (self.root / "calls").unlink(missing_ok=True)

    def snapshot(self) -> dict[str, tuple[bytes, int]]:
        return {
            p.relative_to(self.files).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in self.files.rglob("*")
            if p.is_file()
        }
