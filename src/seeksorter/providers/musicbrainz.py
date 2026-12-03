"""MusicBrainz web service client: rate limited (1 request/s) and cached in SQLite."""

from __future__ import annotations

import json
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

API = "https://musicbrainz.org/ws/2"

# (url, user_agent) -> (http status, body). Replaced in tests.
Fetcher = Callable[[str, str], tuple[int, str]]

_LUCENE_SPECIAL = set('+-&|!(){}[]^"~*?:\\/')


class MusicBrainzError(Exception):
    """The service could not be reached or refused the request."""


def _http_get(url: str, user_agent: str) -> tuple[int, str]:
    request = urllib.request.Request(url, headers={"User-Agent": user_agent, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise MusicBrainzError(f"network error: {exc}") from exc


@dataclass(frozen=True)
class RTrack:
    position: int
    title: str
    length: float | None  # seconds
    artist: str = ""  # track artist credit; empty means the release's artist
    id: str = ""  # release track id, or the recording id when the response has no track id


@dataclass(frozen=True)
class Medium:
    position: int  # disc number
    tracks: tuple[RTrack, ...]


@dataclass(frozen=True)
class Release:
    id: str
    title: str
    artist: str  # full artist credit, e.g. "Czarface & MF DOOM"
    date: str
    country: str
    status: str
    group_id: str
    release_types: tuple[str, ...]  # lower-case, primary + secondary, e.g. ("album", "live")
    media: tuple[Medium, ...]

    @property
    def year(self) -> str | None:
        return self.date[:4] if self.date[:4].isdigit() else None

    @property
    def url(self) -> str:
        return f"https://musicbrainz.org/release/{self.id}"


def _credit(credits) -> str:
    return "".join(
        (c.get("name") or (c.get("artist") or {}).get("name", "")) + (c.get("joinphrase") or "")
        for c in credits or []
    )


def parse_release(data: dict) -> Release:
    credit = _credit(data.get("artist-credit"))
    group = data.get("release-group") or {}
    types: list[str] = []
    for raw in [group.get("primary-type"), *group.get("secondary-types", [])]:
        for part in (raw or "").lower().split("/"):  # "Mixtape/Street" -> mixtape, street
            if part and part not in types:
                types.append(part)
    media = []
    for m in data.get("media", []):
        tracks = []
        for t in m.get("tracks", []):
            recording = t.get("recording") or {}
            ms = t.get("length") or recording.get("length")
            artist = _credit(t.get("artist-credit")) or _credit(recording.get("artist-credit")) or credit
            tracks.append(RTrack(
                int(t["position"]), t["title"], ms / 1000 if ms else None,
                artist, t.get("id") or recording.get("id") or "",
            ))
        media.append(Medium(int(m["position"]), tuple(tracks)))
    return Release(
        id=data["id"],
        title=data.get("title", ""),
        artist=credit,
        date=data.get("date") or "",
        country=data.get("country") or "",
        status=data.get("status") or "",
        group_id=group.get("id") or data["id"],
        release_types=tuple(types),
        media=tuple(media),
    )


def lucene_quote(text: str) -> str:
    # Quote a value for a search query: "AC/DC" -> "AC\/DC"
    return '"' + "".join("\\" + c if c in _LUCENE_SPECIAL else c for c in text) + '"'


class MusicBrainz:
    def __init__(
        self,
        cache_path: Path,
        user_agent: str,
        fetch: Fetcher = _http_get,
        min_interval: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(cache_path)
        self._db.execute("CREATE TABLE IF NOT EXISTS cache (url TEXT PRIMARY KEY, body TEXT NOT NULL)")
        self._user_agent = user_agent
        self._fetch = fetch
        self._min_interval = min_interval
        self._sleep = sleep
        self._clock = clock
        self._last_request: float | None = None
        self.requests = 0  # real (non-cached) requests made

    def close(self) -> None:
        self._db.close()

    def _get(self, path: str, params: dict[str, str]) -> dict | None:
        query = urllib.parse.urlencode({**params, "fmt": "json"}, quote_via=urllib.parse.quote)
        url = f"{API}/{path}?{query}"
        row = self._db.execute("SELECT body FROM cache WHERE url = ?", (url,)).fetchone()
        if row:
            return json.loads(row[0])

        for attempt in range(3):
            if self._last_request is not None:
                wait = self._min_interval - (self._clock() - self._last_request)
                if wait > 0:
                    self._sleep(wait)
            try:
                status, body = self._fetch(url, self._user_agent)
            except MusicBrainzError:  # connection reset, timeout, ...: back off and try again
                self._last_request = self._clock()
                if attempt == 2:
                    raise
                self._sleep(2 * 2**attempt)
                continue
            self._last_request = self._clock()
            self.requests += 1
            if status == 200:
                self._db.execute("INSERT OR REPLACE INTO cache VALUES (?, ?)", (url, body))
                self._db.commit()
                return json.loads(body)
            if status == 404:
                self._db.execute("INSERT OR REPLACE INTO cache VALUES (?, ?)", (url, "null"))
                self._db.commit()
                return None
            if status in (429, 503):  # too many requests: back off and try again
                self._sleep(2 * 2**attempt)
                continue
            raise MusicBrainzError(f"HTTP {status} for {path}")
        raise MusicBrainzError(f"rate limited on {path}")

    def release(self, mbid: str) -> Release | None:
        data = self._get(
            f"release/{mbid}", {"inc": "artist-credits recordings release-groups"}
        )
        return parse_release(data) if data else None

    def search_releases(self, artist: str | None, album: str, tracks: int | None = None, limit: int = 10) -> list[str]:
        # Release ids, best search match first
        parts = [f"release:{lucene_quote(album)}"]
        if artist:
            parts.append(f"artist:{lucene_quote(artist)}")
        if tracks:
            parts.append(f"tracks:{tracks}")
        data = self._get("release", {"query": " AND ".join(parts), "limit": str(limit)})
        return [r["id"] for r in (data or {}).get("releases", [])]
