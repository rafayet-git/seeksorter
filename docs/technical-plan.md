# sortseek — Technical Implementation Plan

Companion to [rafayet-hossain-practicum-proposal.md](rafayet-hossain-practicum-proposal.md).
This document turns the proposal into a concrete design. It also answers the instructor's question about how the tool knows an album has finished downloading.

**Scope.** sortseek reads from only two places, `~/Music/download/` (new slskd downloads) and `~/Music/main/` (the existing unsorted library). It writes to only three places: `~/Music/library/` (the new organized library), `~/Music/_review/` and `~/Music/_junk/`. 
---

## 1. What the data actually looks like

Before designing anything, I surveyed the local copy of `~/Music/main` (`/home/balls/Music`) with a small mutagen script:

| Measure | Value |
|---|---|
| Size | 84 GB, 123 top-level folders |
| Audio files | 2,720 FLAC · 123 M4A · 17 WAV · 0 MP3 |
| Has `album` / `artist` / `title` / `tracknumber` | ~99% |
| Has `albumartist` | 96% |
| Has `date` | 99% |
| Has MusicBrainz album ID (already Picard-tagged) | 30% |
| Has release type tag | 35% |
| FLAC with embedded cover art | 97% |
| Files with no tags at all | 17 (all of the WAVs) |
| Other files | jpg/png covers, `.lrc` lyrics, `.nfo`, `.pdf`, `.sfk`, `.html` |

What the survey changes in the design:

1. **Most of the library is already tagged well.** The main problem is the folder layout, not missing metadata. Many albums can be placed using their existing tags, so MusicBrainz is needed mainly for **release type** (Album/EP/Single/…) and for the few albums with poor tags.
2. **A top-level folder is not always one album.** 8 of the 123 top-level folders hold several albums: artist folders (`macroblank/`, `saint pepsi/`, `Kanye West (pre Donda)/`, `Soulwax/`) and box sets (`Devil May Cry 5 Original Soundtrack [FLAC]/` holds DMC 3, 4, 5 and Vergil). Albums therefore have to be found from tags, not from folder names.
3. **Some tracks in a folder lack `albumartist`.** For example, part of `Random Access Memories` and `Pink Season`. Use a fallback chain (`albumartist` → most common `artist` in the album → MusicBrainz).
4. **The tool must handle M4A and WAV as well as FLAC and MP3.** WAV is a special case: it has no reliable tag support, so those albums go to review (see §6).
5. **Names contain invisible characters.** The folder names include zero-width spaces (`ANNIVERSARY VOL​.​4`), fullwidth text (`ＲＥＮＤＥＲＥＤ ＦＲＵＩＴ`), CJK and decorative Unicode. Path building must normalize these (NFC, strip zero-width characters) but otherwise keep Unicode as is.

---

## 2. Target layout

The layout is modelled on `French Specials` (for example `Danger/Album/(2017) 太鼓/01 1789 Records.flac`), which is used only as a style reference and is never touched. French Specials uses several spellings for the same category (`Album`/`Albums`, `EP`/`EPs, Singles, ETC`), so sortseek uses **one fixed set**, with a separate folder for each category:

```
Music/library/
  <Album Artist>/
    Albums/        (<year>) <Album>/
    EPs/           (<year>) <Album>/
    Singles/       (<year>) <Album>/
    Compilations/  (<year>) <Album>/
    Soundtracks/   (<year>) <Album>/
    Live/          (<year>) <Album>/
    Remixes/       (<year>) <Album>/
    Mixes/         (<year>) <Album>/
    Other/         (<year>) <Album>/
  Various Artists/
    ...same subfolders...
```

Inside an album folder (always flat, with no disc subfolders):

```
01 Title.flac
02 Title.flac
02 Title.lrc          ← sidecar lyrics renamed to match their track
cover.jpg
back.jpg              ← other files keep their original names
booklet.pdf
Scans/front.png       ← non-audio subfolders keep their structure
```

**Every non-junk file moves with the album.** Besides audio and `.lrc`, that includes images, PDFs (booklets), `.cue`, `.log`, `.txt`, scan folders, and anything else not on the junk list. Only audio files are renamed. Everything else keeps its name and its position relative to the album folder. The one exception is disc folders being flattened: if two discs both have a `cover.jpg`, identical copies (same hash) are merged into one, and different ones are kept as `cover.jpg` and `cover (disc 2).jpg`.

**Junk files go to `_junk/`.** Files on the junk list are moved to `Music/_junk/` (§5) during the same run, so after a successful run the source folder is empty and gets removed.

Multi-disc releases stay in the same flat folder, and the disc number goes in the file name:

```
1-01 Title.flac
1-02 Title.flac
2-01 Title.flac
2-02 Title.flac
cover.jpg
```

The `D-NN` prefix is used only when the release has more than one disc, so single-disc albums keep plain `NN`. The prefix keeps files sorted in disc order and is the same naming already seen in downloads (`1-05 …`, `2-05 …`). Each file's disc number is also written to its `discnumber`/`disctotal` tags, so music players group the discs correctly.

**Folders are created on demand.** The tree above lists every *possible* category. An artist folder and a category folder are created only when the first release is moved into them, so there are never empty `Live/` or `Remixes/` folders. In the same way, when an undo or a review action empties a folder, the empty artist and category folders are removed.

**Collaborations get their own artist folder.** The folder name is the full MusicBrainz album-artist credit (for example `Czarface & MF DOOM/`, `Local 86 & 1969年/`), not the first artist named.

**Release-type mapping.** Each MusicBrainz release group has a *primary type* and *secondary types*. The secondary type wins, because it is more specific:

| MusicBrainz | Folder |
|---|---|
| secondary `Soundtrack` | Soundtracks |
| secondary `Live` | Live |
| secondary `Compilation` | Compilations |
| secondary `Remix` | Remixes |
| secondary `DJ-mix` / `Mixtape/Street` | Mixes |
| primary `Album` | Albums |
| primary `EP` | EPs |
| primary `Single` | Singles |
| anything else / unknown | Other |

The folder names, the path template and this mapping all live in `config.yml` so they can be changed without code changes.

---

## 3. Architecture

```
                 ┌──────────────── slskd container ────────────────┐
 Soulseek  ───▶  │ incomplete/ ──(file done)──▶ downloads/          │
                 │ event: DownloadDirectoryComplete ──▶ webhook POST│
                 └───────────────────────────────┬─────────────────┘
                                                 │
                 ┌──────────── sortseek container ▼─────────────────┐
                 │  watcher ─▶ job queue (SQLite) ─▶ pipeline worker │
                 │     ▲  (also: periodic sweep of downloads/)       │
                 │     │                                             │
                 │  pipeline: scan → group → identify → enrich →     │
                 │            validate → plan → apply                │
                 │     │                     │                       │
                 │     ▼                     ▼                       │
                 │  MusicBrainz API      Cover Art Archive,          │
                 │  (1 req/s)            Deezer, iTunes              │
                 └─────────┬───────────────────┬─────────────────────┘
                           ▼                   ▼
                  Music/library/...     Music/_review/<album>/
```

sortseek runs as **its own container** in the same `compose.yml`, not as a slskd script. Reasons:

- slskd's scripts run inside the slskd image, which is not guaranteed to have Python, mutagen and so on. A separate image keeps the dependencies under my control and lets slskd be upgraded without touching sortseek.
- Lookups are slow (MusicBrainz allows 1 request per second) and must never block slskd.
- The same container can run the one-time library migration (§7) and a small review CLI.

### 3.1 Answering the instructor: how do we know an album is finished?

slskd downloads each file into `incomplete/` (`/app/incomplete`, which is `/home/tera/slskd/incomplete` on the host). It moves each file to `downloads/` (`/downloads`, which is `/home/tera/Music/download` on the host) as soon as **that file** finishes. The instructor's concern is correct: files appear in `downloads/` one at a time, not as a whole album.

slskd also publishes events, configured under `integrations:` in `slskd.yml`. A test download of Dr. Feelgood's *Down By The Jetty* (2 discs, M4A) logged:

```
21:42:03.83  DownloadFileComplete       localFilename: /downloads/Down By The Jetty/2-05 One Weekend [Stereo Mix].m4a
21:42:13.63  DownloadFileComplete       localFilename: /downloads/Down By The Jetty/1-05 One Weekend [Mono Mix].m4a
21:42:13.63  DownloadDirectoryComplete  { "localDirectoryName": "/downloads/Down By The Jetty",
                                          "remoteDirectoryName": "@@zhoby\\MUSIC\\Dr. Feelgood\\Down By The Jetty",
                                          "username": "skyjoeh" }
```

What this tells us:

- `DownloadDirectoryComplete` fires **with the same timestamp as the last file in the batch**. So it marks the end of everything queued from that remote folder in one go. That is the signal we want.
- **Files finish out of order** (disc 2 finished before disc 1), so checking which files exist in mid-download says nothing about completeness.
- `localDirectoryName` is a path **inside the slskd container** (`/downloads/...`). sortseek has to translate it to its own mount (§9).
- `remoteDirectoryName` contains the uploader's folder structure (`...\Dr. Feelgood\Down By The Jetty`). The parent folder name is a useful **artist hint** for albums with poor tags.
- sortseek subscribes **only** to `DownloadDirectoryComplete`. Per-file `DownloadFileComplete` events aren't needed: a failed file is simply missing from the folder, and the track-count check (step 3) catches that.

The docs still don't define what happens if some files fail, or if more files from the same folder are queued later (for example, re-trying a failed track from a different user). So the event is used as the **trigger**, and sortseek still checks completeness itself:

1. **Webhook.** slskd POSTs `DownloadDirectoryComplete` to `http://sortseek:8080/hook`. sortseek maps `/downloads/X` → `/music/download/X` and records a job.
2. **Settle check before processing.** The job runs only when all of these hold:
   - no file under that directory changed for `settle_minutes` (default 2, since the directory event already marks the end of the batch);
   - no matching files remain in slskd's `incomplete/` for that directory.
3. **Completeness against MusicBrainz, per disc.** After identification, compare the tracks on **each disc that is present** with that disc's track count on the release. **Missing whole discs are fine.** Some downloads deliberately leave out a bonus CD, and some folders hold a single disc (e.g. `CD2. Still`); those albums are sorted as they are. Only missing tracks *within* a present disc count as incomplete. If tracks are missing, the job **waits and retries** (for example every 30 min, up to 24 h) rather than moving a partial album. After that it goes to review with reason `incomplete`.
   - *(optional)* When tracks are missing, sortseek can make **one** request to slskd's REST API for that directory's transfers. If any have failed, it skips the wait and sends the album to review straight away as `failed_download`, listing the failed files. If transfers are still queued, it keeps waiting. This uses a **separate read-only** API key under `web.authentication.api_keys`, not the existing admin key.
4. **Periodic sweep (safety net).** Every 30 min, scan `download/` for folders with no job and run them through the same settle check. This covers a missed webhook, a container restart, and the unconfirmed case where slskd doesn't send `DownloadDirectoryComplete` when one of the folder's files fails. A folder that is quiet for the settle time gets processed either way.

So a partially downloaded album is never moved. Missing tracks either arrive later, or the album lands in `_review/` with a clear reason.

The payload comes from the Soulseek network (another user's folder names), so the slskd docs warn it may be malicious. sortseek checks that `localDirectoryName` resolves to a path inside the configured downloads root and never passes it to a shell.

---

## 4. Pipeline (per album)

The proposal's pseudocode searches MusicBrainz **once per file**. That is slow (1 req/s) and causes exactly the Picard problem of tracks matching different releases. sortseek matches **once per album**.

| Stage | What it does |
|---|---|
| **scan** | Walk the input folder. Classify files: **audio** (`flac mp3 m4a ogg opus wav`), **lyrics** (`.lrc`, renamed to match its track), **junk** (from the configurable list: `sfk`, `nfo`, `html`, `url`, `Thumbs.db`, `.DS_Store`, …), and **other** (everything else, e.g. images, `pdf`, `cue`, `log`, `txt`, which moves with the album unchanged). Read tags with **mutagen**. Read duration from the stream. |
| **group** | Split the files into *album candidates*. Key: `musicbrainz_albumid` if present, else (`albumartist` or fallback, normalized `album`). Merge `Disc N` / `CD N` source subfolders into their parent release (they are flattened on output), and keep flat multi-disc folders (`1-05 …`, `2-05 …`, as in the test download) together as one release. A folder with several keys (e.g. `macroblank/`) becomes several albums. |
| **identify** | (a) If all tracks share a `musicbrainz_albumid`, fetch that release directly. (b) Otherwise search MusicBrainz releases with `artist + release + tracks:<n>`, take the top ~10 candidates, and **score** each one (§4.1). (c) Optional fallback for untagged files: AcoustID fingerprint (`fpcalc`). |
| **enrich** | Build the new tags from the chosen release: album, albumartist, title, track/disc numbers, date, release type, MB IDs. Cover art follows §4.3: existing art is never replaced, and art is looked up only for files that have none. |
| **validate** | Every track has albumartist/album/title/tracknumber. Album-level tags agree across tracks. No duplicate track numbers. Each disc that is present has all its tracks (missing whole discs are allowed). Newly fetched art is a valid image of at least 500 px; existing art is not checked. |
| **plan** | Compute the destination path for every file (§2). Check for conflicts: the destination folder already exists in the library (§4.4). Output a *plan*: a list of `{src, dst, tag_changes}`. |
| **apply** | Write tags, embed art only into files that have none (§4.3), then move audio, lyrics and other files to `library/` and junk to `_junk/`. Create the artist and category folders only at this point, if they don't exist yet. Record every action in the journal (§5). Remove the source folder once it is empty. |

Any stage can fail with a reason (`no_match`, `ambiguous`, `incomplete`, `conflict`, `untaggable_format`, `api_error`, `failed_download`, `unassigned_files`). The album then goes to `_review/` (§6), and **nothing is modified in place**.

### 4.1 Match scoring

This addresses the proposal's "Picard links one album to multiple versions" problem. Each candidate release gets a score from 0 to 1, a weighted sum of:

- **track count**: the tracks on each local disc must match that disc on the release for auto-accept. A release with extra discs that aren't present locally still matches, so a download without its bonus CD finds the right release;
- **track-title similarity**: mean normalized string similarity, in track order;
- **duration similarity**: mean per-track |Δ| with a tolerance of about 3 s;
- **album and artist string similarity**;
- **year match**, and **format/country** preferences (a small bonus for Digital/CD, configurable).

Rules:

- **Auto-accept** if the best score is ≥ 0.90 **and** beats the runner-up by ≥ 0.05.
- If several releases score the same, pick by a deterministic preference order (official → earliest date → preferred country). Different pressings of the same album **in the same release group** are equivalent for sorting, because the release type and folder come from the release group.
- Otherwise the result is `ambiguous`, and the top 3 candidates are written to the review file.

### 4.2 Already-tagged fast path

About 30% of the library already has MB IDs, and almost all files have album/artist/date. If the MB album ID is present, a single lookup is enough. If not, but tags are complete and consistent, the album can be placed using tags alone plus one release-group lookup for its type. This keeps the 84 GB migration to a few hundred API calls.

### 4.3 Cover art: fill gaps only

**Existing art is never replaced.** A file that already has embedded art is never touched art-wise, even if a "better" cover exists online. 97% of the FLAC files in `main/` already have art, so for most albums this step does nothing.

Art is handled **per album**, not per track:

1. **Every track has embedded art.** Nothing to do; no art request is made.
2. **Any track has no embedded art.** Find one cover for the album, using the first source that has an image:
   1. an image already in the album folder (`cover.*`, `folder.*`, `front.*`);
   2. **Cover Art Archive** (exact match by MusicBrainz release ID);
   3. Deezer, then iTunes.

   That cover is then embedded into **all tracks in the album that have no art**. Albums are normally all-or-nothing, so in practice this means every track. In the rare mixed case, tracks that already have art keep it.
3. **Image files in the folder** (`cover.jpg`, scans, …) are moved with the album unchanged. sortseek writes a new `cover.jpg` only if it fetched art online (2.2–2.3) **and** the folder has no cover image yet.
4. If no source has art, the album is still sorted. Missing art is a warning in the log, not a reason for review.

### 4.4 Albums that already exist in the library

If the destination folder is already in `library/`, the incoming album goes to **review** with the reason `destination already exists in library`. Nothing is merged and nothing is overwritten. Downloads are normally whole albums, so an existing folder usually means a duplicate or a different edition, and that needs a human decision.

Adding a single missing track to an existing album is therefore a manual job (move it into the library folder yourself). Automatic merging was considered and dropped.

---

## 5. Safety

The music library is the one thing this tool must not damage.

- **Dry run by default.** `sortseek run` prints the plan. `--apply` is required to change anything.
- **Never overwrite.** If the album's destination folder already exists, the album goes to review (§4.4). If any destination file exists when files are about to move, that album is skipped and stays where it is.
- **Never touch anything outside scope.** Sources are restricted to `download/` and `main/`, and destinations to `library/`, `_review/` and `_junk/`. Every resolved path, after following symlinks, is checked against these roots before any move. `French Specials/` and `biz casual/` cannot be touched even by a bug in the grouping logic.
- **Move, don't copy.** `download/`, `main/` and `library/` are all under `/home/tera/Music`, the same filesystem, so `os.rename` is atomic and instant even for 84 GB. Check this at startup (`st_dev`), and refuse to run if they are on different filesystems unless `--allow-copy` is given.
- **Order of operations per album:** write tags to the source files → verify that mutagen can re-read them → move. A crash leaves either the original album or the finished album, never one split between both.
- **Journal (SQLite).** Every move and tag change is recorded with the old values. `sortseek undo <job-id>` restores the old paths and tags.
- **sortseek never deletes files. Junk is moved to `_junk/`.** As part of every normal run, files on the junk list (`junk_patterns` in `config.yml`: `*.sfk`, `*.nfo`, `*.html`, `*.url`, `Thumbs.db`, `.DS_Store`, …) are moved to:
  ```
  Music/_junk/<YYYY-MM-DD>/<original folder name>/SUKIDESUOST.info.html
  ```
  - The move is recorded in the journal like any other, so `sortseek undo <job-id>` puts junk back too.
  - Emptying `_junk/` is up to you: look through it now and then and delete it by hand. sortseek never purges it.
  - If something useful turns out to be on the junk list, remove the pattern from `config.yml` and restore the file with `undo` or by hand.
  - Junk is moved to `_junk/` even when its album goes to review.
- **Lock file.** Only one worker touches the library at a time.

---

## 6. Manual review (replacing the Picard step)

Failed albums move to `Music/_review/<original folder name>/`, together with a `sortseek-review.json` that records the reason, the tags read, and the top candidates with MusicBrainz URLs.

A small CLI resolves them:

```
sortseek review list
sortseek review show <id>          # reason + candidates
sortseek review accept <id> <n>    # pick candidate n
sortseek review release <id> <mbid-or-url>   # paste the right MB release
sortseek review retry <id>         # e.g. after missing tracks arrived
```

Opening the folder in Picard and dropping it back into `download/` also still works, since the next sweep picks it up using the fast path.

**WAV:** tags can't be written reliably to WAV, so those albums go to review. One option (behind a flag, off by default) is to convert to FLAC losslessly with `flac`/`ffmpeg`, verify, then tag.

---

## 7. Migrating the existing library

Only `main/` is migrated. It goes into the new `~/Music/library/`. This is a **one-time** run of the same pipeline in batch mode:

1. **Develop against the local copy** (`/home/balls/Music`, a copy of `main/`). Run `sortseek migrate ~/Music --library /tmp/test-library --report plan.csv` in dry-run mode, then read the CSV: source → destination, release type, confidence, reason.
2. Fix the rules and config until the plan looks right. Likely problem cases are `Kanye West (pre Donda)`, `Devil May Cry 5 …` (4 soundtracks in one folder), the `Pink Guy` discs, and `Various Artists` compilations.
3. **Re-run on the server** (`sortseek migrate /music/main`) with the same config. Review the plan there, then `--apply`. Batches can be limited (`--limit 10`) for the first few runs.
4. **Duplicates inside `library/`.** An album whose destination folder already exists in `library/` goes to review (§4.4). Nothing is auto-deleted.
5. **Shares.** slskd currently shares `/music/main` as `[Main]`. Files that move out of `main/` disappear from that share, and uploads in progress for them will fail. So pause uploads or run the migration at a quiet time. Afterwards, change the share to `'[Main]/music/library'` and rescan. `French Specials` and `biz casual` stay shared as they are.
6. Processed folders are removed from `main/` as they empty. Once every album is in `library/` or `_review/`, `main/` itself is empty and can be removed by hand. sortseek does not delete it.
7. **Leftover files in multi-album folders.** In folders like `macroblank/`, a non-audio file at the top level (not inside any album's folder) doesn't belong to a single album. It is moved to `_review/<folder>/` with reason `unassigned_files` rather than guessed at.

---

## 8. Technology choices

| Concern | Choice | Why |
|---|---|---|
| Language | Python 3.12 | As proposed. |
| Tags | `mutagen` | Already installed. Handles FLAC, MP3, M4A and Ogg with one API. |
| MusicBrainz | `musicbrainzngs`, or `httpx` directly against the JSON API | Built-in 1 req/s rate limiting. Requires a descriptive User-Agent (`sortseek/0.1 (+repo URL)`). |
| Cover art | Cover Art Archive → Deezer → iTunes Search via `httpx` | CAA is keyed by the exact MB release, so it gives the right art. The others are fallbacks only. |
| Fingerprinting (stretch) | `pyacoustid` + `fpcalc` | Only for untagged files. |
| Fuzzy matching | `rapidfuzz` | Fast string similarity for scoring. |
| Webhook server | Stdlib `http.server` or a tiny `FastAPI` app | One endpoint. |
| State | SQLite (`jobs`, `journal`, `review` tables) | Survives restarts, needs no extra service. |
| CLI | `typer` or `argparse` | `run`, `migrate`, `review`, `undo`, `serve`. |
| Config | `config.yml` | Paths, folder names, thresholds, settle time. |
| Tests | `pytest` | §10. |
| Deploy | Dockerfile + a service in slskd's `compose.yml` | §9. |

**Why not just use beets?** beets already does MusicBrainz autotagging with path templates and is a good reference for match-scoring ideas. sortseek is written from scratch instead for three reasons: it is a practicum, so building the automation is the point; I want the slskd-specific completion logic; and I want a simple review workflow and layout I control. Keep beets in mind as a reference for edge cases.

### Proposed repo layout

```
sortseek/
  pyproject.toml
  config.example.yml
  Dockerfile
  src/sortseek/
    cli.py          # typer commands
    config.py
    scan.py         # walk + classify + read tags
    group.py        # split into album candidates
    identify.py     # MB lookup + scoring
    enrich.py       # tags + cover art
    validate.py
    plan.py         # path template, conflict detection
    apply.py        # tag write, move, journal
    review.py
    server.py       # webhook + sweep loop
    db.py           # SQLite
    providers/
      musicbrainz.py
      coverart.py   # CAA, Deezer, iTunes
  tests/
    fixtures/       # tiny generated albums + recorded API responses
    test_*.py
  data/             # git-ignored runtime state: config.yml, sortseek.db, logs/
```

---

## 9. Deployment on the slskd server

Current slskd setup (from `compose.yml` and `slskd.yml`):

| In the slskd container | On the host | Notes |
|---|---|---|
| `/downloads` (`directories.downloads`) | `/home/tera/Music/download` | Finished files land here |
| `/app/incomplete` (`directories.incomplete`) | `/home/tera/slskd/incomplete` | In-progress files |
| `/music` | `/home/tera/Music` | Shares: `[Main]/music/main`, `French Specials`, `biz casual` |
| user | `1000:1000` | sortseek must use the same UID |

The empty `/home/tera/slskd/downloads/` folder is left over from before `directories.downloads` was changed, and is unused.

Add to `/home/tera/slskd/compose.yml`, using the **same `/music` mount** as slskd so paths line up:

```yaml
  sortseek:
    build: /home/tera/sortseek
    container_name: sortseek
    restart: always
    user: "1000:1000"
    volumes:
      - /home/tera/Music:/music
      - /home/tera/slskd/incomplete:/slskd-incomplete:ro
      - /home/tera/sortseek/data:/data     # config.yml, sortseek.db, logs (git-ignored)
    environment:
      - SORTSEEK_CONFIG=/data/config.yml
```

**State lives in `/home/tera/sortseek/data/`**, inside the checkout but listed in `.gitignore`. It holds `config.yml` (webhook token, optional slskd API key), `sortseek.db` (job queue, undo journal, review list) and `logs/`. It survives `git pull` and image rebuilds. Don't run `git clean -fdx` in the checkout: it deletes ignored files, including the journal. Back up `data/` along with your music. A `config.example.yml` with no secrets is committed instead of the real config.

The path mapping goes in sortseek's `config.yml`:

```yaml
paths:
  library: /music/library
  review:  /music/_review
  junk:    /music/_junk
  sources: [/music/download, /music/main]
  slskd_path_map:                 # container path in webhook payload -> sortseek path
    /downloads: /music/download
  slskd_incomplete: /slskd-incomplete
```

Add to `slskd.yml`. The key is `integrations:`. Its existing commented-out block, around line 236, also holds `vpn:`.

```yaml
integrations:
  webhooks:
    sortseek:
      on:
        - DownloadDirectoryComplete
      call:
        url: http://sortseek:8080/hook
        headers:
          - name: X-Sortseek-Token     # shared secret so only slskd can trigger jobs
            value: <random string, also in sortseek config.yml>
      timeout: 5000
      retry:
        attempts: 3
```

Both containers are in the same compose project, so `sortseek` resolves by service name, and port 8080 does not need to be published to the host.

Remaining checks on the server:

- [ ] `/home/tera/Music` is a single filesystem (`stat -c %d` on `download/`, `main/` and the new `library/` should match).
- [ ] Create `/home/tera/Music/library`, `/home/tera/Music/_review`, `/home/tera/Music/_junk` and `/home/tera/sortseek/data` owned by `1000:1000`.

Optional: send a push notification (e.g. ntfy) when an album lands in `_review/`.

---

## 10. Testing

- **Unit tests** for grouping, path building and sanitization (zero-width characters, `/`, `:`, trailing dots, fullwidth text), release-type mapping, scoring, and the settle logic with a fake clock.
- **Fixture albums.** Generate tiny silent FLAC/MP3/M4A files with `ffmpeg` and tag them with mutagen, so the tests never touch real music. MusicBrainz, CAA and Deezer responses are recorded once to JSON and replayed, so tests are offline and deterministic.
- **Scenario tests** (the proposal's list, plus the cases found in §1):
  - complete tags + art → moved, no lookups
  - missing tags → filled from MusicBrainz
  - no art → art from CAA, then Deezer when CAA has none
  - **existing art** → files with embedded art are byte-for-byte unchanged in their picture data; no art request is made
  - **no art, but `cover.jpg` in the folder** → the folder image is embedded in every track, no download
  - EP / single / soundtrack / compilation / live → correct subfolder
  - non-audio files → `.lrc` renamed alongside its track; images, PDFs, `.cue`/`.log` and scan folders moved with the album unchanged; source folder removed afterwards
  - mismatched tags or no MB match → review
  - destination exists → review, nothing overwritten (§4.4)
  - FLAC, MP3, M4A; WAV → review
  - **partial download** (3 of 10 tracks) → waits, then review as `incomplete`
  - **missing whole disc** (`CD2. Still`: disc 2 of 2 only; a deluxe release without its bonus CD) → sorted normally, not flagged
  - **multi-album folder** (`macroblank/`-style) → split into several albums
  - **multi-disc** → one flat folder with `D-NN Title` file names and correct `discnumber` tags. This covers both source styles: `Disc N/` subfolders (e.g. `Pink Guy (Ultimate Extended)/Disc 1…3`) and the flat `1-05 …`/`2-05 …` naming from the Dr. Feelgood test download (M4A, files finished out of order)
  - **out-of-scope safety** → a path in `French Specials/` or `biz casual/` passed in by mistake is refused
  - **lazy folders** → no empty category folders are created; undo removes folders it emptied
  - **junk** → moved to `_junk/<date>/<folder>/`, never deleted; `undo` restores it
  - **flattened discs with clashing names** → identical `cover.jpg` files merged; different ones kept as `cover (disc N).jpg`
  - **webhook** → replay the recorded `DownloadDirectoryComplete` payload from the test download; a bad token or a path outside `/downloads` is rejected; any other event type is ignored
  - **failed file** → album short one track, no file event involved: it waits, then goes to review as `incomplete` (or as `failed_download` straight away if the optional REST check is enabled)
  - **no directory event** → a folder that never gets a webhook is still picked up by the sweep
  - **crash between tag write and move** → re-run is idempotent
  - `undo` restores the original state
- **Dry-run acceptance** on the local `~/Music` copy. Check the generated plan by hand and count how many albums fall into each status.
- **End-to-end on the server.** Download 2–3 real albums through slskd and watch them land in `library/`.

---

## 11. Milestones

| # | Deliverable | Done when |
|---|---|---|
| 1 | Scanner + grouper + survey report | Running on `~/Music` prints the correct album list, including the multi-album folders |
| 2 | Path planner + dry-run `migrate` | The CSV plan for `~/Music` looks right for albums placed by tags alone |
| 3 | MusicBrainz identify + scoring + release type | Most albums get high-confidence matches. Ambiguous ones list their candidates |
| 4 | Apply + journal + undo | **Done.** `sortseek run --apply` then `sortseek undo` on a copy of `~/Music` leaves an identical file list. The review CLI (`review list/accept/retry`) is still to do |
| 5 | Cover art + tag writing | Missing art gets filled in, and the tags verify |
| 6 | Webhook server + settle logic + sweep | A simulated slskd POST gets processed. A partial album waits |
| 7 | Docker + server deploy | A real slskd download is sorted automatically |
| 8 | Migrate `main/` on the server | `main/` migrated into `library/`, slskd share switched to it, review queue cleared |

---

## 12. Decisions

| Question | Decision |
|---|---|
| Which folders does sortseek touch? | Only `download/` and `main/` as sources. `French Specials/` and `biz casual/` are never touched. |
| Library root | A new `~/Music/library/` |
| Collaborations | Their own artist folder, named after the full album-artist credit |
| Category folders | A separate folder per category, created only when a release is moved into it, never empty |
| Missing discs | Allowed. Only missing tracks within a disc that is present count as incomplete |
| Cover art | Never replace existing embedded art. If tracks lack art, find one cover per album and embed it in all of them (§4.3) |
| Multi-disc releases | No disc subfolders. One flat album folder, with a `D-NN` file-name prefix and disc tags |
| Non-audio files | All moved into the library with the album (images, PDFs, `.cue`, `.log`, …), keeping their names |
| Junk files | Moved to `Music/_junk/<date>/<folder>/` during every run. sortseek never deletes; you empty `_junk/` yourself |
| Download location | `~/Music/download` (`/downloads` in slskd) |
| slskd config key | `integrations:` |
| Completion signal | Only `DownloadDirectoryComplete` (confirmed by the test download), plus a settle check, a track-count check and the periodic sweep. `DownloadFileComplete` isn't used |

**Out of scope for now:** syncing to other devices (step 4 of the manual process). Syncthing or rsync on `library/` would cover it once the layout is stable.
