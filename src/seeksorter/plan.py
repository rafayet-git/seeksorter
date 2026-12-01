"""Turn grouped albums into a move plan"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from .config import UNTAGGABLE_EXTS, Config
from .group import Album, Grouping, disc_folder_number, normalize

READY = "ready"
NEEDS_LOOKUP = "needs_lookup"
REVIEW = "review"

_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿­"), None)
# Characters that are invalid on some OSes
_REPLACE = {"/": "-", "\\": "-", ":": "-", "|": "-", '"': "'", "*": "", "?": "", "<": "", ">": ""}

# Prioritize types in this order
_TYPE_PRIORITY = (
    ("soundtrack", "soundtrack"),
    ("live", "live"),
    ("compilation", "compilation"),
    ("remix", "remix"),
    ("dj-mix", "mix"),
    ("mixtape", "mix"),
    ("album", "album"),
    ("ep", "ep"),
    ("single", "single"),
)


def sanitize(name: str, max_bytes: int = 180) -> str:
    # Make one path component safe
    s = unicodedata.normalize("NFC", name).translate(_ZERO_WIDTH)
    s = "".join(_REPLACE.get(c, c) for c in s if c >= " " and c != "\x7f")
    s = re.sub(r"\s+", " ", s).strip().rstrip(". ").strip()
    if len(s.encode()) > max_bytes:
        s = s.encode()[:max_bytes].decode("utf-8", "ignore").rstrip(". ").strip()
    return s or "_"


def category_for(release_types: tuple[str, ...], is_compilation: bool = False) -> str | None:
    # Map MusicBrainz release types to a category key
    types = set(release_types)
    for release_type, category in _TYPE_PRIORITY:
        if release_type in types:
            return category
    if types:
        return "other"
    if is_compilation:
        return "compilation"
    return None


@dataclass
class Move:
    src: Path
    dst: Path  # relative to the library, review or junk root
    note: str = ""


@dataclass
class AlbumPlan:
    album: Album
    status: str = READY
    albumartist: str | None = None
    title: str | None = None
    year: str | None = None
    category: str | None = None
    dest_dir: Path | None = None  # relative to library root
    moves: list[Move] = field(default_factory=list)
    junk: list[Move] = field(default_factory=list)  # identical duplicate covers
    issues: list[str] = field(default_factory=list)  # block the move -> review
    warnings: list[str] = field(default_factory=list)  # informational

    @property
    def source(self) -> Path:
        return self.album.root


@dataclass
class LibraryPlan:
    scan_root: Path
    albums: list[AlbumPlan]
    junk: list[Move]
    unassigned: list[Move]

    def count(self, status: str) -> int:
        return sum(1 for a in self.albums if a.status == status)


def _most_common(values: list[str]) -> str | None:
    values = [v for v in values if v]
    return Counter(values).most_common(1)[0][0] if values else None


def _sha1(path: Path) -> str:
    h = hashlib.sha1()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve_artist(plan: AlbumPlan, config: Config) -> None:
    # Check for the album artist
    # Priority: album artist tag -> artist tag -> Various Artists if too mixed
    tracks = plan.album.tracks
    present = [t.albumartist for t in tracks if t.albumartist]
    if present:
        if len({normalize(v) for v in present}) > 1:
            plan.issues.append(f"inconsistent album artist tags: {sorted(set(present))[:3]}")
        plan.albumartist = _most_common(present)
        missing = len(tracks) - len(present)
        if missing:
            plan.warnings.append(f"album artist missing on {missing} track(s), using '{plan.albumartist}'")
        return

    artists = [t.artist for t in tracks if t.artist]
    if any(t.is_compilation for t in tracks):
        plan.albumartist = config.various_artists
        plan.warnings.append("no album artist tag, using Various Artists")
    elif not artists:
        plan.issues.append("no artist or album artist tags")
    else:
        top, count = Counter(artists).most_common(1)[0]
        if len({normalize(a) for a in artists}) == 1 or count * 2 >= len(tracks):
            plan.albumartist = top
            plan.warnings.append(f"no album artist tag, using track artist '{top}'")
        else:
            plan.albumartist = config.various_artists
            plan.warnings.append("no album artist tag and mixed track artists, using Various Artists")


def plan_album(album: Album, config: Config) -> AlbumPlan:
    plan = AlbumPlan(album=album)
    tracks = album.tracks

    for t in tracks:
        if t.error:
            plan.issues.append(f"{t.path.name}: {t.error}")

    # Check album tags
    plan.title = _most_common([t.album for t in tracks if t.album])
    if not plan.title:
        if all(t.title and t.artist for t in tracks):
            plan.issues.append(f"no album tag, {len(tracks)} track(s) tagged with only artist/title")
        else:
            plan.issues.append("untagged")
    elif len({normalize(t.album) for t in tracks if t.album}) > 1:
        plan.issues.append("inconsistent album tags")

    _resolve_artist(plan, config)
    plan.year = _most_common([t.year for t in tracks if t.year])
    if len({t.year for t in tracks if t.year}) > 1:
        plan.warnings.append(f"tracks have mixed years, using {plan.year}")

    # Check id's from musicbrainz
    mb_ids = {t.mb_albumid for t in tracks if t.mb_albumid}
    if len(mb_ids) > 1:
        plan.issues.append(f"tracks belong to {len(mb_ids)} different MusicBrainz releases")

    type_votes = Counter(t.release_types for t in tracks if t.release_types)
    release_types = type_votes.most_common(1)[0][0] if type_votes else ()
    plan.category = category_for(release_types, any(t.is_compilation for t in tracks))

    # Check files that cannot be tagged
    untaggable = sorted({t.ext for t in tracks if t.ext in UNTAGGABLE_EXTS})
    if untaggable:
        plan.issues.append(f"contains {', '.join(untaggable).upper()} untaggable file(s)")
    formats = {t.ext for t in tracks}
    if len(formats) > 1:
        plan.warnings.append(f"mixed formats: {', '.join(sorted(formats))}")

    # Check missing/duplicate tags
    no_number = [t for t in tracks if t.tracknumber is None]
    no_title = [t for t in tracks if not t.title]
    if no_number:
        plan.issues.append(f"{len(no_number)} track(s) without a track number")
    if no_title:
        plan.issues.append(f"{len(no_title)} track(s) without a title")

    positions = Counter((t.discnumber or 1, t.tracknumber) for t in tracks if t.tracknumber is not None)
    dupes = sorted(f"{d}-{n:02d}" for (d, n), c in positions.items() if c > 1)
    if dupes:
        plan.issues.append(f"duplicate track numbers: {', '.join(dupes[:5])}")

    no_art = sum(1 for t in tracks if not t.has_art)
    if no_art:
        plan.warnings.append(f"{no_art}/{len(tracks)} track(s) without embedded art")

    if plan.albumartist and plan.title:
        category_dir = config.category_folders[plan.category] if plan.category else "[type?]"
        album_dir = f"({plan.year}) {plan.title}" if plan.year else plan.title
        plan.dest_dir = Path(sanitize(plan.albumartist)) / category_dir / sanitize(album_dir)
        _plan_files(plan)

    if plan.issues:
        plan.status = REVIEW
    elif plan.category is None:
        plan.status = NEEDS_LOOKUP
    return plan


def _plan_files(plan: AlbumPlan) -> None:
    # Plan out where each file will be moved to
    assert plan.dest_dir is not None
    tracks = plan.album.tracks
    discs = {t.discnumber or 1 for t in tracks}
    multidisc = len(discs) > 1 or max((t.disctotal or 1 for t in tracks), default=1) > 1
    width = max(2, len(str(max((t.tracknumber or 0 for t in tracks), default=0))))

    taken: dict[Path, Path] = {}  # dst -> src
    new_stem: dict[tuple[Path, str], str] = {}  # (folder, old stem) -> new stem, for lyrics

    for t in sorted(tracks, key=lambda t: (t.discnumber or 1, t.tracknumber or 0, t.path.name)):
        if t.tracknumber is not None and t.title:
            number = f"{t.tracknumber:0{width}d}"
            if multidisc:
                number = f"{t.discnumber or 1}-{number}"
            stem = sanitize(f"{number} {t.title}")
        else:
            stem = sanitize(t.path.stem)  # already flagged as an issue
        dst = plan.dest_dir / f"{stem}{t.path.suffix.lower()}"
        plan.moves.append(Move(t.path, dst))
        taken[dst] = t.path
        new_stem[(t.path.parent, t.path.stem)] = stem

    others = list(plan.album.others)
    for path in plan.album.lyrics:
        stem = new_stem.get((path.parent, path.stem))
        if stem:
            dst = plan.dest_dir / f"{stem}{path.suffix.lower()}"
            plan.moves.append(Move(path, dst, "lyrics"))
            taken[dst] = path
        else:
            others.append(path)  # no matching track: keep its name like other files

    for path in sorted(others):
        rel = path.relative_to(plan.album.root)
        folders = [p for p in rel.parts[:-1] if disc_folder_number(p) is None]
        disc = next((disc_folder_number(p) for p in rel.parts[:-1] if disc_folder_number(p)), None)
        dst = plan.dest_dir.joinpath(*folders, path.name)
        if dst in taken:
            first = taken[dst]
            if first.stat().st_size == path.stat().st_size and _sha1(first) == _sha1(path):
                plan.junk.append(Move(path, Path(), f"identical duplicate of {first.name}"))
                continue
            suffix = f" (disc {disc})" if disc else " (2)"
            dst = dst.with_name(f"{dst.stem}{suffix}{dst.suffix}")
            n = 3
            while dst in taken:
                dst = dst.with_name(f"{path.stem} ({n}){path.suffix}")
                n += 1
        plan.moves.append(Move(path, dst))
        taken[dst] = path


def _unify_artist_folders(albums: list[AlbumPlan]) -> None:
    # Some albums have the same artist but are formatted differently, we need to make sure they end up on the same folder.
    votes: dict[str, Counter[str]] = {}
    for a in albums:
        if a.dest_dir is not None:
            folder = a.dest_dir.parts[0]
            votes.setdefault(normalize(folder), Counter())[folder] += len(a.album.tracks)
    for a in albums:
        if a.dest_dir is None:
            continue
        folder, *rest = a.dest_dir.parts
        canonical = votes[normalize(folder)].most_common(1)[0][0]
        if canonical != folder:
            a.warnings.append(f"artist folder '{folder}' merged into '{canonical}'")
            old_dir = a.dest_dir
            a.dest_dir = Path(canonical, *rest)
            for move in a.moves:
                move.dst = a.dest_dir / move.dst.relative_to(old_dir)


def build_plan(
    grouping: Grouping,
    scan_root: Path,
    junk_files: list[Path],
    config: Config,
    library_root: Path | None = None,
    today: date | None = None,
) -> LibraryPlan:
    albums = [plan_album(album, config) for album in grouping.albums]
    _unify_artist_folders(albums)

    # Two source albums landing in the same folder (e.g. the same album downloaded twice).
    by_dest: dict[str, list[AlbumPlan]] = {}
    for a in albums:
        if a.dest_dir is not None:
            by_dest.setdefault(normalize(str(a.dest_dir)), []).append(a)
    for group in by_dest.values():
        if len(group) > 1:
            for a in group:
                others = [str(o.source.relative_to(scan_root)) for o in group if o is not a]
                a.issues.append(f"same destination as: {'; '.join(others)}")
                a.status = REVIEW

    if library_root is not None and library_root.is_dir():
        for a in albums:
            if a.dest_dir is not None and (library_root / a.dest_dir).exists():
                a.issues.append("destination already exists in library")
                a.status = REVIEW

    stamp = (today or date.today()).isoformat()
    junk = [Move(p, Path(stamp) / p.relative_to(scan_root), "junk") for p in junk_files]
    for a in albums:
        for move in a.junk:
            move.dst = Path(stamp) / move.src.relative_to(scan_root)
        junk.extend(a.junk)

    unassigned = [Move(p, p.relative_to(scan_root), "unassigned_files") for p in grouping.unassigned]
    return LibraryPlan(scan_root=scan_root, albums=albums, junk=junk, unassigned=unassigned)
