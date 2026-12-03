# seeksorter

seeksorter sorts albums downloaded with [slskd](https://github.com/slskd/slskd) and any unorganized music folders into an organized library.

## Features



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

```

If you are using docker,