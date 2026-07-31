# Changelog

All notable changes to Photo Organizer are documented in this file.

## [2.0.0] — 2025-01-XX

### Added

- Complete rewrite with a clean architecture: `core/` (pure operations), `cli/` (Typer CLI),
  `gui/` (PySide6 desktop app)
- Two-tier logging: raw logs to file, curated messages to the GUI log panel
- ProgressReporter protocol for long-running operations
- Type-safe configuration (myPy strict mode enabled)
- PyInstaller spec for building distributable GUI binaries
- CI with uv, ruff, mypy, and headless Qt tests (xvfb)
- Organize, Clean, Convert, and Settings views in the GUI

### Changed

- **Breaking**: All functionality moved to `photorganizer` package. Use `photorganizer` CLI or
  `photorganizer-gui` instead of the old root scripts.
- **Breaking**: Cloud backup features removed (will return as optional plugins in a future
  release)
- **Breaking**: AI features (tagging, face recognition) removed (will return as optional plugins
  in a future release)
- Logging is now two-tier: detailed logs to `photo_organizer.log`, user-facing messages to
  the GUI log panel (the legacy stdout redirection dropped logs)

### Fixed

- Logging no longer silently drops log records (the legacy app's stdout-redirection hack lost
  records; v2 uses a Qt signal/slot bridge)

### Removed

- Legacy root scripts moved to `legacy/` for reference
- Old `setup.py` (replaced by `pyproject.toml` with hatchling)
- Cloud backup integration (Dropbox, Google Drive, S3)
- AI features (smart tagging, face recognition, image enhancement)

## [1.x] — Legacy

See `legacy/` directory for the v1.x codebase.
- Monolithic root scripts (`photo_organizer.py`, `photo_organizer_app.py`, etc.)
- Cloud backup integration
- AI features
