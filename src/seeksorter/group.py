"""Split scanned files into albums.

Albums are built from tags with a root folder::


1. Each audio file's album root is its folder (or parent folder if there is 
   a disc folder)
2. Within an album root, tracks are split by an album tag.
3. Non-audio files belong to the nearest enclosing album root, which is the folder
    containing exactly one album.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .scan import ScanResult, Track

_DISC_DIR_RE = re.compile(r"(?:disc|disk|cd)\s*[-_.]?\s*(\d{1,2})", re.IGNORECASE)
_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿­"), None)


def disc_folder_number(name: str) -> int | None:
    # Disc 2' / 'CD2' / 'disk_3' -> 2/2/3. Return None if the disc is titled
    m = _DISC_DIR_RE.fullmatch(name.strip())
    return int(m.group(1)) if m else None


def normalize(text: str) -> str:
    # Comparison key
    text = unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH).casefold()
    return re.sub(r"\s+", " ", text).strip()


@dataclass
class Album:
    root: Path
    tracks: list[Track]
    lyrics: list[Path] = field(default_factory=list)
    others: list[Path] = field(default_factory=list)


@dataclass
class Grouping:
    albums: list[Album]
    unassigned: list[Path]


def album_root(directory: Path, scan_root: Path) -> Path:
    if directory != scan_root and disc_folder_number(directory.name) is not None:
        return directory.parent
    return directory


def group(scan: ScanResult) -> Grouping:
    by_root: dict[Path, list[Track]] = defaultdict(list)
    for track in scan.tracks:
        by_root[album_root(track.path.parent, scan.root)].append(track)

    albums: list[Album] = []
    albums_at_root: dict[Path, list[Album]] = defaultdict(list)
    for root in sorted(by_root):
        by_album: dict[str, list[Track]] = defaultdict(list)
        for track in by_root[root]:
            by_album[normalize(track.album or "")].append(track)
        for key in sorted(by_album):
            album = Album(root=root, tracks=by_album[key])
            albums.append(album)
            albums_at_root[root].append(album)

    unassigned: list[Path] = []

    def owner(path: Path) -> Album | None:
        directory = path.parent
        while True:
            if directory in albums_at_root:
                candidates = albums_at_root[directory]
                return candidates[0] if len(candidates) == 1 else None
            if directory == scan.root or directory.parent == directory:
                return None
            directory = directory.parent

    for path in scan.lyrics:
        album = owner(path)
        (album.lyrics if album else unassigned).append(path)
    for path in scan.others:
        album = owner(path)
        (album.others if album else unassigned).append(path)

    return Grouping(albums=albums, unassigned=unassigned)
