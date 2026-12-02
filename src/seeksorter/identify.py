"""Match an album to a MusicBrainz release."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from statistics import mean

from .group import Album, normalize
from .providers.musicbrainz import Medium, MusicBrainz, MusicBrainzError, Release
from .scan import Track

MATCHED = "matched"
AMBIGUOUS = "ambiguous"  # candidates exist but none is clearly the right one
NO_MATCH = "no_match"
API_ERROR = "api_error"  # MusicBrainz unreachable: try again later, don't send to review

ACCEPT_SCORE = 0.90
ACCEPT_MARGIN = 0.05  # lead over the best release from a different release group
MIN_SCORE = 0.50  # below this the best candidate is not "ambiguous"
MAX_CANDIDATES = 5
DURATION_TOLERANCE = 3.0  # seconds
TIE_WINDOW = 0.02  # releases of one group this close to the best are interchangeable

WEIGHTS = {"title": 0.40, "count": 0.20, "duration": 0.15, "album": 0.15, "artist": 0.10}


@dataclass
class Candidate:
    release: Release
    score: float
    count_ok: bool  # every local disc has as many tracks as that disc on the release


@dataclass
class Match:
    status: str
    method: str = ""  # "mbid" (tracks already carry a release id) or "search"
    candidates: list[Candidate] = field(default_factory=list)  # best first
    chosen: Candidate | None = None
    reason: str = ""


def _similar(a: str, b: str) -> float:
    a, b = normalize(a), normalize(b)
    return SequenceMatcher(None, a, b).ratio() if a or b else 1.0


def _duration_similarity(local: float | None, remote: float | None) -> float | None:
    if local is None or remote is None:
        return None
    return max(0.0, 1.0 - max(0.0, abs(local - remote) - DURATION_TOLERANCE) / 7.0)


def _compare_disc(tracks: list[Track], medium: Medium) -> tuple[list[float], list[float], bool]:
    # Pair local tracks with a disc's tracks (track number or order)
    numbers = [t.tracknumber for t in tracks]
    by_number = all(n is not None for n in numbers) and len(set(numbers)) == len(numbers)
    remote = {t.position: t for t in medium.tracks}
    ordered = sorted(tracks, key=lambda t: (t.tracknumber or 0, t.path.name))
    titles: list[float] = []
    durations: list[float] = []
    for i, track in enumerate(ordered):
        if by_number:
            match = remote.get(track.tracknumber)
        else:
            match = medium.tracks[i] if i < len(medium.tracks) else None
        if match is None:
            titles.append(0.0)
            continue
        titles.append(_similar(track.title or "", match.title))
        d = _duration_similarity(track.duration, match.length)
        if d is not None:
            durations.append(d)
    return titles, durations, len(tracks) == len(medium.tracks)


def score_release(tracks: list[Track], title: str | None, artist: str | None, release: Release) -> Candidate:
    discs: dict[int, list[Track]] = defaultdict(list)
    for t in tracks:
        discs[t.discnumber or 1].append(t)
    untagged_single_disc = len(discs) == 1 and all(t.discnumber is None for t in tracks)

    title_sims: list[float] = []
    duration_sims: list[float] = []
    discs_ok = 0
    for number, local in discs.items():
        media = [m for m in release.media if m.position == number]
        if not media and untagged_single_disc:
            media = list(release.media)  # no disc info locally, so try every disc of the release
        best: tuple[tuple[bool, float], list[float], list[float], bool] | None = None
        for medium in media:
            titles, durations, ok = _compare_disc(local, medium)
            rank = (ok, mean(titles) if titles else 0.0)
            if best is None or rank > best[0]:
                best = (rank, titles, durations, ok)
        if best is None:  
            title_sims += [0.0] * len(local)
            continue
        title_sims += best[1]
        duration_sims += best[2]
        discs_ok += best[3]

    values = {
        "title": mean(title_sims) if title_sims else 0.0,
        "count": discs_ok / len(discs),
        "album": _similar(title or "", release.title),
        "artist": _similar(artist or "", release.artist),
    }
    if duration_sims:
        values["duration"] = mean(duration_sims)
    weights = {k: WEIGHTS[k] for k in values}
    score = sum(weights[k] * values[k] for k in values) / sum(weights.values())
    return Candidate(release, score, count_ok=discs_ok == len(discs))


def _most_common(values: list[str | None]) -> str | None:
    present = [v for v in values if v]
    return Counter(present).most_common(1)[0][0] if present else None


def _preference(c: Candidate) -> tuple:
    # Prefer official -> earliest -> lowest MBID
    return (c.release.status != "Official", c.release.date or "9999", c.release.id)


def decide(candidates: list[Candidate]) -> Match:
    if not candidates:
        return Match(NO_MATCH, "search", reason="MusicBrainz has no release matching this album")
    candidates = sorted(candidates, key=lambda c: -c.score)
    best = candidates[0]
    if best.score < MIN_SCORE:
        return Match(NO_MATCH, "search", candidates[:3], reason=f"best candidate scores only {best.score:.2f}")
    rivals = [c for c in candidates if c.release.group_id != best.release.group_id]
    if best.score < ACCEPT_SCORE:
        reason = f"best candidate scores {best.score:.2f} (needs {ACCEPT_SCORE:.2f})"
        if not best.count_ok:
            reason += ", track count differs"
        return Match(AMBIGUOUS, "search", candidates[:3], reason=reason)
    if rivals and best.score - rivals[0].score < ACCEPT_MARGIN:
        return Match(AMBIGUOUS, "search", candidates[:3],
                     reason=f"too close to another release ({best.score:.2f} vs {rivals[0].score:.2f})")
    same_group = [c for c in candidates
                  if c.release.group_id == best.release.group_id and c.score >= best.score - TIE_WINDOW]
    return Match(MATCHED, "search", candidates[:3], chosen=min(same_group, key=_preference))


def identify(album: Album, mb: MusicBrainz) -> Match:
    tracks = album.tracks
    title = _most_common([t.album for t in tracks])
    artist = _most_common([t.albumartist for t in tracks]) or _most_common([t.artist for t in tracks])

    mbids = {t.mb_albumid for t in tracks if t.mb_albumid}
    try:
        if len(mbids) == 1:  # already tagged
            release = mb.release(next(iter(mbids)))
            if release:
                candidate = score_release(tracks, title, artist, release)
                return Match(MATCHED, "mbid", [candidate], chosen=candidate)
        if not title:
            return Match(NO_MATCH, reason="no album tag to search with")

        ids = mb.search_releases(artist, title, len(tracks)) or mb.search_releases(artist, title)
        releases = [r for r in (mb.release(i) for i in ids[:MAX_CANDIDATES]) if r]
    except MusicBrainzError as exc:
        return Match(API_ERROR, reason=str(exc))
    return decide([score_release(tracks, title, artist, r) for r in releases])
