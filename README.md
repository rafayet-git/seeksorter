# seeksorter

seeksorter sorts albums downloaded with [slskd](https://github.com/slskd/slskd) and any unorganized music folders into an organized library.

## Features

- Matches each album on MusicBrainz and sorts it as `Album Artist/Release Type/(Year) Album` on a dedicated music library folder. Albums that can't be sorted automatically get sent to a review folder.
- Writes missing tags/metadata and cover art for each song.
- Cached API retrievals from MusicBrainz/Cover Art providers for fast re-runs
- Automatically sort album folders from slskd once downloading finishes

## Usage

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

Before running, it's recommended that you set your MusicBrainz user agent with an e-mail, either by passing --contact or setting the `SEEKSORTER_CONTACT` environment variable. 

```sh
uv sync

# Scan
uv run seeksorter scan ~/Music/unsorted         # summary and plan
uv run seeksorter scan ~/Music/unsorted --tree  # print the resulting library tree

# Apply and Sort 
uv run seeksorter run ~/Music/unsorted --library ~/Music/library        # show the plan, then ask before writing tags and moving files
uv run seeksorter run ~/Music/unsorted --library ~/Music/library --yes  # auto-accept
uv run seeksorter undo                                                  # undo the last run
uv run seeksorter undo --list                                           # list past runs

# Sort downloads as they finish (slskd POSTs to http://host:8123/hook)
uv run seeksorter serve --downloads ~/Music/downloads --library ~/Music/library --token "$SEEKSORTER_TOKEN"

# Run tests
uv run pytest

```

### Options

Run `seeksorter --help` or `seeksorter <command> --help` to get a full list of all command options.

`scan SOURCE`:

| Option | Meaning |
|---|---|
| `--library DIR` | (required) the directory that sorted albums will go to |
| `--no-match` | skip the MusicBrainz lookups (offline, not recommended) |
| `--tree` | print the resulting library tree |
| `-v`, `--verbose` | show warnings and every file move |
| `--csv FILE`, `--json FILE` | write the plan on a CSV or JSON file |
| `--contact EMAIL_OR_URL` | Your contact info on the User-Agent for APIs (or set `SEEKSORTER_CONTACT`) |
| `--mb-cache FILE` | MusicBrainzlookup cache (default `data/musicbrainz.db`) |

`run SOURCE`: Takes the options `--no-match`, `--tree`, `-v`, `--csv`, `--json`, `--contact`, and `--mb-cache`, plus:

| Option | Meaning |
|---|---|
| `--library DIR` | (required) the directory that sorted albums will go to |
| `--review DIR` | directory for albums that aren't sortable (default `_review` created next to library) |
| `--db FILE` | move journal for `undo` (default `data/seeksorter.db`) |
| `-y`, `--yes` | don't ask for confirmation |
| `--cover-cache FILE` | Cover art lookup cache (default: `coverart.db` next to `--mb-cache`) |

`serve`: Takes the options `--review`, `--db`, `--contact`,`--cover-cache`, and `--mb-cache`, plus:

| Option | Meaning |
|---|---|
| `--downloads DIR` | (required) folder slskd downloads into |
| `--downloads-prefix PATH` | the same downloads folder that slskd reads it as (default: same as `--downloads`) |
| `--token SECRET` | shared secret in the `X-Seeksorter-Token` header (or set `SEEKSORTER_TOKEN`) |
| `--host`, `--port` | where to listen (default `0.0.0.0:8123`) |
| `--settle-minutes N` | a folder must be unchanged this long before sorting (default 2) |
| `--retry-minutes N` | how often a short album is tried again (default 30) |
| `--give-up-hours N` | after this a short album is sent to review (default 24) |
| `--sweep-minutes N` | how often downloads is scanned for albums without a webhook  (default 30) |

`undo RUN_ID`:

| Option | Meaning |
|---|---|
| `--list` | print past runs |
| `--db FILE` | journal to read (default `data/seeksorter.db`) |

## Deployment

With serve running, add this to slskd's config:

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
            value: <token>
      timeout: 5000
      retry:
        attempts: 3
```

If you are using docker, add this to slskd's compose file:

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

You will need to make an `.env` file that contains the values for `SEEKSORTER_TOKEN` and `SEEKSORTER_CONTACT`. Make sure the token matches what is in your slskd config.

Run this on the slskd directory:

```bash
cd ~/slskd
docker compose build seeksorter
docker compose up -d seeksorter
docker compose restart slskd          # picks up the webhook config
docker compose logs -f seeksorter     # expect: Listening on http://0.0.0.0:8123/hook
```