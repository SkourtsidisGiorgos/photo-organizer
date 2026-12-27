# Changelog

All notable changes to Photo Organizer are documented in this file.

## [Unreleased]

A safety and correctness pass over everything that copies, moves, or deletes photos.

### Fixed

- **Sync** no longer copies back files you cleaned from one drive, copies files again because they are
  in another folder, or reports drives as identical when some files could not be read. Files that
  changed after the compare are left alone, and replaced versions go to the trash.
- **Dates**: capture times were shifted by their time zone offset, which put some photos in the wrong
  month. Videos and DNGs now get the right local time, and dates in file names are used.
- **Organize** never overwrites one source file with another, compares whole files before calling them
  duplicates, and can be run again on its own output without changing anything.
- **Import** says "do not format the source" whenever a file failed or was left behind.
- **Trash** still works after a drive is mounted at another path, and failed restores can be retried.
- **Clean pairs** only matches a JPG with a DNG in the same folder taken at the same moment.
- **Clean** in the app deletes only the files it listed, even if the options were changed since.
- **Convert** skips existing JPGs, turns portrait photos upright, and keeps camera, date and GPS data.
- **Gallery**: portrait photos are shown upright.
- **App**: closing the window during a job no longer crashes; results of old jobs no longer reach
  closed screens; Cancel works in Clean, Duplicates and Convert; the log file is written.

### Added

- `sync run --layout`, `--deleted`, `--force`; `convert --overwrite`; `import --template`.
- The app's Sync screen shows moved, deleted and unreadable files, can re-read every file, and asks
  again before running a plan that looks like a mistake.
- More formats, including HEIC, WebP, TIFF, AVIF, CR3, M4V, 3GP and MTS.

### Changed

- Commands exit with 1 when any file failed or could not be read.
- The content index is rebuilt once for dates after upgrading. Checksums are kept.

### Removed

- The "Trash backend" setting. It never had any effect: files always went to the app's own trash.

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
- Logging is now two-tier: detailed logs to `photorganizer.log`, user-facing messages to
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
