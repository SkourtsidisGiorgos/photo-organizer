# Prompt 17 — AI plugin: faces, semantic search, smart tags (local-only)

**Phase:** Extensibility · **Depends on:** 11 (plugin interface), 01 (index), 08
(gallery hosts results UI) · Detailed version of
`docs/rewrite/90-future-plugins.md` §90.2 — **rebuild, do not port** legacy
`ai_features.py`.
**Recommended model:** Claude Opus

## Goal

Find memories by *content*: "photos of grandma", "beach sunset", "the dog". Three
capabilities behind one optional plugin: **face clustering** (group by person, name
once, find everywhere), **semantic search** (natural-language query over CLIP-style
embeddings), and **smart tags** (a small keyword vocabulary per photo). Everything
runs **locally** — these are private memories; no bytes leave the machine. Heavy by
nature (model downloads, hours-long first index of a big library), so it ships as
`pip install photorganizer[ai]` and degrades to absence cleanly.

## Context you must respect

- Plugin package via the prompt-11 contract; `core/` never imports it. Model deps
  (torch/onnxruntime + model weights) isolated in the extra.
- **Non-destructive by definition**: results live in the plugin's own tables inside
  the library's `.photorganizer/` SQLite (rowids keyed by content hash, like
  prompt 15) plus optional XMP sidecar export. Original files are never written.
- Long work through the worker spine + `ProgressReporter`, resumable (journal
  pattern from prompt 10): a 50k-photo first run **will** be interrupted; restarting
  must continue, not redo.
- Model choice criteria (pick concrete ones and justify in the PR): runs acceptably
  on CPU, permissive license, downloadable at first use to a local cache with
  checksum verification and a clear consent prompt ("will download ~600 MB").
  Suggested starting points: CLIP-family for embeddings (open weights), a compact
  face detector+embedder (e.g. insightface-class models via onnxruntime). ONNX
  preferred over a full torch dependency if it keeps the extra slim.

## Requirements

### Indexing pipeline
- One pass per photo (incremental by content hash — skips already-processed, like
  prompt 01): decode thumbnail-size pixels (reuse the shared thumbnail cache),
  compute CLIP embedding, run face detection → per-face embeddings + boxes,
  optional tag scores (zero-shot from the CLIP embedding against a curated label
  vocabulary — no separate tagger model needed initially).
- Batch for throughput, cap memory, cancellable, journal-resumable; videos: embed a
  poster frame only.
- CLI: `photorganizer ai index <root>` with progress and ETA; `ai status` shows
  coverage ("38,412 / 41,003 photos indexed").

### Faces
- Cluster face embeddings (incremental clustering — new photos join existing
  clusters without full re-cluster). GUI: a People section (plugin-mounted into the
  gallery sidebar): clusters as face-crop tiles, name a cluster, merge clusters,
  mark not-a-face. Named people are searchable and become virtual-album-like views;
  names persist by cluster id + exemplar hashes so re-clustering keeps identities.
- Confidence handling: borderline faces land in a "confirm these?" queue per person
  rather than silently polluting clusters.

### Search
- One search box (extends the gallery filter row): free text → CLIP text embedding
  → top-K nearest photos above a similarity floor, shown in the standard grid
  ranked by score; combinable with year/person filters. Latency target: <1 s over
  50k embeddings (brute-force numpy over memory-mapped vectors is fine at this
  scale — no vector-db dependency without measured need).
- CLI: `photorganizer ai search <root> "beach sunset" --top 20` (paths + scores).

### Tags
- Zero-shot scores against a shipped ~100-label vocabulary (editable text file);
  store top labels above threshold. Surface as gallery filter chips and in the
  dashboard ("most common: beach ×812, food ×402"). Optional export to XMP
  `dc:subject` sidecars (explicit action, never automatic).

## Edge cases
- No GPU, old CPU: works (slow) — first-run dialog estimates time and offers
  "index overnight" (just keeps running with progress; no scheduler).
- Corrupt/undecodable images: skipped + logged, pipeline continues.
- Model download interrupted/checksum mismatch: clean retry, no half-cached model.
- Plugin uninstalled later: its tables remain (harmless) ; reinstall picks them up;
  app without plugin never touches them.
- Two people who look alike / one person across 30 years: merging must be easy and
  reversible (unmerge restores prior clusters).

## Done when
- Synthetic + small real-photo fixture set: indexing is incremental and resumable
  (kill mid-run → restart completes without reprocessing), faces cluster and a
  named person's view shows their photos, text search returns the planted matching
  image in top-3, tags appear as filters.
- Everything runs offline (tests run with network blocked after model-cache warm-up;
  model download path itself is mocked in CI).
- App without the extra installed: zero trace beyond the disabled plugin entry.
- `ruff` + `mypy` clean; pipeline, clustering persistence, and search ranking
  unit-tested; GUI logic offscreen-Qt tested.
