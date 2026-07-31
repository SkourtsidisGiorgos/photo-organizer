# Legacy Photo Organizer

This directory contains the legacy monolithic photo organizer application (v1.x).

These files are kept for reference only — they document the original behavior and implementation
before the v2.0 rewrite. The new app lives in `src/photorganizer/` and should be used instead.

## Files

- `photo_organizer.py` — Core organizer logic (CLI)
- `photo_organizer_app.py` — Legacy PySide5 GUI application
- `photo_organizer_launcher.py` — Launcher script
- `remove_duplicates.py` / `remove_duplicates_fast.py` — Duplicate detection
- `blur_detector.py` — Blurry image detection
- `small_image_cleaner.py` — Small image removal
- `dng_jpg_cleaner.py` — Clean redundant JPG when RAW exists
- `raw_to_jpg.py` — RAW to JPG conversion
- `cloud_backup.py` / `cloud_backup_ui.py` — Cloud backup integration (removed in v2.0)
- `ai_features.py` — AI features (tagging, face recognition) — not in v2.0
- `splash_screen.py` / `splash_image.png` — Splash screen assets
- `setup.py` — Legacy packaging script
- `compare_folders.sh` — Utility script

Do not modify these files — they are archived for reference only.
