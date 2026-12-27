"""Telling two disks from two folders, or two partitions, on one."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from photorganizer.core import disks


class _Folder:
    """Stands in for a path on the device with the given numbers."""

    def __init__(self, major: int, minor: int) -> None:
        self._device = os.makedev(major, minor)

    def stat(self) -> SimpleNamespace:
        return SimpleNamespace(st_dev=self._device)


@pytest.fixture
def sys_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A /sys with disks sda (partitions sda1, sda2) and sdb (sdb1, and used whole)."""
    links = tmp_path / "dev/block"
    links.mkdir(parents=True)
    numbers = {"sda/sda1": "8:1", "sda/sda2": "8:2", "sdb/sdb1": "8:17", "sdb": "8:16"}
    for name, number in numbers.items():
        folder = tmp_path / "devices" / name
        folder.mkdir(parents=True, exist_ok=True)
        if "/" in name:
            (folder / "partition").write_text("1")
        (links / number).symlink_to(folder)
    monkeypatch.setattr(disks, "_SYS_BLOCK", links)


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        ((8, 1), (8, 1), True),
        ((8, 1), (8, 2), True),  # two partitions of one disk
        ((8, 17), (8, 16), True),
        ((8, 1), (8, 17), False),
        ((8, 1), (0, 55), None),  # a network share
    ],
)
def test_on_same_disk(
    sys_block: None, a: tuple[int, int], b: tuple[int, int], same: bool | None
) -> None:
    assert disks.on_same_disk(_Folder(*a), _Folder(*b)) is same  # type: ignore[arg-type]


def test_missing_folder_is_unknown(tmp_path: Path) -> None:
    assert disks.on_same_disk(tmp_path, tmp_path / "gone") is None
    assert disks.on_same_disk(tmp_path, tmp_path) is True
