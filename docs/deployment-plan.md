# Deployment plan

How to run seeksorter next to slskd on the server, so finished downloads are sorted automatically.
This covers milestone 6 (Docker + server deploy). Migrating the existing `main/` folder is milestone 7 and
is only outlined at the end.

## What you end up with

```
slskd container ──(webhook: DownloadDirectoryComplete)──▶ seeksorter container
   writes /downloads/<album>                                 reads /music/download/<album>
                                                             looks it up on MusicBrainz
                                                             writes tags + cover art
                                                             moves it to /music/library/...
                                                             or /music/_review/... if unsure
```

Both containers sit in one compose project. seeksorter is reached as `http://seeksorter:8123/hook` over the
compose network, so no port is published to the host.

| Thing | slskd sees | seeksorter sees | On the host |
|---|---|---|---|
| Finished downloads | `/downloads` | `/music/download` | `/home/tera/Music/download` |
| Library (new) | | `/music/library` | `/home/tera/Music/library` |
| Review folder (new) | | `/music/_review` | `/home/tera/Music/_review` |
| seeksorter state (journal, caches) | | `/app/seeksorter/` | `/home/tera/slskd/seeksorter/` |

seeksorter mounts **only** `/home/tera/Music:/music`, not `/downloads` as a second mount. A move between two
mounts fails with "Invalid cross-device link", even when both are on the same disk. The webhook still says
`/downloads/...`, so `--downloads-prefix /downloads` maps it onto `/music/download`.

## Before you start

- SSH access to the server, with Docker and the compose plugin (`docker compose version`).
- The slskd compose project in `/home/tera/slskd/` (`compose.yml`, `slskd.yml`) running as user `1000:1000`.
- This repository on the server (step 2).
- An email address or URL to put in the MusicBrainz User-Agent (they ask clients to identify themselves).

## Step 1: Check the folders

```sh
cd /home/tera/Music
stat -c '%d %n' download main                 # the device numbers must be the same
mkdir -p library _review /home/tera/slskd/seeksorter
stat -c '%u:%g %n' . download library _review /home/tera/slskd/seeksorter   # all should be 1000:1000
```

If any of them isn't `1000:1000`, run `sudo chown 1000:1000 <folder>`. seeksorter runs as `1000:1000` like
slskd, so it can write wherever slskd can.

Do not add `library/` to slskd's shares yet. Share it only after you've looked at a few sorted albums
(milestone 7 switches the share over).

## Step 2: Put the code on the server

```sh
cd /home/tera
git clone <your repository URL> seeksorter
```

To update later: `cd /home/tera/seeksorter && git pull`, then step 6.

## Step 3: Add seeksorter to the compose file

Edit `/home/tera/slskd/compose.yml` and add the service below. A ready-made copy is in
[slskd compose.yml](<slskd compose.yml>), but that one is written to be run from this repository's `docs/`
folder. On the server the build context is the clone, so use:

```yaml
  seeksorter:
    image: seeksorter
    build:
      context: /home/tera/seeksorter
    container_name: seeksorter
    user: "1000:1000"
    environment:
      - SEEKSORTER_TOKEN=${SEEKSORTER_TOKEN}
      - SEEKSORTER_CONTACT=${SEEKSORTER_CONTACT:-}
    volumes:
      - /home/tera/Music:/music
      - /home/tera/slskd:/app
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

Notes:

- `/home/tera/slskd:/app` is the same mount slskd uses; seeksorter keeps its files in the `seeksorter/` folder
  inside it.
- `stop_grace_period: 2m` gives a running job time to finish when the container is stopped. seeksorter finishes
  the job it is on, then exits.
- The review folder defaults to `_review` next to the library, so `/music/_review`.

## Step 4: Create the secrets

Next to `compose.yml`, create `/home/tera/slskd/.env`:

```sh
cd /home/tera/slskd
printf 'SEEKSORTER_TOKEN=%s\nSEEKSORTER_CONTACT=%s\n' "$(openssl rand -hex 32)" "hello@example.com" > .env
chmod 600 .env
cat .env     # copy the token for step 5
```

The token is a shared secret. seeksorter rejects any webhook that doesn't carry it. Keep `.env` out of git.

## Step 5: Tell slskd to call the webhook

In `/home/tera/slskd/slskd.yml` add (or extend) the `integrations` block, with the token from step 4:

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

The port is 8123, not the 8080 used in the old plan. The key names come from slskd's own template (the
commented `integrations:` block in `slskd.yml`); if your slskd version differs, copy its structure and keep the
three things that matter: the event `DownloadDirectoryComplete`, the URL, and the token header. slskd reads
`slskd.yml` at start, so restart it after editing (step 6).

## Step 6: Build and start

```sh
cd /home/tera/slskd
docker compose build seeksorter
docker compose up -d seeksorter
docker compose restart slskd          # picks up the webhook config
docker compose logs -f seeksorter     # expect: Listening on http://0.0.0.0:8123/hook
```

## Step 7: Check that it works

1. **Webhook reachable, token enforced.** From the slskd container:
   ```sh
   docker compose exec slskd wget -S -O- --content-on-error --header="X-Seeksorter-Token: wrong" --post-data="{}" http://seeksorter:8123/hook
   ```
   Expect `HTTP/1.0 401 Unauthorized` and `{"error": "bad token"}`. `wget` exits non-zero on that reply, which
   is the result you want. A quiet `wget -q` prints nothing for a 401, so it cannot tell a refusal from a
   failed connection. (If slskd's image has no `wget`, skip to point 2.)
2. **One real album.** Download a small album you don't already have through slskd. Within a few minutes
   (2 minutes quiet time, plus the lookup) it should appear under `/home/tera/Music/library/<Artist>/<Type>/`
   with tags and a cover. `docker compose logs seeksorter` shows what happened.
3. **A bad one.** Download something obscure that MusicBrainz won't know. It should land in
   `/home/tera/Music/_review/` and the download folder should be empty.
4. **Missed webhook.** Copy an album folder into `/home/tera/Music/download/` by hand. The sweep picks it up
   within 30 minutes.

If all four work, the deployment is done.

## Day to day

| Task | Command (in `/home/tera/slskd`) |
|---|---|
| See what it is doing | `docker compose logs -f seeksorter` |
| Update seeksorter | `git -C /home/tera/seeksorter pull && docker compose build seeksorter && docker compose up -d seeksorter` |
| Stop it | `docker compose stop seeksorter` (finishes the current job first) |
| Look at what needs a human | `ls /home/tera/Music/_review` |
| Undo the last run | stop seeksorter first, then `docker compose run --rm seeksorter undo --db /app/seeksorter/seeksorter.db`, then start it again |
| Past runs | `docker compose run --rm seeksorter undo --list --db /app/seeksorter/seeksorter.db` |

Things to know:

- **Undo puts paths back, not tags.** Files keep the new tags.
- **One run at a time.** The journal is locked while something runs. `docker compose run` while the service is
  working on a job exits with "another seeksorter run is already using this journal"; the service itself just
  retries that job 30 minutes later. Stop the service for undo and for manual runs.
- **A short album waits.** If tracks are missing from a disc that is present, the album waits and is retried
  every 30 minutes for up to 24 hours, then goes to `_review/` as `incomplete`. A missing whole disc is sorted.
- **Jobs are kept in memory.** After a restart the sweep re-finds anything still in `download/`, but the
  24-hour clock for a waiting album starts again.
- **Backups.** Back up `/home/tera/slskd/seeksorter/` (the journal) along with the music. The MusicBrainz and
  cover caches in it can be deleted safely; they are rebuilt.

## Rolling back

- **Stop sorting:** `docker compose stop seeksorter`. Downloads then sit in `download/` untouched.
- **Remove the webhook:** delete the `seeksorter` block in `slskd.yml` and restart slskd.
- **Put sorted albums back:** undo runs one at a time (see the table). Each run is one webhook job or one sweep.
- **Remove it entirely:** `docker compose rm -sf seeksorter`, remove the service from `compose.yml`.

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| Nothing happens after a download | Check `docker compose logs seeksorter`. If no `POST` is seen, slskd isn't calling the hook: check the URL, that slskd was restarted, and the token. The sweep will still pick the folder up within 30 minutes. |
| Every request is `401` | The token in `slskd.yml` differs from `SEEKSORTER_TOKEN` in `.env`. |
| `path is outside the downloads folder` (400) | `--downloads-prefix` doesn't match slskd's `directories.downloads` (it should be `/downloads`). |
| `Invalid cross-device link` in the logs | A folder is on a different mount. Library, review and downloads must all be under the one `/music` mount. |
| Album stays in `download/`, job says `waiting` | It is settling, incomplete, MusicBrainz is unreachable (`api_error`), or another run holds the journal. The reason is in the logs. |
| Album went to `_review/` | `ambiguous`, `no_match`, `incomplete`, a WAV file, a tag that didn't stick, or a destination that already exists. The reason is in the journal note (`undo --list` and the run output). |
| `Permission denied` | The folders in step 1 aren't owned by `1000:1000`. |
| Container restarts in a loop | `docker compose logs seeksorter`; usually `SEEKSORTER_TOKEN` missing (the service refuses to start without it) or overlapping folders. |
| MusicBrainz lookups are slow | Normal for the first run; they are limited to one per second and cached afterwards. Make sure `SEEKSORTER_CONTACT` is set. |

## Known limits

- If slskd saves each disc of an album as a separate top-level folder (`CD1`, `CD2`), each is sorted on its
  own and the second one may go to `_review/` as "destination already exists". Discs inside one album folder
  are fine.
- The webhook queue isn't stored on disk (see above).

## Later: migrating `main/` (milestone 7)

Not part of this deployment. Outline, once the above has run well for a while:

1. Stop the service (`docker compose stop seeksorter`).
2. Dry-run first: `docker compose run --rm seeksorter run /music/main --library /music/library --db /app/seeksorter/seeksorter.db --mb-cache /app/seeksorter/musicbrainz.db`. It prints the plan and asks before changing anything. Read the review list. Without `--mb-cache` it tries to create `data/` inside the image and fails with `Permission denied: 'data'`. Add `-it` when you want to answer the prompt.
3. Answer `y` to apply (or run it in a terminal you can answer in). Tagging and moving ~3000 files takes a while the first time because of the one-per-second MusicBrainz limit.
4. Work through `/music/_review`.
5. Point slskd's share at `/music/library` and remove `/music/main`, then start the service again.

Keep a copy of `main/` until step 5 is done; undo restores paths, not tags.
