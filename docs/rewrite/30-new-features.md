# Prompt 30 — New features

**Phase:** Features · **Depends on:** rewrite (01–12) complete · **Hand to:** one agent per
feature. Each is independent and self-contained.

> Build on the established architecture: core stays GUI/CLI-agnostic and `print`-free,
> operations are plan-then-execute, progress flows through `events.ProgressReporter`, GUI
> work runs on prompt-08 workers with logs via the log bus.

## 30.1 — Undo / trash-based deletion
Make destructive ops (dedupe, blur/small/pair cleaners) reversible by moving "deleted" files
to a managed trash folder (or the OS trash via `send2trash`) with a manifest, plus an **Undo
last operation** action in the GUI and a `photorganizer undo` CLI command. **Done when** a
delete can be fully undone and the manifest survives a restart; tested.

## 30.2 — Duplicate review UI (visual)
A side-by-side viewer for duplicate groups (thumbnails, size, date, dimensions) letting the
user pick which to keep before deleting, instead of trusting the auto keep-rule. **Done
when** a user can review groups, override the keeper, and delete the rest from the GUI.

## 30.3 — Library dashboard / stats
A read-only overview of a chosen library: counts by year/month, by file type, total size,
date range, count of low-confidence-date files, estimated duplicates. (Generalizes the
legacy `print_statistics` and `compare_folders.sh`.) **Done when** pointing at a folder
renders a stats panel and an exportable report.

## 30.4 — Folder compare / merge
Port and modernize `compare_folders.sh`: compare two libraries, show files present in one but
not the other (by content, not just name), and offer to merge missing files into a target
via the organizer. **Done when** comparing two trees lists true differences and can merge the
gap; tested.

## 30.5 — Video support parity
Ensure videos (`.mov .mp4 .avi`) are first-class everywhere: dated via exiftool
`MediaCreateDate/TrackCreateDate`, organized, dedup-able, and excluded from image-only
cleaners (blur/small) gracefully. **Done when** a mixed photo+video tree organizes correctly
and image-only cleaners skip videos with a clear log.

## 30.6 — Watch folder / auto-import
An optional background watcher (e.g. an "Import" folder) that auto-organizes new files as
they arrive, with notifications and a dry-run-first safety prompt. **Done when** dropping a
file into the watched folder files it into `YEAR/MM/` automatically, toggleable in Settings.
