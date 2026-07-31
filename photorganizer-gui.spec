"""PyInstaller spec for photorganizer-gui (one-folder bundle on Linux).

Build:
    pyinstaller photorganizer-gui.spec

The bundle lands in dist/photorganizer-gui/ — run the binary inside.
"""

from __future__ import annotations

from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

block_cipher = None

# Base paths
base_path = Path.cwd()
src_path = base_path / "src"

# Analysis: use the gui-script entry point as the script.
a = Analysis(
    [str(src_path / "photorganizer" / "__main__.py")],
    pathex=[str(src_path)],
    binaries=[],
    secrets=[],
    datas=[
        *collect_data_files("photorganizer", include_py_files=False),
        *copy_metadata("imageio"),
    ],
    hiddenimports=[
        "photorganizer.*",
        # PySide6 submodules (lazy-imported in the app)
        *collect_submodules("PySide6"),
        "PySide6.QtCore",
        "PySide6.QtGui",
        "PySide6.QtWidgets",
        # Image processing
        "PIL._tkinter_finder",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "test",
        "tests",
        "pytest",
        "IPython",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

# PYZ: compile Python bytecode.
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

# EXE: the entry point binary (one-file mode).
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,  # For onefolder mode: binaries go to COLLECT
    name="photorganizer-gui",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,  # No console window for the GUI app
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    # No-op on Linux (only embeds into the binary on Windows/macOS); kept for when this
    # spec is reused to build those targets. Linux needs a .desktop file instead — see
    # `make install-desktop-bundle`.
    icon=str(src_path / "photorganizer" / "gui" / "resources" / "icon.png"),
)

# COLLECT: one-folder bundle (all runtime files alongside the binary).
coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="photorganizer-gui",
)
