# Photo Organizer

A CLI and desktop app for organizing, cleaning, and converting your photo collection. It sorts
media into `YEAR/MM/` folders by capture date and provides tools to clean duplicates, convert
RAW files, and manage your collection.

**[How to use it](src/photorganizer/gui/resources/manual.md)**: a manual with steps for everyday situations, such as new
photos on an SD card, a full phone, or a broken drive. The app shows it on its **Help** page.

## Features

- **Back up now**: One button copies new photos from your phone, makes both drives the same, and offers
  to free up space on the phone
- **Reminders**: The app opens with what needs attention: an old backup, a file that has only one copy,
  a drive that is wearing out
- **Import**: Copy new photos from a phone, camera, or SD card into your library, skip what is
  already there, and tell you whether the card can be formatted
- **Organize**: Automatically sort photos/videos into `YEAR/MM/` folders by capture date
- **Sync**: Keep the same library on two drives, so either one is a full backup
- **Check**: Find files that have silently changed on disk (bitrot), and restore them from the
  other drive
- **Clean**: Remove duplicate photos, blurry or tiny images, and redundant JPGs when you have the
  RAW file. Everything goes to a trash folder first and can be restored
- **Similar photos**: Compare near-identical shots, or a photo and its small WhatsApp copy, side by side
  and keep the best
- **Convert**: Transform RAW/DNG files to high-quality JPG with configurable quality settings
- **Both CLI and GUI**: Use from the terminal (`photorganizer`) or as a desktop app
  (`photorganizer-gui`)

## Safety

- **`organize` and `convert` write straight away.** Try `organize` with `--dry-run` first. By default
  it copies and leaves the source alone; `--move` moves.
- **Everything else only shows a plan** until you add `--execute` (`import`, `sync run`) or
  `--delete` (`dedupe`, `clean-blur`, `clean-small`, `clean-pairs`).
- **Files are checked after copying.** A copy is read back and compared before it gets its real
  name, so an interrupted run leaves no half-written photo.
- **Nothing is deleted outright.** Removed and replaced files move to `.photorganizer/trash/` inside
  the library. `photorganizer undo <library>` puts the last batch back. The trash uses disk space
  until you empty it with `photorganizer trash purge`. The desktop app empties batches older than
  30 days when it starts, for the folder chosen in Settings.
- **One job at a time.** Only one job can change a library, whether it was started on another page, in a second
  window or in a terminal. The next one waits a few seconds, and then says what is in the way. Looking at photos and
  searching always works.
- **The trash is not a backup.** It is on the same drive as the photos.

## Installation

### On a Linux desktop

```bash
git clone https://github.com/SkourtsidisGiorgos/photo-organizer.git
photo-organizer/packaging/install-linux.sh
```

This installs the app for you alone, in `~/.local/share/photorganizer`, with an icon in the applications
menu. Run it again after `git pull` to update, or with `--remove` to take it off. Python 3.11 or newer is
needed; with [uv](https://docs.astral.sh/uv/) it is faster.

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
[release page](https://github.com/SkourtsidisGiorgos/photo-organizer/releases) for downloads.

Build your own bundle:
```bash
make build-gui
# Run the bundled app
dist/photorganizer-gui/photorganizer-gui
```

## Usage

### Back up with one button

Open the app. The **Backup** page finds your drives when they are connected, and shows when they were last
backed up and checked, how healthy they are, and what needs attention. It remembers this, so it can also
remind you while the drives are in a drawer.

**Back up now** does three things in a row:

1. Copies new photos from the phone, if one is connected, to drive A. You choose which groups (camera,
   screenshots, WhatsApp…).
2. Copies whatever is missing on either drive to the other one.
3. Shows what is now on both drives, and asks whether to delete it from the phone.

It never decides for you: files with the same name but different content, moved files and deleted files are
left alone and listed. The Sync page is the place to decide about them. **Check for damaged files** reads
everything on both drives, which takes hours. If you stop it, it goes on where it was when you start it again
within a day.

**Safely remove drives** closes both drives, stops them, and tells you when you can unplug them. If a program
still uses a drive, it says which one. A drive that is unplugged while it is in use is marked as "not closed
properly", and Linux doesn't open it the next time. The page then says so, and can repair it after asking you.

The **History** page lists what was done with your photos: imports, syncs, deletions, checks. The list is saved
on both drives, and each sync gives either drive the lines of the other one. It is only for you to read. What has
to be copied is always found out by comparing the drives. A sync also shares the list of files that came from
your phone, so if one drive fails, the other one knows what was imported before and what you deleted on purpose.

In a terminal, `photorganizer drives` shows the same state and reminders, and exits with 1 if something is
urgent. `photorganizer eject` removes the drives safely, and `photorganizer history` shows the history.

The health of a drive comes from the drive itself (S.M.A.R.T., through UDisks on Linux). A few damaged spots
that the drive has replaced are normal, as long as their number stays the same. The app remembers the number
for each drive, and warns you when it grows. Some USB adapters don't pass this information on, and a drive can
fail without a warning, so it doesn't replace the second copy.

### Keeping two drives the same

```bash
# 1. New photos go to one drive first (shows the plan; add --execute to copy)
photorganizer import /media/sdcard "/media/me/DISK A/photos"

# 2. See how the two drives differ. Your photos are only read.
photorganizer sync compare "/media/me/DISK A/photos" "/media/me/DISK B/photos"

# 3. Copy whatever is missing on either side (add --execute to write)
photorganizer sync run "/media/me/DISK A/photos" "/media/me/DISK B/photos"

# 4. Check that both drives now have the same files
photorganizer sync verify "/media/me/DISK A/photos" "/media/me/DISK B/photos"
```

The first compare reads every file on both drives, which can take hours for a large library. Two
separate disks are read at the same time, at roughly 45 minutes per 250 GB for a USB hard disk. Later
ones, and `sync verify`, only read what is new or changed: they trust files whose size and date are
the same as last time. A failing disk can damage a file without changing either, so every few months
run `sync compare` with `--deep-verify`, which reads everything again.

`sync run` copies in both directions and does not replace or remove anything by itself. You decide:

| Situation | Default | Option |
|---|---|---|
| Same name, different content | left alone | `--resolve keep-a` / `keep-b` |
| Same photo in different folders | left alone | `--layout keep-a` / `keep-b` |
| Deleted from one drive with this app | left alone | `--deleted apply` / `restore` |
| Can't be read on one drive | reported, exit code 1 | |

`--mode mirror` makes B a copy of A instead; add `--allow-delete` to also move files that are only
on B to B's trash. A plan that looks like a mistake, such as one removing a large part of a drive or
mirroring in the opposite direction to last time, is refused unless you add `--force`.

#### A simple routine

Once both drives are the same, it is easiest to let one of them lead. Import, organize, and clean only
on drive A. Then make B follow, without having to decide about each moved or deleted file:

```bash
photorganizer sync run "/media/me/DISK A/photos" "/media/me/DISK B/photos" \
    --mode mirror --allow-delete            # look at the plan, then add --execute
```

What this replaces or removes on B goes to B's trash. Remove B safely when it is done: a drive that is always
connected shares every power surge and mistake with the other one. Two drives in one home can still be
lost together, so keep a third copy of what matters most somewhere else.

### Import from a phone

In the app: **Import**, then **Import from phone…**. Connect the phone with a USB cable, unlock it, and
choose "File transfer" on it. **Find photos** shows what is new: camera, GoPro,
screenshots, chats, other apps.

```bash
photorganizer import-phone "/media/me/DISK A/photos"                  # what is new on the phone
photorganizer import-phone "/media/me/DISK A/photos" --execute        # camera, GoPro, screenshots
photorganizer import-phone "/media/me/DISK A/photos" --only whatsapp --execute
```

Nothing on the phone is changed. The library remembers what it got from which phone, so the next import
only copies new files, and pictures you deleted from the library don't come back. Screenshots go to
`Screenshots/` and chats to `Chats/`, apart from your photos. This needs a Linux desktop that shows phones
in its file manager. It is tested with Android; iPhones are supported but untested.

**Free up phone space**, on the same screen, deletes photos from the phone once they are on both drives:

```bash
photorganizer free-phone-space /drive-a/photos /drive-b/photos              # show what could go
photorganizer free-phone-space /drive-a/photos /drive-b/photos --execute    # delete it, after asking
```

A file is deleted only if it was imported, hasn't changed since, and both copies were just read back from
two different disks without a fault. Everything else stays, with the reason. Photos of the last 30 days stay
too, unless you choose otherwise (`--keep-days`). Deleting from a phone can't be undone.

### Similar photos

In the app: **Clean**, then **Similar photos**. It finds two kinds: the same picture in another size, such as
what WhatsApp made of a photo, and photos of one view taken within 30 seconds. They are shown side by side,
the largest and sharpest first (★). **Everything is kept until you untick it**, because two pictures can look
alike and still differ in what matters. What you delete goes to the trash of both drives, and **Undo** brings
it back.

The first run reads every picture, which takes roughly 15 minutes for 15,000 pictures on a USB hard disk. After
that it only reads new ones. `photorganizer similar /my/photos` lists the groups and deletes nothing. Videos and RAW files
are left out.

### Other commands

```bash
photorganizer --help                                  # every command

photorganizer organize /source /organized --dry-run   # preview
photorganizer organize /source /organized             # copy (add --move to move)

photorganizer dedupe /my/photos                       # list byte-identical duplicates
photorganizer dedupe /my/photos --delete              # move them to the trash
photorganizer clean-pairs /my/photos                  # JPGs that have a DNG of the same shot
photorganizer undo /my/photos                         # restore the last batch from the trash

photorganizer convert /raw /jpg --quality 90          # RAWs that already have a JPG are skipped
photorganizer index verify /my/photos                 # look for damaged files on one drive
```

Commands exit with 1 if any file failed, so they can be used in scripts.

### GUI

Launch the desktop app with `photorganizer-gui`. It has the same operations as the command line, plus
the backup page, a gallery and a dashboard. In the gallery you can select photos (Ctrl+click, Shift+click, or drag a box;
Space in the full-size view) and delete them from both drives at once. They go to each drive's trash,
and **Undo** brings them back. On the other drive, only a file in the same folder with the same content
is deleted. If that drive isn't connected, the next Sync lists the files under "Deleted".

**Clean** works the same way. **Similar photos**, **Blurry**, **Small images** and **JPG + RAW** show the
photos they found. Ticked photos stay: click the ones that can go, then press Delete. A double click opens a
photo in full size. With "Also delete from", the files go from both drives, and a file stays on the other
drive if the copy you keep isn't there.

The first search for blurry photos reads every picture, which takes roughly 25 minutes for 20,000 pictures on a USB
hard disk. The result is remembered, so later searches only read new ones, also if you choose another limit.

Warnings appear in a bar at the bottom of the window. **Show log** has the details.

Videos show a picture if [ffmpeg](https://ffmpeg.org/) is installed. The computer doesn't go to sleep by
itself while the app is working. Closing a laptop's lid still pauses the job until you open it again.

Scans, previews and compares never change your photos. Closing the window
during a job stops the job safely first. The full log is written to
`~/.local/state/photorganizer/logs/`.

### Development

```bash
make lint        # ruff check
make format      # ruff format
make typecheck   # mypy src
make test        # pytest (headless Qt tests)
make check       # Run all CI checks locally
```

## How Year/Month Organization Works

```
organized/
  2023/
    01/
      IMG_20230101_120000.jpg
    02/
      ...
```

`--template` changes the folders, for example `'{year}/{month_name}'`. The date comes from the first
of these that is available:

1. The capture date in the file (EXIF, or the video's own metadata), as shown on the camera's clock
2. A date in the file name, such as `IMG_20230101_120000.jpg` or `Screenshot_2023-01-01-12-00-00.png`
3. The file's modification date. These files are marked "low confidence" in previews.

A RAW and its JPG, the two halves of a Live Photo, and `.xmp`/`.aae` edits stay together. Dates in
videos and some RAW formats need [ExifTool](https://exiftool.org/) installed.

Organizing a library again leaves alone what was put somewhere on purpose: albums inside the right month,
such as `2024/12/Christmas/`, and everything in `Screenshots/` and `Chats/`.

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

MIT License.

## Contributing

Contributions welcome! Run `make check` before submitting a PR. The rewrite plan is in
[`docs/rewrite/00-OVERVIEW.md`](docs/rewrite/00-OVERVIEW.md).
