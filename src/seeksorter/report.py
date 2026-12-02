"""Print and export a LibraryPlan."""

from __future__ import annotations

import csv
import json
from collections import defaultdict
from pathlib import Path
from typing import TextIO

from .group import normalize
from .identify import AMBIGUOUS, API_ERROR, MATCHED, NO_MATCH
from .plan import NEEDS_LOOKUP, READY, REVIEW, AlbumPlan, LibraryPlan

_STATUS_HELP = {
    READY: "can be placed using existing tags",
    NEEDS_LOOKUP: "release type unknown, needs a MusicBrainz lookup",
    REVIEW: "needs a look before moving",
}


def _rel(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root)) or "."
    except ValueError:
        return str(path)


def _match_lines(a: AlbumPlan) -> list[str]:
    m = a.match
    if m is None:
        return []
    if m.chosen:
        r = m.chosen.release
        year = f" ({r.year})" if r.year else ""
        types = "/".join(r.release_types) or "unknown type"
        lines = [f"      MusicBrainz: matched {m.chosen.score:.2f} [{m.method}]  {r.artist} - {r.title}{year}, {types}"]
        if not m.chosen.count_ok:
            lines.append("      ! track count differs from the release")
        if m.chosen.extras:
            lines.append(f"      ! {m.chosen.extras} local track(s) not on the release")
        return lines
    lines = [f"      MusicBrainz: {m.status}" + (f" - {m.reason}" if m.reason else "")]
    for c in m.candidates:
        lines.append(f"        {c.score:.2f}  {c.release.artist} - {c.release.title}  {c.release.url}")
    return lines


def _label(a: AlbumPlan, root: Path) -> str:
    # Source folder and album tag
    src = _rel(a.source, root)
    if a.title and normalize(a.title) not in normalize(src.split("/")[-1]):
        return f"{src}  [{a.title}]"
    return src


def print_summary(
    plan: LibraryPlan,
    counts: dict[str, int],
    out: TextIO,
    verbose: bool = False,
    tree: bool = False,
    title: str = "seeksorter scan",
) -> None:
    root = plan.scan_root
    p = lambda *a: print(*a, file=out)  # noqa: E731

    p(title)
    p(f"Source: {root}")
    p(f"Files:  {counts['audio']} audio, {counts['lyrics']} lyrics, {counts['other']} other")
    p()
    p(f"Albums: {len(plan.albums)}")
    for status in (READY, NEEDS_LOOKUP, REVIEW):
        p(f"  {status:<13} {plan.count(status):>4}   {_STATUS_HELP[status]}")
    matches = [a.match.status for a in plan.albums if a.match]
    if matches:
        p("MusicBrainz: " + ", ".join(
            f"{matches.count(s)} {s}" for s in (MATCHED, AMBIGUOUS, NO_MATCH, API_ERROR) if matches.count(s)))
    p()

    for status, heading in ((REVIEW, "REVIEW"), (NEEDS_LOOKUP, "NEEDS LOOKUP"), (READY, "READY")):
        albums = [a for a in plan.albums if a.status == status]
        if not albums:
            continue
        p(f"-- {heading} ({len(albums)}) --")
        for a in albums:
            dest = str(a.dest_dir) if a.dest_dir else "?"
            p(f"  {_label(a, root)}")
            p(f"      -> library/{dest}" if a.dest_dir else "      -> (no destination)")
            for issue in a.issues:
                p(f"      ✗ {issue}")
            for line in _match_lines(a):
                p(line)
            if verbose:
                for warning in a.warnings:
                    p(f"      ! {warning}")
                for move in a.moves:
                    p(f"        {_rel(move.src, a.source)}  ->  {move.dst.name}")
                if a.dest_dir is None:
                    for track in a.album.tracks:
                        p(f"        {_rel(track.path, a.source)}")
        p()

    if plan.unassigned:
        p(f"-- UNASSIGNED FILES ({len(plan.unassigned)}) -> _review/ --" )
        for move in plan.unassigned:
            p(f"  {_rel(move.src, root)}")
        p()

    if tree:
        print_tree(plan, out)


def print_tree(plan: LibraryPlan, out: TextIO) -> None:
    # Library layout
    tree: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for a in plan.albums:
        if a.status != REVIEW and a.dest_dir is not None:
            artist, category, album = a.dest_dir.parts
            tree[artist][category].append(album)

    print("-- RESULTING LIBRARY (ready + needs lookup) --", file=out)
    print("library/", file=out)
    artists = sorted(tree, key=str.casefold)
    for i, artist in enumerate(artists):
        last_artist = i == len(artists) - 1
        print(f"{'└── ' if last_artist else '├── '}{artist}", file=out)
        pad = "    " if last_artist else "│   "
        categories = sorted(tree[artist])
        for j, category in enumerate(categories):
            last_category = j == len(categories) - 1
            print(f"{pad}{'└── ' if last_category else '├── '}{category}", file=out)
            pad2 = pad + ("    " if last_category else "│   ")
            albums = sorted(tree[artist][category])
            for k, album in enumerate(albums):
                print(f"{pad2}{'└── ' if k == len(albums) - 1 else '├── '}{album}", file=out)


def write_csv(plan: LibraryPlan, path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            ["status", "source", "destination", "album_artist", "album", "year", "category",
             "tracks", "issues", "warnings", "mb_status", "mb_score", "mb_release_id"]
        )
        for a in plan.albums:
            writer.writerow([
                a.status,
                _rel(a.source, plan.scan_root),
                str(a.dest_dir) if a.dest_dir else "",
                a.albumartist or "",
                a.title or "",
                a.year or "",
                a.category or "",
                len(a.album.tracks),
                " | ".join(a.issues),
                " | ".join(a.warnings),
                a.match.status if a.match else "",
                f"{a.match.chosen.score:.3f}" if a.match and a.match.chosen else "",
                a.match.chosen.release.id if a.match and a.match.chosen else "",
            ])


def _match_json(a: AlbumPlan):
    m = a.match
    if m is None:
        return None
    return {
        "status": m.status,
        "method": m.method,
        "reason": m.reason,
        "chosen": m.chosen.release.id if m.chosen else None,
        "candidates": [{"score": round(c.score, 3), "release": c.release.id, "title": c.release.title,
                        "artist": c.release.artist, "url": c.release.url} for c in m.candidates],
    }


def write_json(plan: LibraryPlan, path: Path) -> None:
    root = plan.scan_root

    def move(m):
        return {"src": _rel(m.src, root), "dst": str(m.dst), **({"note": m.note} if m.note else {})}

    data = {
        "scan_root": str(root),
        "albums": [
            {
                "status": a.status,
                "source": _rel(a.source, root),
                "destination": str(a.dest_dir) if a.dest_dir else None,
                "album_artist": a.albumartist,
                "album": a.title,
                "year": a.year,
                "category": a.category,
                "issues": a.issues,
                "warnings": a.warnings,
                "moves": [move(m) for m in a.moves],
                "musicbrainz": _match_json(a),
            }
            for a in plan.albums
        ],
        "unassigned": [move(m) for m in plan.unassigned],
    }
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
