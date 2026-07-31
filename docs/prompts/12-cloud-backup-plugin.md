# Prompt 12 — Cloud backup plugin (the off-site third copy)

**Phase:** Storage safety · **Depends on:** 11 (plugin interface), 01 (checksum
index) · Detailed version of `docs/rewrite/90-future-plugins.md` §90.1 — **rebuild,
do not port** legacy `cloud_backup.py`.
**Recommended model:** Claude Opus

## Goal

The owner keeps two copies on two local drives — that survives one drive dying but
not fire, flood, or theft. Complete the 3-2-1 rule: an **encrypted, incremental,
verifiable off-site copy** in commodity cloud storage. This is backup, not sync-and-
share: upload changed files, verify what's stored, restore when disaster strikes.
Trust properties mirror the local sync engine: checksums everywhere, nothing believed
until verified.

## Context you must respect

- Ships as a plugin package (`photorganizer-backup`, extra:
  `pip install photorganizer[backup]`) via the prompt-11 contract. `core/` untouched
  except genuinely generic helpers.
- Reuse prompt 01's index as the source of truth for local content (hashes already
  computed — never re-hash for backup planning).
- Long ops through `ProgressReporter` + cancel token; plan/execute split; restore
  uses temp-name → verify-hash → atomic-rename like sync (prompt 02).
- Legacy `cloud_backup.py` is reference for *intent only* (per-service auth flow,
  backup-folder naming); copy no code.

## Requirements

### Backend interface (one contract, start with one backend)
- A small `StorageBackend` protocol: `put(key, stream, size) -> etag/hash`,
  `get(key) -> stream`, `list(prefix)`, `delete(key)`, `stat(key)`.
- First backend: **S3-compatible** (covers AWS, Backblaze B2, Wasabi, MinIO — the
  cheap-archival sweet spot) via `boto3`. Design the interface so a
  Drive/Dropbox backend is a follow-up, not a rewrite.
- Credentials in the OS keyring (`keyring` lib), never plaintext config; CLI
  `backup configure` prompts and stores; config holds only non-secrets (bucket,
  endpoint, prefix).

### Encryption (non-negotiable — these are private memories on rented disks)
- Client-side encryption before upload: age or libsodium sealed-box style via a
  well-maintained library — no hand-rolled crypto. One master key/passphrase; store
  the key in the keyring, and **force the user through a recovery-phrase export step**
  ("print this and keep it with your passport") before the first backup runs —
  an unrecoverable key turns the off-site copy into noise.
- Filenames/paths are also sensitive: store objects under content-hash keys with an
  encrypted manifest mapping paths ↔ objects, rather than mirroring the folder tree
  in plaintext.

### Operations
1. **`plan`** — diff local index vs remote manifest: to-upload (new/changed),
   remotely-orphaned (deleted locally; kept by default — it's a backup — pruned only
   by explicit retention command). Typed plan with counts + bytes.
2. **`run`** — upload with N-way concurrency, per-file verify (compare backend's
   returned checksum/etag with the encrypted payload's expected value), resumable
   (interrupt → re-plan skips uploaded objects; content-hash keys make this free).
   Update the remote manifest atomically (upload new manifest, then flip a pointer
   object) so a crashed run never corrupts it.
3. **`verify`** — spot-check or full: confirm objects exist with expected size/etag;
   `--deep` downloads a sample (or all) and re-hashes. Non-zero exit on discrepancy.
4. **`restore`** — whole library or subtree (`--path 2023/07`) to a target folder:
   download → decrypt → hash-verify → atomic rename. Restore is *the* feature —
   test it as hard as backup.
5. **`status`** — last backup time, object count, remote bytes, estimated monthly
   cost at configured $/GB (transparency drives good backup habits).

### Frontends
- CLI group: `photorganizer backup configure|plan|run|verify|restore|status`
  (dry-run defaults, `--execute` to act).
- GUI view (via plugin mount): status card (last backup, remote size, verified),
  Backup-now with live progress, restore wizard (pick month/subtree → target),
  first-run setup flow covering credentials, passphrase, and recovery export.

## Edge cases
- Upload interrupted mid-file: no partial objects visible under final keys
  (content-hash keying + backend multipart handles this; verify anyway).
- Local file changes between plan and upload: detect (size/mtime recheck), re-hash,
  upload current bytes under the correct key.
- Remote manifest and objects drift (manual bucket tampering): `verify` reports;
  `run` repairs by re-uploading missing objects.
- Two machines backing up different libraries to one bucket: prefix isolation,
  refuse mismatched library ids.
- Wrong passphrase on restore: clear error before any bytes land.

## Done when
- Round trip against a local MinIO (docker) in tests: back up a synthetic library,
  wipe local, restore, byte-identical (hash comparison).
- Incremental run after touching 3 files uploads exactly 3 objects + manifest.
- `verify --deep` catches a deliberately corrupted remote object.
- Interrupted upload resumes without re-uploading finished objects.
- Keys live in keyring; recovery-export step is unskippable on first run; bucket
  listing shows no plaintext filenames (test asserts).
- Plugin absent → app unaffected. `ruff` + `mypy` clean.
