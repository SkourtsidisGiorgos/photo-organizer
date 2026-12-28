"""A pretend UDisks service for tests, see ``fake_busctl.py``."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from photorganizer.core import udisks

DRIVES = "/org/freedesktop/UDisks2/drives/"


class FakeUDisks:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        root.mkdir()
        program = root / "busctl"
        script = Path(__file__).with_name("fake_busctl.py")
        program.write_text(f'#!/bin/sh\nexec "{sys.executable}" -S -E "{script}" "{root}" "$@"\n')
        program.chmod(0o755)
        monkeypatch.setattr(udisks, "_PROGRAM", str(program))
        self._save(
            {
                "objects": {},
                "wrong": {},
                "attributes": [],
                "dirty": False,
                "beyond_repair": False,
                "can_repair": True,
                "opens_at": "",
            }
        )

    def _save(self, state: dict[str, Any]) -> None:
        (self.root / "state.json").write_text(json.dumps(state))

    def state(self) -> dict[str, Any]:
        return json.loads((self.root / "state.json").read_text())

    def set(self, **values: Any) -> None:
        self._save({**self.state(), **values})

    def goes_wrong(self, method: str, text: str, *, times: int = 999) -> None:
        state = self.state()
        state["wrong"][method] = [times, text]
        self._save(state)

    def add_drive(self, disk: str, *, mounted: Path | None = None, **drive: Any) -> None:
        """A USB drive with one partition, ``<disk>1``."""
        state = self.state()
        state["objects"][DRIVES + disk] = {
            "Drive": {"Id": f"ID-{disk}", "ConnectionBus": "usb", "CanPowerOff": True, **drive}
        }
        for name in (disk, f"{disk}1"):
            state["objects"][udisks.BLOCK_DEVICES + name] = {
                "Block": {"Drive": DRIVES + disk, "IdUsage": "", "IdLabel": ""}
            }
        self._save(state)
        self.change(udisks.BLOCK_DEVICES + f"{disk}1", "Block", IdUsage="filesystem")
        self.change(
            udisks.BLOCK_DEVICES + f"{disk}1", "Block", IdType="ntfs", IdUUID=f"UUID-{disk}"
        )
        self.change(udisks.BLOCK_DEVICES + f"{disk}1", "Block", IdLabel=f"LABEL {disk}")
        places = [[*str(mounted).encode(), 0]] if mounted else []
        self.change(udisks.BLOCK_DEVICES + f"{disk}1", "Filesystem", MountPoints=places)

    def change(self, path: str, interface: str, **values: Any) -> None:
        state = self.state()
        state["objects"][path].setdefault(interface, {}).update(values)
        self._save(state)

    def calls(self) -> list[str]:
        """The methods that change something, in order."""
        path = self.root / "calls"
        lines = path.read_text().splitlines() if path.exists() else []
        changing = ("Unmount", "Mount ", "PowerOff", "Repair")
        return [" ".join(line.split()[:2]) for line in lines if line.startswith(changing)]
