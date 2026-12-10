# Architecture

How seeksorter works, as implemented, and how it runs next to slskd. It reads a folder of music, matches each album on MusicBrainz, writes tags and cover art, and moves the album into a library. Albums it cannot place safely go to a review folder.

The program is a single Python 3.12 package. The only third-party dependency is [mutagen](https://github.com/quodlibet/mutagen). HTTP, SQLite, and the webhook server are the standard library.

## Commands

| Command | What it does |
|---|---|
| `scan` | Read-only. Scans, matches, and prints the plan. Nothing is tagged or moved. |
| `run` | Same pipeline, then asks before writing tags and moving files. `--yes` skips the prompt. |
| `serve` | Listens for slskd's `DownloadDirectoryComplete` webhook and sorts one album folder at a time. Also sweeps the downloads folder for albums that never got a webhook. |
| `undo` | Moves the files of a journaled run back to their original paths. Tags are left as they are. |

`scan` and `run` take any source folder. `serve` only watches the downloads folder it was given.

## Pipeline

Every album goes through the same stages. `scan` stops after the plan. `run` and `serve` continue into tagging and moving.

```
scan        read every file, classify it, read audio tags
group       split files into albums
identify    match each album to one MusicBrainz release
plan        decide library / review / leave-in-place, and the destination path of every file
tag         write tags, re-read them, then embed a cover where one is missing   (run, serve)
apply       move files, recorded in the journal first                           (run, serve)
```

```
source folder
    │
    ▼
 scan.py ──► group.py ──► identify.py ──► plan.py
                              │                │
                              │                ├── ready   → library/
                              │                ├── review  → _review/
                              │                └── held    → left in place
                              ▼
                    providers/musicbrainz.py
                    providers/coverart.py
                              │
                              ▼
                           tag.py ──► apply.py ──► journal.py
```

`cli.py` owns `scan`, `run`, and `undo`, and the shared helpers (`_match_list`, `_write_matched`, `_commit`). `server.py` calls those helpers for each download folder. `report.py` prints the summary and writes `--csv` / `--json`.

## Library layout

A matched album lands here. The category names are fixed in `config.py`.

```
library/
  <Album Artist>/
    Albums/         (<year>) <Album>/
    EPs/
    Singles/
    Compilations/
    Soundtracks/
    Live/
    Remixes/
    Mixes/
    Other/
```

The folder name is the full MusicBrainz artist credit (`Czarface & MF DOOM`), not the first named artist. The year comes from the release date. An album with no year is `<Album>` with no parentheses.

Inside the album folder, audio is flattened. A multi-disc release puts the disc number in the file name. Single-disc albums stay `NN Title.ext`.

```
01 Title.flac
02 Title.flac
02 Title.lrc          lyrics renamed to the track they belong to
cover.jpg             other files keep their names
booklet.pdf
Scans/front.png       non-disc subfolders are kept
1-01 Title.flac       only when the album has more than one disc
2-01 Title.flac
```

MusicBrainz release-group types map to a category in this order. The first hit wins, so a live album is `Live` rather than `Albums`.

| MusicBrainz type | Folder |
|---|---|
| soundtrack | Soundtracks |
| live | Live |
| compilation | Compilations |
| remix | Remixes |
| dj-mix, mixtape | Mixes |
| album | Albums |
| ep | EPs |
| single | Singles |
| anything else | Other |

`Mixtape/Street` is split on `/` before this table is applied. A release with no type at all uses a literal `[type?]` folder and is still moved when it otherwise matched.

Path components are NFC-normalized, stripped of zero-width characters, and stripped of characters that are illegal in a file name (`/ \ : | " * ? < >`). Each component is capped at 180 bytes. Artist folders that differ only by case or spacing are merged to the spelling used by the most tracks.

## Scan and grouping

`scan` walks the source, skips symlinks, and sorts each file by extension.

| Kind | Extensions | What happens |
|---|---|---|
| Audio | flac, mp3, m4a, mp4, aac, ogg, oga, opus, wav, aiff, aif, wma, ape, wv | Tags, duration, and whether art is embedded are read with mutagen. |
| Lyrics | lrc | Kept with the album and renamed to the matching track. |
| Other | everything else | Kept with the album. Nothing is discarded. |

An album is not "one top-level folder". The album root is the file's folder, or that folder's parent when the folder is only a disc (`Disc 2`, `CD1`, `disk_3`). Inside one root, tracks are split by the normalized `album` tag, so an artist folder that holds several albums becomes several albums. Non-audio files belong to the nearest folder that contains exactly one album. Files that sit above a split, or next to several albums, are unassigned and later moved to review with their relative path kept.

## Identification

`identify` picks at most one MusicBrainz release per album.

1. If every track carries the same `musicbrainz_albumid`, that release is fetched. It is accepted when its score is above 0.50. A stale or wrong id falls through to search.
2. Otherwise the album title (and album artist, or the most common track artist) is searched. The search is run with and without a track count, and the two result lists are interleaved. Up to five releases are fetched and scored. A title ending in a parenthetical edition (`Album (Deluxe)`) is searched again with that suffix removed when the first searches return nothing.
3. A network failure, timeout, or a non-404 HTTP error becomes `api_error`. The album is left in place so the next run can try again. It is not sent to review.

Each candidate is scored against the local tracks. Disc layout is compared three ways and the best score is kept: disc by disc, all local discs joined against one release disc, and one local sequence against every release disc joined. That covers a download that split one disc into `CD1`/`CD2`, and a download that glued several discs into one folder.

| Signal | Weight |
|---|---|
| Track title similarity | 0.40 |
| Whether every local disc is complete | 0.20 |
| Duration, when both sides have one (3 seconds of slack) | 0.15 |
| Album title, also compared with the edition suffix removed | 0.15 |
| Album artist | 0.10 |

A few extra local tracks (a hidden track, bonus tracks) are allowed, up to a quarter of the release and at least one. Each extra track costs 0.01, and at most five of them count. A local disc that is missing tracks does not count as complete.

Decision thresholds:

| Result | When |
|---|---|
| `matched` | Best score is at least 0.90, and it leads the best release from a different release group by at least 0.05. |
| `ambiguous` | Candidates exist, the best score is at least 0.50, and it is either below 0.90 or too close to another release group. |
| `no_match` | No candidates, no album tag to search with, or the best score is below 0.50. |

When several releases in the winning release group are within 0.02 of the best score, the official release is preferred, then the earliest date, then the lowest MusicBrainz id.

MusicBrainz is called at most once per second. Responses, including 404s, are stored in SQLite (`data/musicbrainz.db` by default) and reused on later runs. The User-Agent is `seeksorter/<version>` plus the contact from `--contact` or `SEEKSORTER_CONTACT`.

## Plan statuses

`plan.py` turns each album into `ready`, `review`, or `held`.

| Status | Meaning | Where the files go |
|---|---|---|
| `ready` | A destination was built and nothing blocks the move. | `library/<Artist>/<Type>/(Year) Album/` |
| `review` | A person should look at it. | `_review/`, original names and relative paths kept. |
| `held` | Not enough is known yet, or MusicBrainz could not be reached. | Left in the source folder. |

An album is `ready` only when it has an album artist and a title (from the matched release, or from tags when `--no-match` is set) and no blocking issue. Issues that send it to review:

- Unreadable audio, or a WAV file (tags cannot be written reliably).
- No album tag, or album tags that disagree inside the folder.
- Album artist missing or inconsistent, when there is no matched release to supply it.
- Tracks that point at more than one MusicBrainz release id.
- Missing track numbers, missing titles, or duplicate disc/track positions, when there is no matched release.
- Tag write failed, or the tags did not read back.
- `no_match` or `ambiguous`.
- Two source albums would land in the same library folder.
- That folder already exists in the library.
- In `serve`, a short album that has waited out the give-up window (`incomplete`).

Warnings (mixed years, mixed formats, missing art) are printed and do not block the move.

A matched album is planned from the release it will be tagged with, so the folder uses MusicBrainz's artist, title, year, and type even when the old tags were wrong. File names are taken from the tags after they have been written. A review album is not renamed: it is moved as a tree of the original relative paths. If `serve` or `run` was pointed at the album folder itself, that folder name is kept as the top of the review path so the files are not dumped loose into `_review/`.

## Tagging and cover art

Tagging runs only for albums that have a chosen release, are not in the skip set, and contain no WAV. Each local track is paired with a release track. Disc and track numbers are used when every present disc is complete and the titles still agree. Otherwise pairing is by title, per disc when disc numbers exist, then across the whole release. A local track the release does not have keeps the album-level tags and loses any stale `musicbrainz_trackid`.

Written tags: `album`, `albumartist`, `artist`, `title`, `date`, `tracknumber`, `tracktotal`, `discnumber`, `disctotal`, `releasetype`, `musicbrainz_albumid`, `musicbrainz_releasegroupid`, `musicbrainz_trackid`. MP3 and MP4/M4A store the totals inside `tracknumber` and `discnumber` (`1/12`) and store the release type as `musicbrainz_albumtype`. `originaldate` and `originalyear` are removed so a later read sees the MusicBrainz date.

After `save()`, the file is read back. If any written field does not match, that album is `review` with `tag_write_failed`. Earlier files in the album are left as written. There is no tag rollback.

Cover art is embedded only into files that do not already have a picture. The search order is:

1. An image already in the album folder whose name starts with `cover`, `folder`, `front`, `album`, `albumart`, `artwork`, or `frontcover`. PNG is preferred, then JPEG, then WebP.
2. Cover Art Archive, the release first, then the release group. Front images, PNG before JPEG before WebP.
3. Deezer album search. Title similarity at least 0.80 and artist at least 0.55. Deezer's blank placeholder is ignored.
4. iTunes album search, same similarity bars, requesting the 600px artwork.

A missing cover does not block the move. JPEG, PNG, and WebP are embedded (FLAC picture, ID3 `APIC`, MP4 `covr`, or a Vorbis `metadata_block_picture`). MP4/M4A does not store WebP. Cover lookups are cached in `coverart.db` next to the MusicBrainz cache, at one request per second, with the same retry behavior as MusicBrainz.

## Apply and the journal

Moves use `os.rename`. The source, library, and review folders must be separate directories on the same filesystem. A cross-device rename is refused up front by `check_roots`. Nothing is overwritten: if any destination in a batch already exists, the whole batch is skipped and reported.

Each album is one batch, and it is all-or-nothing from the caller's point of view only in the sense that a clash skips the batch. If a rename fails halfway, the error is recorded, files already moved stay moved, and the journal has `pending` for the ones that never moved. Empty directories left behind in the source are removed. The source root itself is not.

The journal is SQLite (`data/seeksorter.db`).

| Table | Columns |
|---|---|
| `runs` | id, started_at, source, undone_at |
| `moves` | id, run_id, src, dst, dst_root, kind (`library` or `review`), note, status (`pending`, `done`, `undone`) |

A move row is inserted as `pending` and committed before `os.rename`. It becomes `done` after the rename succeeds. `undo` walks the run in reverse, renames `done` files back, and refuses a restore when the original path is occupied or the destination is already gone. A `pending` row whose file never moved is ignored. The run is marked undone only when every restore succeeded. Undo does not rewrite tags.

A lock file next to the journal (`seeksorter.lock`) is held with a non-blocking exclusive `flock` for the whole of `run`, `undo`, and each `serve` job. A second process exits with "another seeksorter run is already using this journal". `serve` treats that as a failed attempt and retries the job later.

## Serve

`serve` is a long-running process. A `ThreadingHTTPServer` accepts webhook posts on a daemon thread. The main thread polls the job list, and on `SIGTERM` or `SIGINT` it finishes the job it is on and then exits. Docker's `stop_grace_period` should be long enough for that job.

`POST /hook` expects JSON and the header `X-Seeksorter-Token`. The token is compared with `hmac.compare_digest` against `--token` or `SEEKSORTER_TOKEN`. The process will not start without one. Bodies over 1 MB are rejected.

| Response | When |
|---|---|
| 202 | `DownloadDirectoryComplete` was queued. The body is `{id, path, created}`. |
| 204 | JSON, but not that event. Ignored. |
| 401 | Missing or wrong token. |
| 400 | Not JSON, missing `localDirectoryName`, or the path is outside the downloads folder. |
| 404 | Any path other than `/hook`. |

slskd reports the path it knows (`/downloads/Album`). `--downloads-prefix` strips that prefix and the remainder is joined onto `--downloads`. `..` is rejected. A duplicate event id, or a folder already `queued` or `waiting`, is not queued again.

Jobs live in memory. They are not written to the journal. After a restart, the sweep finds anything still sitting in the downloads folder, but a waiting album's give-up clock starts over.

A folder is sorted only after it has been quiet for `--settle-minutes` (default 2), measured from the newest mtime inside it. A folder that is not there yet is retried.

`serve` then runs the same pipeline as `run` on that one folder, with no confirmation prompt. One extra rule: if a disc that is present is missing tracks, the match is `matched` or `ambiguous`, and the score is at least 0.75, the album is incomplete. It is left in place and retried every `--retry-minutes` (default 30) until `--give-up-hours` (default 24) after the job was created, then moved to review as `incomplete`. A missing whole disc is not incomplete. Those tracks are not part of the local album, so the discs that are present can still match and be sorted.

When the folder is sent to review, the log line is `job N: review` plus the same note stored in the journal, for example `job 4: review (no_match: MusicBrainz has no release matching this album)` or `job 4: review (incomplete)`.

`api_error`, and any other hold where nothing was moved, is retried on the same interval. An exception in one folder is logged and retried. It does not stop the process.

Every `--sweep-minutes` (default 30) the downloads tree is walked. A folder that contains audio is queued, and a disc-only subfolder is queued as its parent. That is how an album arrives when the webhook was missed.

## State on disk

| File | Contents | Safe to delete? |
|---|---|---|
| `data/seeksorter.db` | Runs and moves. Required for `undo`. | No, unless undo no longer matters. |
| `data/seeksorter.lock` | Empty lock file for the flock. | Yes. It is recreated. |
| `data/musicbrainz.db` | Cached MusicBrainz JSON, keyed by request URL. | Yes. Lookups are repeated, at one per second. |
| `data/coverart.db` | Cached cover responses, including image bytes. | Yes. Same as the MusicBrainz cache. |

Defaults are relative to the working directory. The Docker setup below points `--db` and `--mb-cache` at a mounted directory so they survive image rebuilds. The cover cache defaults to `coverart.db` beside the MusicBrainz cache.

## Deployment

`serve` runs in its own container beside slskd, in the same compose project. slskd posts `DownloadDirectoryComplete` to `http://seeksorter:8123/hook` on the compose network. No port is published to the host.

```
slskd container ──(webhook: DownloadDirectoryComplete)──▶ seeksorter container
   writes /downloads/<album>                                 reads /music/download/<album>
                                                             looks it up on MusicBrainz
                                                             writes tags + cover art
                                                             moves it to /music/library/...
                                                             or /music/_review/... if unsure
```

The image is `python:3.12-slim`. It installs the package, drops to user `1000:1000`, and uses `seeksorter` as the entrypoint. The container listens on `0.0.0.0:8123`. `stop_grace_period: 2m` covers the time `serve` needs to finish the job it is on after `SIGTERM`.

Example host layout. The container paths stay the same wherever the directories live on the host:

| Thing | slskd sees | seeksorter sees | On the host |
|---|---|---|---|
| Finished downloads | `/downloads` | `/music/download` | `~/Music/download` |
| Library | | `/music/library` | `~/Music/library` |
| Review folder | | `/music/_review` | `~/Music/_review` |
| Journal and caches | | `/app/seeksorter/` | `~/slskd/seeksorter/` |

seeksorter mounts the music directory only once, at `/music`. A second mount of the downloads folder makes `os.rename` fail with `Invalid cross-device link`, even when both paths are on the same disk. slskd's webhook still says `/downloads/...`, so `--downloads-prefix /downloads` maps that onto `/music/download`. The slskd project directory is mounted at `/app`. The journal and both caches live in `seeksorter/` inside it. `coverart.db` is created next to `musicbrainz.db`. The review folder is the default, `_review` next to the library, so `/music/_review`.

The process needs Docker with the compose plugin, an slskd project (`compose.yml`, `slskd.yml`) running as the same user as the container, this repository cloned on the server, and a contact email or URL for the MusicBrainz User-Agent.

Downloads, library, review, and the state directory must be on one filesystem and owned by `1000:1000`, because the container runs as that user:

```sh
cd ~/Music
mkdir -p library _review ~/slskd/seeksorter
stat -c '%d %n' download library _review          # the device numbers must be the same
stat -c '%u:%g %n' . download library _review ~/slskd/seeksorter   # all should be 1000:1000
```

`sudo chown 1000:1000 <folder>` fixes a directory that is not. Leave `library/` out of slskd's shares until a few albums have been checked.

Clone the code to `~/seeksorter`. Later updates are `git pull` in that directory, then a rebuild of the service.

Add this service to the slskd `compose.yml`. The build context is the clone:

```yaml
  seeksorter:
    image: seeksorter
    build:
      context: ~/seeksorter
    container_name: seeksorter
    user: "1000:1000"
    environment:
      - SEEKSORTER_TOKEN=${SEEKSORTER_TOKEN}
      - SEEKSORTER_CONTACT=${SEEKSORTER_CONTACT:-}
    volumes:
      - ~/Music:/music
      - ~/slskd:/app
    command:
      - serve
      - --downloads
      - /music/download
      - --downloads-prefix
      - /downloads
      - --library
      - /music/library
      - --db
      - /app/seeksorter/seeksorter.db
      - --mb-cache
      - /app/seeksorter/musicbrainz.db
    stop_grace_period: 2m
    restart: always
    depends_on:
      - slskd
```

The shared secret lives in `~/slskd/.env`, next to `compose.yml`, and stays out of git:

```sh
cd ~/slskd
printf 'SEEKSORTER_TOKEN=%s\nSEEKSORTER_CONTACT=%s\n' "$(openssl rand -hex 32)" "you@example.com" > .env
chmod 600 .env
```

slskd sends that token on every webhook. In `slskd.yml`, the event, the URL, and the header are the three fields that matter. Key names follow slskd's own `integrations` template. If a slskd version uses a different shape, keep those three. slskd reads `slskd.yml` at start, so it has to be restarted after the edit. The listen port is 8123.

```yaml
integrations:
  webhooks:
    seeksorter:
      on:
        - DownloadDirectoryComplete
      call:
        url: http://seeksorter:8123/hook
        headers:
          - name: X-Seeksorter-Token
            value: <the token from .env>
      timeout: 5000
      retry:
        attempts: 3
```

Build and start from `~/slskd`:

```sh
docker compose build seeksorter
docker compose up -d seeksorter
docker compose restart slskd          # picks up the webhook config
docker compose logs -f seeksorter     # expect: Listening on http://0.0.0.0:8123/hook
```

Four checks confirm it:

1. From the slskd container, a wrong token is refused. `wget` exits non-zero on a 401, which is the result you want. `wget -q` prints nothing for that reply, so it cannot tell a refusal from a failed connection. Skip this if the slskd image has no `wget`.

   ```sh
   docker compose exec slskd wget -S -O- --content-on-error --header="X-Seeksorter-Token: wrong" --post-data="{}" http://seeksorter:8123/hook
   ```

   Expect `HTTP/1.0 401 Unauthorized` and `{"error": "bad token"}`.

2. Download a small album that is not already in the library. After the 2-minute settle plus the lookup, it should appear under `~/Music/library/<Artist>/<Type>/` with tags and a cover. `docker compose logs seeksorter` shows the job.

3. Download something MusicBrainz will not know. It should land in `~/Music/_review/`, and the download folder should be empty.

4. Copy an album folder into `~/Music/download/` by hand. The sweep picks it up within 30 minutes.

Day to day, from `~/slskd`:

| Task | Command |
|---|---|
| See what it is doing | `docker compose logs -f seeksorter` |
| Update seeksorter | `git -C ~/seeksorter pull && docker compose build seeksorter && docker compose up -d seeksorter` |
| Stop it | `docker compose stop seeksorter` (finishes the current job first) |
| Look at what needs a person | `ls ~/Music/_review` |
| Undo the last run | stop seeksorter first, then `docker compose run --rm seeksorter undo --db /app/seeksorter/seeksorter.db`, then start it again |
| Past runs | `docker compose run --rm seeksorter undo --list --db /app/seeksorter/seeksorter.db` |

`docker compose run` while the service holds the journal exits with "another seeksorter run is already using this journal". The service retries that job 30 minutes later. Stop the service before `undo` or a manual `run`. Back up `~/slskd/seeksorter/` with the music. The caches in that directory can be deleted. They are rebuilt.

To stop sorting, `docker compose stop seeksorter`. Downloads then sit in `download/`. To drop the webhook, delete the `seeksorter` block in `slskd.yml` and restart slskd. Undo puts albums back one run at a time. Each run is one webhook job or one sweep. To remove the service, `docker compose rm -sf seeksorter` and delete it from `compose.yml`.

| Symptom | Likely cause and fix |
|---|---|
| Nothing happens after a download | Check `docker compose logs seeksorter`. If no `POST` is seen, slskd is not calling the hook: check the URL, that slskd was restarted, and the token. The sweep still picks the folder up within 30 minutes. |
| Every request is `401` | The token in `slskd.yml` differs from `SEEKSORTER_TOKEN` in `.env`. |
| `path is outside the downloads folder` (400) | `--downloads-prefix` does not match slskd's downloads directory. It should be `/downloads`. |
| `Invalid cross-device link` in the logs | A folder is on a different mount. Library, review, and downloads must all be under the one `/music` mount. |
| Album stays in `download/`, job says `waiting` | It is settling, incomplete, MusicBrainz is unreachable (`api_error`), or another run holds the journal. The reason is in the logs. |
| Album went to `_review/` | `ambiguous`, `no_match`, `incomplete`, a WAV file, a tag that did not read back, or a destination that already exists. `serve` prints it on the job line (`job N: review (…)`). The same text is the journal note. |
| `Permission denied` | A folder above is not owned by `1000:1000`. |
| Container restarts in a loop | `docker compose logs seeksorter`. Usually `SEEKSORTER_TOKEN` is missing (the service refuses to start without it) or the folders overlap. |
| MusicBrainz lookups are slow | Normal on a cold cache. Requests are limited to one per second and then cached. `SEEKSORTER_CONTACT` should be set. |

### Sorting an existing folder

Once `serve` has been sorting new downloads for a while, an existing unsorted folder can go through the same `run` pipeline. The example below calls that folder `unsorted` on the host (`/music/unsorted` in the container). Keep a copy until slskd's share points at the library. Undo restores paths, not tags.

1. Stop the service (`docker compose stop seeksorter`).
2. Dry-run first. It prints the plan and asks before changing anything. Read the review list. Without `--mb-cache` the process tries to create `data/` inside the image and fails with `Permission denied: 'data'`. Add `-it` when the prompt needs an answer.

   ```sh
   docker compose run --rm seeksorter run /music/unsorted --library /music/library --db /app/seeksorter/seeksorter.db --mb-cache /app/seeksorter/musicbrainz.db
   ```

3. Answer `y` to apply. The first pass is slow because of the one-request-per-second MusicBrainz limit.
4. Work through `/music/_review`.
5. Point slskd's share at `/music/library`, stop sharing the old folder, and start the service again.

## Known limits

- Disc folders that slskd saved as separate top-level downloads are separate albums. The second one can land in review because the library folder already exists.
- The webhook queue is in memory. A restart drops waiting jobs and resets the 24-hour clock. The sweep still finds folders that are still in the downloads directory.
- Undo restores paths. It does not restore previous tags.
- One journal, one writer. A manual `run` or `undo` while `serve` holds the lock fails until `serve` is stopped.
- WAV albums always go to review.
- A destination that already exists is never merged into. The new copy goes to review.
- Category names and the release-type table are constants in code, not a config file.
