"""Find a cover image for an album.

Priority: Image files in album folder -> Cover Art Archive -> Deezer -> iTunes
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from difflib import SequenceMatcher
from pathlib import Path

from ..group import normalize
from .musicbrainz import Release

# (url, user_agent) -> (http status, body, content type)
Fetcher = Callable[[str, str], tuple[int, bytes, str]]

CAA = "https://coverartarchive.org"
DEEZER = "https://api.deezer.com/search/album"
ITUNES = "https://itunes.apple.com/search"

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
_FORMAT_RANK = {"image/png": 0, "image/jpeg": 1, "image/webp": 2}
# "cover (disc 2).jpg" still counts: the stem starts with the word.
_PREFERRED = re.compile(r"^(?:cover|folder|front|album|albumart|artwork|frontcover)\b", re.IGNORECASE)
# Deezer's stand-in when an album has no artwork (md5 of the empty string).
_DEEZER_BLANK = "d41d8cd98f00b204e9800998ecf8427e"
_MAX_IMAGE = 15 * 1024 * 1024
_TITLE_MIN = 0.80
_ARTIST_MIN = 0.55


class CoverArtError(Exception):
    """The service could not be reached."""


def _http_get(url: str, user_agent: str) -> tuple[int, bytes, str]:
    request = urllib.request.Request(url, headers={"User-Agent": user_agent, "Accept": "application/json, */*;q=0.8"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            ctype = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
            return response.status, response.read(), ctype
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), ""
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise CoverArtError(f"network error: {exc}") from exc


def sniff_mime(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _similar(a: str, b: str) -> float:
    a, b = normalize(a), normalize(b)
    return SequenceMatcher(None, a, b).ratio() if a or b else 1.0


def _ext_rank(path: Path) -> int:
    ext = path.suffix.lower()
    if ext == ".png":
        return 0
    if ext in {".jpg", ".jpeg"}:
        return 1
    return 2  # .webp


def _image_rank(path: Path, root: Path | None) -> tuple:
    stem = path.stem
    kind = 0 if _PREFERRED.search(stem) else 1
    nested = 0 if root is None or path.parent == root else 1
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    return (kind, nested, _ext_rank(path), -size)


def folder_cover(paths: list[Path], root: Path | None = None) -> tuple[bytes, str] | None:
    """The best image already saved next to the album, if it looks like a picture."""
    images = [
        p for p in paths
        if p.suffix.lower() in _IMAGE_EXTS
        and _PREFERRED.search(p.stem)
    ]
    for path in sorted(images, key=lambda p: _image_rank(p, root)):
        try:
            data = path.read_bytes()
        except OSError:
            continue
        mime = sniff_mime(data)
        if mime in _FORMAT_RANK and 32 <= len(data) <= _MAX_IMAGE:
            return data, mime
    return None


def _mime_from_url(url: str) -> str | None:
    path = urllib.parse.urlparse(url).path.lower()
    if path.endswith(".png"):
        return "image/png"
    if path.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if path.endswith(".webp"):
        return "image/webp"
    return None


def _thumbnail(img: dict) -> str | None:
    thumbs = img.get("thumbnails") or {}
    for key in ("1200", "large", "500"):
        if thumbs.get(key):
            return thumbs[key]
    return None


def _caa_urls(data: dict) -> list[str]:
    """Front images, PNG first, then a JPEG thumbnail, then WebP."""
    images = [img for img in data.get("images") or [] if isinstance(img, dict)]
    fronts = [img for img in images if img.get("front") or "Front" in (img.get("types") or [])]
    ranked: list[tuple[int, str]] = []
    for img in fronts or images:
        original = img.get("image") or ""
        mime = _mime_from_url(original)
        thumb = _thumbnail(img)
        if mime == "image/png" and original:
            ranked.append((0, original))
        elif mime == "image/webp" and original:
            ranked.append((2, original))
        elif mime == "image/jpeg":
            ranked.append((1, thumb or original))
        elif thumb:
            ranked.append((1, thumb))  # a GIF (or anything else) still has a JPEG thumbnail
        elif original and mime is None:
            ranked.append((3, original))
    ranked.sort(key=lambda item: item[0])
    urls: list[str] = []
    for _, url in ranked:
        if url not in urls:
            urls.append(url)
    return urls


def _larger_itunes(url: str) -> str:
    # artworkUrl100 is 100x100; the same file exists at 600.
    return re.sub(r"\d+x\d+(bb|bss)", r"600x600\1", url)


def _pick(release: Release, hits: list[dict], title_of, artist_of, count_of) -> dict | None:
    best = None
    wanted = sum(len(m.tracks) for m in release.media)
    for hit in hits:
        title = title_of(hit)
        artist = artist_of(hit)
        if _similar(release.title, title) < _TITLE_MIN or _similar(release.artist, artist) < _ARTIST_MIN:
            continue
        count = count_of(hit)
        score = _similar(release.title, title) + 0.05 * (count == wanted)
        if best is None or score > best[0]:
            best = (score, hit)
    return best[1] if best else None


class CoverArt:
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
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS cache (url TEXT PRIMARY KEY, status INTEGER NOT NULL, "
            "content_type TEXT NOT NULL, body BLOB NOT NULL)"
        )
        self._user_agent = user_agent
        self._fetch = fetch
        self._min_interval = min_interval
        self._sleep = sleep
        self._clock = clock
        self._last_request: float | None = None
        self.requests = 0

    def close(self) -> None:
        self._db.close()

    def find(self, release: Release, paths: list[Path], root: Path | None = None) -> tuple[bytes, str] | None:
        """(image bytes, mime). None when every source comes up empty."""
        found = folder_cover(paths, root)
        if found:
            return found
        for source in (self._caa, self._deezer, self._itunes):
            try:
                found = source(release)
            except CoverArtError:
                continue
            if found:
                return found
        return None

    def _get(self, url: str) -> tuple[bytes, str] | None:
        row = self._db.execute("SELECT status, content_type, body FROM cache WHERE url = ?", (url,)).fetchone()
        if row:
            status, ctype, body = row
            return (body, ctype) if status == 200 and body else None

        for attempt in range(3):
            if self._last_request is not None:
                wait = self._min_interval - (self._clock() - self._last_request)
                if wait > 0:
                    self._sleep(wait)
            try:
                status, body, ctype = self._fetch(url, self._user_agent)
            except CoverArtError:
                self._last_request = self._clock()
                if attempt == 2:
                    return None
                self._sleep(2 * 2**attempt)
                continue
            self._last_request = self._clock()
            self.requests += 1
            if status == 200 and body:
                self._store(url, 200, ctype, body)
                return body, ctype
            if status == 404:
                self._store(url, 404, "", b"")
                return None
            if status in (429, 503) and attempt < 2:
                self._sleep(2 * 2**attempt)
                continue
            return None
        return None

    def _store(self, url: str, status: int, ctype: str, body: bytes) -> None:
        self._db.execute("INSERT OR REPLACE INTO cache VALUES (?, ?, ?, ?)", (url, status, ctype, body))
        self._db.commit()

    def _json(self, url: str) -> dict | None:
        got = self._get(url)
        if not got:
            return None
        try:
            data = json.loads(got[0])
        except (json.JSONDecodeError, UnicodeError):
            return None
        return data if isinstance(data, dict) else None

    def _image(self, url: str) -> tuple[bytes, str] | None:
        got = self._get(url)
        if not got:
            return None
        body, _ctype = got  # the bytes decide; a GIF labeled image/jpeg is still a GIF
        mime = sniff_mime(body)
        if mime not in _FORMAT_RANK or not 32 <= len(body) <= _MAX_IMAGE:
            return None
        return body, mime

    def _caa(self, release: Release) -> tuple[bytes, str] | None:
        # The release first, then its release group (a reissue often has no art of its own).
        ids = [("release", release.id)]
        if release.group_id and release.group_id != release.id:
            ids.append(("release-group", release.group_id))
        for kind, mbid in ids:
            data = self._json(f"{CAA}/{kind}/{mbid}")
            if not data:
                continue
            for url in _caa_urls(data):
                image = self._image(url)
                if image:
                    return image
        return None

    def _deezer(self, release: Release) -> tuple[bytes, str] | None:
        artist = release.artist.replace('"', " ")
        album = release.title.replace('"', " ")
        query = f'artist:"{artist}" album:"{album}"' if artist else f'album:"{album}"'
        url = DEEZER + "?" + urllib.parse.urlencode({"q": query, "limit": "5"})
        data = self._json(url) or {}
        hit = _pick(
            release,
            [h for h in data.get("data") or [] if isinstance(h, dict)],
            lambda h: h.get("title") or "",
            lambda h: (h.get("artist") or {}).get("name") or "",
            lambda h: h.get("nb_tracks") or 0,
        )
        if not hit:
            return None
        cover = hit.get("cover_xl") or hit.get("cover_big") or hit.get("cover") or ""
        if not cover or _DEEZER_BLANK in cover:
            return None
        return self._image(cover)

    def _itunes(self, release: Release) -> tuple[bytes, str] | None:
        term = f"{release.artist} {release.title}".strip()
        url = ITUNES + "?" + urllib.parse.urlencode({"term": term, "entity": "album", "limit": "5"})
        data = self._json(url) or {}
        hit = _pick(
            release,
            [h for h in data.get("results") or [] if isinstance(h, dict)],
            lambda h: h.get("collectionName") or "",
            lambda h: h.get("artistName") or "",
            lambda h: h.get("trackCount") or 0,
        )
        art = (hit or {}).get("artworkUrl100") or ""
        if not art:
            return None
        return self._image(_larger_itunes(art))
