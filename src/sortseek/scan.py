"""Scan a folder, classify files and read audio tags"""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import mutagen
from mutagen.flac import FLAC
from mutagen.mp4 import MP4

from .config import AUDIO_EXTS, LYRICS_EXTS, Config


def _leading_int(value: str | None) -> int | None:
    """'05/12' -> 5, '1' -> 1, 'A1' -> None."""
    if not value:
        return None
    m = re.match(r"\s*(\d+)", value)
    return int(m.group(1)) if m else None


@dataclass
class Track:
    path: Path
    tags: dict[str, list[str]] = field(default_factory=dict)  # lower-cased keys
    has_art: bool = False
    duration: float | None = None
    error: str | None = None

    @property
    def ext(self) -> str:
        return self.path.suffix.lower().lstrip(".")

    def tag(self, *keys: str) -> str | None:
        """First non-empty value among the given keys."""
        for key in keys:
            for value in self.tags.get(key, []):
                value = value.strip()
                if value:
                    return value
        return None

    @property
    def album(self) -> str | None:
        return self.tag("album")

    @property
    def albumartist(self) -> str | None:
        return self.tag("albumartist", "album artist", "album_artist")

    @property
    def artist(self) -> str | None:
        return self.tag("artist")

    @property
    def title(self) -> str | None:
        return self.tag("title")

    @property
    def tracknumber(self) -> int | None:
        return _leading_int(self.tag("tracknumber"))

    @property
    def discnumber(self) -> int | None:
        return _leading_int(self.tag("discnumber"))

    @property
    def disctotal(self) -> int | None:
        total = self.tag("disctotal", "totaldiscs")
        if total:
            return _leading_int(total)
        disc = self.tag("discnumber")
        if disc and "/" in disc:
            return _leading_int(disc.split("/", 1)[1])
        return None

    @property
    def year(self) -> str | None:
        # Release year
        for key in ("originaldate", "originalyear", "date", "year"):
            m = re.match(r"\s*(\d{4})", self.tag(key) or "")
            if m:
                return m.group(1)
        return None

    @property
    def mb_albumid(self) -> str | None:
        return self.tag("musicbrainz_albumid")

    @property
    def is_compilation(self) -> bool:
        return (self.tag("compilation") or "").lower() in {"1", "true", "yes"}

    @property
    def release_types(self) -> tuple[str, ...]:
        # MusicBrainz release types written by Picard
        found: list[str] = []
        for key in ("releasetype", "musicbrainz_albumtype", "release type"):
            for value in self.tags.get(key, []):
                for part in re.split(r"[;,/]", value):
                    part = part.strip().lower()
                    if part and part not in found:
                        found.append(part)
        return tuple(found)


@dataclass
class ScanResult:
    root: Path
    tracks: list[Track] = field(default_factory=list)
    lyrics: list[Path] = field(default_factory=list)
    others: list[Path] = field(default_factory=list)
    junk: list[Path] = field(default_factory=list)


def classify(path: Path, junk_patterns: tuple[str, ...]) -> str:
    name = path.name.lower()
    if any(fnmatch.fnmatchcase(name, pattern.lower()) for pattern in junk_patterns):
        return "junk"
    ext = path.suffix.lower().lstrip(".")
    if ext in AUDIO_EXTS:
        return "audio"
    if ext in LYRICS_EXTS:
        return "lyrics"
    return "other"


def _has_art(path: Path, f: mutagen.FileType) -> bool:
    if isinstance(f, FLAC):
        return bool(f.pictures)
    tags = f.tags
    if tags is not None and any(str(k).lower() == "metadata_block_picture" for k in tags.keys()):
        return True  # Ogg Vorbis / Opus
    try:
        raw = mutagen.File(path)  # non-easy view exposes picture frames
    except Exception:
        return False
    raw_tags = getattr(raw, "tags", None)
    if raw_tags is None:
        return False
    if isinstance(raw, MP4):
        return bool(raw_tags.get("covr"))
    return any(str(k).startswith("APIC") for k in raw_tags.keys())  # ID3 (MP3, WAV, AIFF)


def read_track(path: Path) -> Track:
    try:
        f = mutagen.File(path, easy=True)
    except Exception as exc:  # corrupt file, permission error, etc
        return Track(path, error=f"unreadable: {exc}")
    if f is None:
        return Track(path, error="unrecognized audio format")

    tags: dict[str, list[str]] = {}
    if f.tags is not None:
        for key in f.tags.keys():
            try:
                values = f.tags[key]
            except Exception:
                continue
            if not isinstance(values, list):
                values = [values]
            tags.setdefault(str(key).lower(), []).extend(str(v) for v in values)

    return Track(
        path,
        tags=tags,
        has_art=_has_art(path, f),
        duration=getattr(f.info, "length", None),
    )


def scan(root: Path, config: Config, progress: Callable[[int], None] | None = None) -> ScanResult:
    # Read every file's tags
    root = root.resolve()
    result = ScanResult(root=root)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if path.is_symlink():
                continue
            kind = classify(path, config.junk_patterns)
            if kind == "audio":
                result.tracks.append(read_track(path))
                if progress:
                    progress(len(result.tracks))
            elif kind == "lyrics":
                result.lyrics.append(path)
            elif kind == "junk":
                result.junk.append(path)
            else:
                result.others.append(path)
    return result
