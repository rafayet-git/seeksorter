# seeksorter — Simplified Technical Plan

This replaces [technical-plan.md](technical-plan.md) as the working plan. The old plan is kept for reference. Its sections on the data survey (§1), the target layout (§2), slskd completion detection (§3.1) and server deployment (§9) still apply, and are linked from here instead of repeated.

## The idea in one line

Point seeksorter at a folder. It finds every album in it and looks each album up on MusicBrainz. It writes the correct tags into the songs, then plans and moves the albums into the library based on those tags.

```
slskd webhook / sweep / CLI
        │
        ▼
scan folder ─▶ group into albums ─▶ MusicBrainz match ─▶ write tags + art ─▶ plan library ─▶ move
                                          │ no confident match
                                          ▼
                                       _review/
```

## What changes from the old plan

| Old plan | Simplified plan |
|---|---|
| MusicBrainz only for albums with poor tags or a missing release type (`needs_lookup`) | **Every album is matched on MusicBrainz.** One code path, no fast path |
| Paths built from existing tags, with fallbacks for missing ones | Tags are rewritten from MusicBrainz first. The planner then reads the clean tags, so it needs no fallbacks |
| Three statuses: `ready`, `needs_lookup`, `review` | Two: **`ready`** (matched and tagged) and **`review`** |
| Review CLI (`review list/accept/release/retry`) | **Dropped.** Fix the album in Picard and run seeksorter on it again |
| `undo` restores paths and tags | **`undo` restores paths only.** Tag changes are not journaled |
| AcoustID fingerprinting, WAV→FLAC conversion | Dropped. Untagged and WAV albums go to review |

**Unchanged from the old plan:** the slskd webhook, the completeness waiting and periodic sweep, the Docker deployment, and cover art from Cover Art Archive → Deezer → iTunes.

**Already built and kept:** scan, grouping, path sanitizing, category folders, the move journal, `undo`, dry run by default, and the safety checks.

**To rebuild:** the earlier MusicBrainz code was removed, so the MusicBrainz client and matching are written from scratch (milestone 1).

## Pipeline

### 1. Scan and group (already done)

`scan.py` and `group.py` stay unchanged. They walk the folder, read tags with mutagen and split the files into albums, including multi-album folders and `Disc N/` subfolders.

### 2. Identify on MusicBrainz (new: `identify.py`, `providers/musicbrainz.py`)

One lookup per album, never per track:

1. **If the tracks already share a `musicbrainz_albumid`,** fetch that release directly.
2. **Otherwise, search** MusicBrainz releases with the album artist, album title and track count. Take the top ~5 results and score each one from 0 to 1:
   - track count matches on every disc that is present (required; missing whole discs are allowed);
   - track-title similarity in order (`rapidfuzz`);
   - track durations within ~3 s;
   - album and artist name similarity.
3. **Accept** the best result if it scores ≥ 0.90 and beats the second one by ≥ 0.05. Otherwise the album goes to review with reason `no_match` or `ambiguous`, and its top 3 candidates are written to the review file.

Requests are rate-limited to 1 per second and cached in SQLite (`data/musicbrainz.db`), so re-runs cost nothing. Each accepted match also fetches its release group to get the release type. The User-Agent is `seeksorter/<version> (<contact>)`, with the contact from config.

### 3. Write tags and art (new: `tag.py`, `providers/coverart.py`)

For each matched album, build the new tags from the MusicBrainz release:

`album`, `albumartist`, `artist`, `title`, `tracknumber`/`tracktotal`, `discnumber`/`disctotal`, `date`, `releasetype`, `musicbrainz_albumid`, `musicbrainz_releasegroupid`, `musicbrainz_trackid`.

Local tracks are paired with MusicBrainz tracks by disc and track number. If those numbers are missing or broken, tracks are paired by title instead.

The tags are written with mutagen (FLAC, MP3, M4A, Ogg/Opus), then each file is re-read to check that they stuck. If a file fails, the album goes to review as `tag_write_failed`. Files already written keep their new tags; they are correct MusicBrainz tags, so nothing is rolled back.

**Cover art** follows old plan §4.3. Existing embedded art is never replaced. If any track has no art, seeksorter finds one cover for the album, from the first of these that has one:

1. an image already in the folder;
2. Cover Art Archive;
3. Deezer;
4. iTunes.

It then embeds that cover in the tracks that lack art. If no source has art, the album is still sorted.

### 4. Plan the library (mostly done: `plan.py`)

The planner reads the freshly written tags, so it works as it does today. After step 3 every album has complete tags, including `releasetype`, so `needs_lookup` disappears. The planner still sends an album to review when its destination folder already exists in the library.

### 5. Move (done: `apply.py`)

This step is unchanged. Moves happen only after the user confirms (`run` asks; `--yes` skips the question), are journaled, never overwrite, and remove emptied source folders.

## Triggering: slskd webhook, settle check, sweep

These are kept as designed in old plan §3.1, summarized here:

1. **Webhook.** slskd POSTs `DownloadDirectoryComplete` to `http://seeksorter:8080/hook` with a shared-secret header. seeksorter maps `/downloads/X` → `/music/download/X`, checks the path stays inside the downloads root, and queues a job in SQLite.
2. **Settle check.** A job runs only once no file in the folder has changed for `settle_minutes` (default 2) and nothing for it remains in slskd's `incomplete/`.
3. **Completeness.** After the MusicBrainz match, if tracks are missing *within* a disc that is present, the job waits and retries (every 30 min, up to 24 h), then goes to review as `incomplete`. Missing whole discs are fine.
4. **Sweep.** Every 30 min, any folder in `download/` with no job goes through the same settle check. This covers missed webhooks and restarts.

The `seeksorter serve` command runs the webhook server, job worker and sweep in one process.

## Deployment

This is kept as designed in old plan §9. seeksorter runs as its own container in slskd's `compose.yml`:

- it runs as user `1000:1000`;
- it uses the same `/home/tera/Music:/music` mount as slskd;
- it has a read-only mount of `incomplete/`;
- `data/` holds `config.yml`, the job and journal database, and the MusicBrainz cache.

slskd's `integrations.webhooks` points at `http://seeksorter:8080/hook`.

## Plan vs. apply

| Command | Network | Writes tags/art | Moves files |
|---|---|---|---|
| `seeksorter scan DIR` | yes (cached) | no | no |
| `seeksorter run DIR --library LIB` | yes (cached) | only after you confirm (or `--yes`) | only after you confirm |
| `seeksorter serve` | yes | yes | yes |
| `seeksorter undo` | no | no | moves files back |

A dry run shows the match and score for each album, the tag changes (old → new), and the final destination path. The planner builds those paths from the new tags held in memory, without writing them to disk.

## Review

An album goes to `_review/<original folder>/` with a `seeksorter-review.json` that gives the reason and the candidate MusicBrainz URLs. Reasons:

- `no_match`
- `ambiguous`
- `incomplete`
- `untaggable_format` (WAV)
- `tag_write_failed`
- `destination_exists`
- `unassigned_files`

To fix an album, tag it in Picard and run seeksorter on `_review/<folder>` again, or drop it back into `download/` for the sweep to pick up. Albums with a `musicbrainz_albumid` match directly.

When MusicBrainz can't be reached (`api_error`), the album is left in place instead of moved to review, so the next run or sweep retries it.

## Code changes

```
src/seeksorter/
  providers/
    musicbrainz.py NEW  rate-limited, cached HTTP client (httpx, JSON API)
    coverart.py    NEW  CAA → Deezer → iTunes
  identify.py      NEW  candidate search + scoring + per-disc completeness
  tag.py           NEW  build new tags, write, verify, embed art
  server.py        NEW  webhook endpoint, job queue, settle check, sweep
  db.py            NEW  jobs table (journal.py keeps the move journal)
  plan.py          DONE: needs_lookup removed, matched albums planned from their release; `held` for albums left in place (the artist fallback chain and junk handling are already gone)
  cli.py           WIRE identify → tag → plan into scan/run, add serve
Dockerfile         NEW
```

## Milestones

Already built:

- [x] **Scan + group.** Running on `~/Music` prints the correct album list, including multi-album folders.
- [x] **Path planner + dry run.** `seeksorter scan` prints the per-album plan and library tree. It can also write a CSV or JSON report.
- [x] **Apply + journal + undo.** After `run` (confirmed) and then `undo` on a copy of `~/Music`, the file list is identical to the original.

To do:

- [x] **1. MusicBrainz client + identify + scoring (rebuild).** `seeksorter scan ~/Music` prints a match and score for every album. Recorded API responses make the tests run offline.
- [x] **2. Tag writing.** `run` (confirmed) on a copy of `~/Music` writes tags that re-read correctly, then moves the albums. `undo` puts the files back.
- [x] **3. Plan from new tags.** The dry-run tree for `~/Music` looks right. `needs_lookup` is gone.
- [x] **4. Cover art (CAA → Deezer → iTunes).** Tracks with no art get one. Existing art is untouched.
- [ ] **5. Webhook + settle check + sweep.** A replayed `DownloadDirectoryComplete` POST is processed. A partial album waits, then goes to review.
- [ ] **6. Docker + server deploy.** A real slskd download is sorted automatically.
- [ ] **7. Migrate `main/` on the server.** `main/` is sorted into `library/`, the review folder is worked through, and the slskd share is switched to `library/`.

## Tests

These are added to the existing pytest suite, which uses ffmpeg-generated silent files and recorded API responses:

- a tagged album with an MB ID → direct lookup, tags rewritten, placed in the right category;
- a badly tagged album → found by search and fixed;
- two equally good candidates → review as `ambiguous`;
- no candidates → review as `no_match`;
- multi-disc album → correct `discnumber`/`disctotal`, flat `D-NN` file names;
- missing whole disc → sorted normally; missing tracks within a disc → waits, then `incomplete`;
- existing embedded art → unchanged; no art → filled from CAA, then Deezer when CAA has none;
- webhook → a valid payload queues a job; a bad token or a path outside `/downloads` is rejected;
- a folder with no webhook → picked up by the sweep;
- `undo` → files back at their original paths.
