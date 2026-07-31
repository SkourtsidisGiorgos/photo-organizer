# Photo Organizer

A CLI and desktop app for organizing, cleaning, and converting your photo collection. It sorts
media into `YEAR/MM/` folders by capture date and provides tools to clean duplicates, convert
RAW files, and manage your collection.

![Photo Organizer Screenshot](resources/screenshot.png)

## Features

- **Organize**: Automatically sort photos/videos into `YEAR/MM/` folders based on EXIF capture date
  (falls back to file modification date when EXIF is unavailable)
- **Clean**: Remove duplicate photos, delete small images, and clean up redundant JPGs when you
  have the RAW file
- **Convert**: Transform RAW/DNG files to high-quality JPG with configurable quality settings
- **Both CLI and GUI**: Use from the terminal (`photorganizer`) or as a desktop app
  (`photorganizer-gui`)

## Safety

**Before running any operation:**

1. **Always use dry-run first** — all operations default to `--dry-run`. Preview what will happen,
   then re-run without it to apply changes.
2. **Back up before cleaning** — the "Clean" operations delete files. Make a backup or use
   `--dry-run` to preview first.
3. **Keep RAW files** — after converting RAW to JPG, keep your original RAW files as the master
   copy. Converting is lossy even at high quality settings.

## Installation

### From source (recommended for development)

```bash
# Create a virtual environment
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate

# Install in editable mode with dev dependencies (test tools, linters, PyInstaller)
pip install -e ".[dev]"

# Or with uv (faster)
uv venv && uv pip install -e ".[dev]"
```

### From a packaged binary

Linux users can download a pre-built `photorganizer-gui` bundle (built with PyInstaller).
Extract the archive and run the `photorganizer-gui` binary inside. See the
[release page](https://github.com/gskourtsidis/photo-organizer/releases) for downloads.

Build your own bundle:
```bash
make build-gui
# Run the bundled app
dist/photorganizer-gui/photorganizer-gui
```

## Usage

### CLI

```bash
# Show all subcommands
photorganizer --help

# Organize photos (dry-run by default!)
photorganizer organize /source/photos /organized

# Organize for real (no dry-run)
photorganizer organize /source/photos /organized --no-dry-run

# Remove duplicates (dry-run)
photorganizer clean duplicates /my/photos --dry-run

# Convert RAW to JPG
photorganizer convert /raw/files /jpg/output --quality 90
```

### GUI

Launch the desktop app:
```bash
photorganizer-gui
```

The GUI provides the same operations with a friendly interface:

1. **Organize**: Select source/dest directories, choose whether to move vs copy, and run.
   A progress bar shows real-time status. The log panel below records all actions.

2. **Clean**: Three tools available:
   - **Duplicates**: Find and remove duplicate photos (compares size, then pixel-perceptual hash)
   - **Small images**: Remove images below a dimension threshold (e.g., 500x500)
   - **JPG when RAW exists**: Delete JPG files when a matching RAW/DNG with the same base name exists

3. **Convert**: Convert RAW/DNG to JPG. Choose the output quality (higher = better but larger).
   Uses the `rawpy` library for high-quality demosaicing.

4. **Settings**: Persist common paths and options across sessions.

### Development

```bash
make lint        # ruff check
make format      # ruff format
make typecheck   # mypy src
make test        # pytest (headless Qt tests)
make check       # Run all CI checks locally
```

## How Year/Month Organization Works

The organizer reads each photo's EXIF capture date (DateTimeOriginal) and creates a folder
structure like:

```
organized/
  2023/
    01_January/
      IMG_20230101_120000.jpg
    02_February/
      ...
```

When EXIF is unavailable (e.g., for some video files or PNGs without metadata), the app falls
back to the file's modification time (`mtime`). Month names are localized and zero-padded
for consistent sorting.

## What Changed in v2.0

This is a complete rewrite of the original app. The new version:

- **Separates core logic from UI** — a `core/` package with pure operations, separate from
  CLI (`cli/`) and GUI (`gui/`)
- **Fixes logging** — the legacy app's stdout redirection silenced logs; v2 has a two-tier
  system: raw logs to file, curated messages to the GUI log panel
- **Drops cloud/AI features** — cloud backup and AI tagging are not included in v2.0.
  They may return as optional plugins in a future release. See
  [`docs/rewrite/90-future-plugins.md`](docs/rewrite/90-future-plugins.md) for the plan.

The legacy app lives in `legacy/` for reference.

## License

MIT License — see [`LICENSE`](LICENSE) for details.

## Contributing

Contributions welcome! Run `make check` before submitting a PR. The rewrite plan is in
[`docs/rewrite/00-OVERVIEW.md`](docs/rewrite/00-OVERVIEW.md).
