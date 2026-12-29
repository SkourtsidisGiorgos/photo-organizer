# Changelog

All notable changes to Photo Organizer are documented in this file.

## [Unreleased]

A safety and correctness pass over everything that copies, moves, or deletes photos.

### Fixed

- **Two jobs at once** can't get in each other's way any more, not even from two windows or a terminal. Before,
  emptying the trash while a deletion was being undone lost the photos that weren't back yet; two reviews in Clean
  could each delete the copy that the other one kept; two imports with the same file names both failed; and a check
  for damage called photos unreadable that were being deleted. A drive that is in use isn't removed either.
- **Deleting in a folder inside the library**, such as one year opened in the Gallery or given to `dedupe` or
  `clean-blur`, now uses the trash of the library. That folder got a hidden trash of its own before, so the next sync
  didn't know about the deletion and brought the photos back. Such a folder can't become a library of its own either.
- "Delete from the other drive" also finds the other drive if a folder was typed with a slash at the end.
- **Photos without a date inside**, such as those from WhatsApp, are read much faster. `exiftool` was started for each
  of them, which takes up to a second, to look for a date that isn't there. If `exiftool` runs in a sandbox that hides
  your files, it isn't started twice for every video any more either.
- `clean-blur --help` had the direction of `--threshold` the wrong way round: a higher number finds more photos.
- **Backup** looks at the drives again whenever you open it. After importing an SD card, it went on saying that
  nothing was due, or that both drives had all photos.
- **Backup** says so when a drive has no backup yet, or wasn't part of the last one.
- An import no longer stops with "database is locked" while new photos are being read on another page.
- **Settings** survive a crash while they are saved, and a second window no longer overwrites those of the first.
- `dedupe --delete` leaves a group alone if the copy to keep has disappeared since the search.
- Rows with an uncertain date can be read in the dark theme.
- **Import from phone**: both drives now know what was imported, not only the one the files went to first. If
  that one had failed, photos you deleted on purpose would have come back from the phone.
- **Sync** no longer copies back files you cleaned from one drive, copies files again because they are
  in another folder, or reports drives as identical when some files could not be read. Files that
  changed after the compare are left alone, and replaced versions go to the trash.
- **Dates**: capture times were shifted by their time zone offset, which put some photos in the wrong
  month. Videos and DNGs now get the right local time, and dates in file names are used.
- **Organize** never overwrites one source file with another, compares whole files before calling them
  duplicates, and can be run again on its own output without changing anything.
- **Organize** no longer empties albums (`2024/12/Christmas`), `Screenshots` and `Chats` into the month
  folders when it is run on the library itself, and the **Dashboard** no longer calls them misplaced.
- **Import from phone**: Cancel no longer cuts the phone off in the middle of a file, which could leave its
  connection stuck. Copies that are not needed any more don't stay on the computer.
- **Import** lists files you already have with the place where they are, not with a made-up name.
- **Import** says "do not format the source" whenever a file failed or was left behind.
- **Dates** of videos are read even when exiftool is sandboxed (firejail, snap) and can't open the folder.
- **Trash** still works after a drive is mounted at another path, and failed restores can be retried.
- **Clean pairs** only matches a JPG with a DNG in the same folder taken at the same moment.
- **Clean** in the app deletes only the files it listed, even if the options were changed since.
- **Convert** skips existing JPGs, turns portrait photos upright, and keeps camera, date and GPS data.
- **Gallery**: portrait photos are shown upright, and thumbnails (also in Duplicates) are no longer
  stretched to a square. The full-size view no longer shows the previous photo under the next one's
  name while that loads, and shows its hint for videos.
- **App**: closing the window during a job no longer crashes; results of old jobs no longer reach
  closed screens; Cancel works in Clean, Duplicates and Convert; the log file is written.
- **Sync** remembers what you cleaned up before the first compare, and a file that was deleted once,
  came back, and then got lost counts as lost again.
- **Import** keeps a RAW and its JPG, or a Live Photo and its video, under one name even when that
  name has to change. Apart, one half could be taken for part of a different photo.
- **Dates**: photos from a camera whose clock was never set (1970, 1980, or a year in the future) are
  dated by file name or file time instead.
- **Dashboard** and `stats` judge misplaced files by your folder template, not always by `YEAR/MM`.
- **Settings** and the start-up clean-up no longer freeze the window while they read a drive.
- `--quiet` and the "Log level" setting work again.
- A damaged, busy, or read-only index is explained in one line. `index verify` without an index says
  that nothing was checked instead of passing. File names with square brackets are shown in full.

### Added

- **Help**, a page with a manual: what to do with a full SD card or phone, photos you don't need, a photo deleted by
  mistake, or a broken drive.
- **Backup**, the page the app now opens with: one button imports from the phone, syncs both drives, and
  then asks whether to free up space on the phone. It finds the drives by itself, also under a new name.
- **Reminders** on that page: an old backup or check, files that are on one drive only, and a drive that
  reports problems. They are there without the drives, too. `drives` shows the same in a terminal.
- **Similar photos** in Clean, and `similar`: finds small copies and near-identical shots, to compare side by
  side and delete from both drives. Nothing is chosen for you.
- **Safely remove drives**, and `eject`: closes and stops the drives, or names the program that still uses
  them. A drive that is connected but doesn't open is pointed out, and can be repaired after a question.
- **Blurry** in Clean remembers how sharp each picture is. The first search of a library reads every picture and
  takes about half as long as before; the next ones only read new pictures, also with another limit.
- **Drive health** remembers the number of damaged spots of each drive. It warns when the number grows, not
  for a few old ones.
- **Clean** shows the photos it found in Blurry, Small images and JPG + RAW, so you can look at them and
  choose. Nothing is marked for deletion until you click it.
- **Clean** deletes from both drives at once on every tab, with undo. On the other drive a file stays if the
  copy, better photo or RAW that you keep isn't there.
- **Gallery** and **Dashboard** open the library by themselves, and folder fields fill in with it.
- The app remembers the size of its window.
- **History**, and `history`: what was done with the photos and when, saved on both drives.
- **An icon in the applications menu**: `packaging/install-linux.sh` installs the app for the current user.
  `menu-icon` and a button in Settings add only the icon.
- **Import from phone** in the Import screen, and `import-phone`: copies new photos and videos straight
  from a phone connected by USB. It continues after an interruption, and only copies what is new.
- **Free up phone space**, and `free-phone-space`: deletes photos from the phone that are on both drives,
  after reading back both copies. Only for files imported from now on, because older imports didn't keep
  the checksum that this needs.
- **Gallery** can delete the photos you select, from both drives at once, with undo. It lists folders
  outside `YEAR/MM`, such as `Chats/WhatsApp`, on their own, and opens faster on an indexed library.
- **Gallery** shows a picture for every video, if ffmpeg is installed.
- The computer stays awake during long jobs.
- `sync run --layout`, `--deleted`, `--force`; `convert --overwrite`; `import --template`.
- The app's Sync screen shows moved, deleted and unreadable files, can re-read every file, and asks
  again before running a plan that looks like a mistake.
- Compare reads both drives at the same time when they are separate disks, which takes about half as
  long, and warns when both folders are on the same disk.
- Files that only moved to another folder are recognised, so reorganizing no longer means reading the
  whole library again. They keep the checksum from when they were known to be good.
- `stats --template` and `import --no-pair-companions`.
- More formats, including HEIC, WebP, TIFF, AVIF, CR3, M4V, 3GP and MTS.

### Changed

- **Sync** and **Import** copy small files at least twice as fast. Every copy is still read back and checked.
- A clearer app: the pages scroll instead of being squashed, the everyday ones come first, the log is
  hidden until you ask for it, warnings have a bar of their own, and the texts use plainer words.
- **Sync** opens the first tab that has something in it.
- **Gallery** shows thumbnails as soon as each one is ready, and stops loading those you scrolled past.
- Commands exit with 1 when any file failed or could not be read.
- The content index is rebuilt once for dates after upgrading. Checksums are kept.
- Tested with Python 3.14 and the newest versions of all dependencies. Only the core Qt package is
  installed now, without the browser engine that the full one brings along.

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
