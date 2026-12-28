"""Put the app into the applications menu of a Linux desktop."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Final

APP_ID: Final = "photorganizer"
_ICON: Final = Path(__file__).parent / "gui" / "resources" / "icon.png"

_ENTRY: Final = """[Desktop Entry]
Type=Application
Name=Photo Organizer
Comment=Back up, organize and clean your photos
Exec={command}
Icon={icon}
Terminal=false
Categories=Graphics;Photography;
Keywords=photos;backup;gallery;import;phone;
StartupWMClass=photorganizer
"""


def _data_home() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")


def entry_path() -> Path:
    """Where the menu entry is, or would be."""
    return _data_home() / "applications" / f"{APP_ID}.desktop"


def _icon_path() -> Path:
    return _data_home() / "icons" / "hicolor" / "512x512" / "apps" / f"{APP_ID}.png"


def program() -> Path:
    """The program that opens the app, next to the Python that runs now."""
    if getattr(sys, "frozen", False):  # the PyInstaller bundle
        return Path(sys.executable)
    return Path(sys.executable).with_name("photorganizer-gui")


def _quoted(path: Path) -> str:
    """A path as the menu entry needs it: in quotes, with the special characters escaped."""
    text = str(path)
    for character in ("\\", '"', "`", "$"):
        text = text.replace(character, "\\" + character)
    # The entry as a whole has another round of escaping, and % starts a placeholder.
    return '"' + text.replace("\\", "\\\\").replace("%", "%%") + '"'


def _refresh_menu() -> None:
    if tool := shutil.which("update-desktop-database"):
        subprocess.run([tool, "-q", str(entry_path().parent)], check=False, timeout=30)


def add_to_menu() -> Path:
    """Add the app to the menu, or update its entry. Returns the entry's path.

    Raises ``OSError`` if there is no menu to add to, or the program isn't where it should be.
    """
    if not sys.platform.startswith("linux"):
        raise OSError("This works only on Linux.")
    if not program().is_file():
        raise FileNotFoundError(f"The program isn't installed here: {program()}")
    icon, entry = _icon_path(), entry_path()
    icon.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(_ICON, icon)
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text(_ENTRY.format(command=_quoted(program()), icon=icon), encoding="utf-8")
    _refresh_menu()
    return entry


def remove_from_menu() -> bool:
    """Undo :func:`add_to_menu`. Returns whether there was an entry."""
    existed = entry_path().exists()
    entry_path().unlink(missing_ok=True)
    _icon_path().unlink(missing_ok=True)
    _refresh_menu()
    return existed
