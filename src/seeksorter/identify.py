"""Match an album to a MusicBrainz release."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from statistics import mean

from .group import Album, normalize
from .providers.musicbrainz import Medium, MusicBrainz, MusicBrainzError, Release, RTrack
from .scan import Track

MATCHED = "matched"
AMBIGUOUS = "ambiguous"  # candidates exist but none is clearly the right one
NO_MATCH = "no_match"
API_ERROR = "api_error"  # MusicBrainz unreachable: try again later, don't send to review

ACCEPT_SCORE = 0.90
ACCEPT_MARGIN = 0.05  # lead over the best release from a different release group
MIN_SCORE = 0.50  # below this the best candidate is not "ambiguous"
PARTIAL_SCORE = 0.75  # a short album (tracks missing from a disc) still scores about this well
MAX_CANDIDATES = 5
DURATION_TOLERANCE = 3.0  # seconds
TIE_WINDOW = 0.02  # releases of one group this close to the best are interchangeable
EXTRA_TRACK_FRACTION = 0.25  # local tracks beyond the release (hidden/bonus) tolerated, as a share of the release
EXTRA_TRACK_PENALTY = 0.01  # score lost per extra track (at most 5 of them count)

WEIGHTS = {"title": 0.40, "count": 0.20, "duration": 0.15, "album": 0.15, "artist": 0.10}


@dataclass
class Candidate:
    release: Release
    score: float
    count_ok: bool  # no local disc is missing tracks that the release has
    extras: int = 0  # local tracks the release doesn't have (hidden track, bonus tracks)


@dataclass
class Match:
    status: str
    method: str = ""  # "mbid" (tracks already carry a release id) or "search"
    candidates: list[Candidate] = field(default_factory=list)  # best first
    chosen: Candidate | None = None
    reason: str = ""


_QUOTES = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"'})
# "(feat. X)", "[with X & Y]", "(with X]": MusicBrainz keeps featured artists out of the track title
_FEATURING = re.compile(r"\s*[(\[]\s*(?:feat\.?|ft\.?|featuring|with)\b[^)\]]*[)\]]?", re.IGNORECASE)
_TRAILING_BRACKETS = re.compile(r"\s*[(\[][^)\]]*[)\]]\s*$")


def strip_featuring(title: str) -> str:
    return _FEATURING.sub("", title).strip() or title


def strip_edition(title: str) -> str:
    # Remove mentions of special/deluxe editions
    stripped = title
    while (shorter := _TRAILING_BRACKETS.sub("", stripped)) != stripped and shorter.strip():
        stripped = shorter
    return stripped.strip()


def _similar(a: str, b: str) -> float:
    a, b = normalize(a.translate(_QUOTES)), normalize(b.translate(_QUOTES))
    return SequenceMatcher(None, a, b).ratio() if a or b else 1.0


def _track_similar(a: str, b: str) -> float:
    return _similar(strip_featuring(a), strip_featuring(b))


def _duration_similarity(local: float | None, remote: float | None) -> float | None:
    if local is None or remote is None:
        return None
    return max(0.0, 1.0 - max(0.0, abs(local - remote) - DURATION_TOLERANCE) / 7.0)


def _compare_disc(
    tracks: list[Track], medium: Medium, by_order: bool = False
) -> tuple[list[float], list[float], bool, int]:
    """Pair local tracks with a disc's tracks (track number or order).

    Returns title similarities, duration similarities, whether no tracks are missing,
    and how many local tracks the release doesn't have. A few extra local tracks (a hidden
    track 0, bonus tracks after the last one) are fine as long as every release track is there.
    """
    numbers = [t.tracknumber for t in tracks]
    by_number = not by_order and all(n is not None for n in numbers) and len(set(numbers)) == len(numbers)
    remote = {t.position: t for t in medium.tracks}
    ordered = sorted(tracks, key=lambda t: (t.discnumber or 1, t.tracknumber or 0, t.path.name))
    titles: list[float] = []
    durations: list[float] = []
    unpaired = 0
    paired = 0
    for i, track in enumerate(ordered):
        if by_number:
            match = remote.get(track.tracknumber)
        else:
            match = medium.tracks[i] if i < len(medium.tracks) else None
        if match is None:
            unpaired += 1
            continue
        paired += 1
        titles.append(_track_similar(track.title or "", match.title))
        d = _duration_similarity(track.duration, match.length)
        if d is not None:
            durations.append(d)

    complete = paired == len(medium.tracks)  # every release track has a local counterpart
    allowed = max(1, round(EXTRA_TRACK_FRACTION * len(medium.tracks)))
    if complete and unpaired <= allowed:
        return titles, durations, True, unpaired
    return titles + [0.0] * unpaired, durations, len(tracks) == len(medium.tracks), 0


def _per_disc(discs: dict[int, list[Track]], release: Release, untagged_single_disc: bool):
    # Compare discs one by one
    title_sims: list[float] = []
    duration_sims: list[float] = []
    discs_ok = 0
    extras = 0
    for number, local in discs.items():
        media = [m for m in release.media if m.position == number]
        if not media and untagged_single_disc:
            media = list(release.media)  # no disc info locally, so try every disc of the release
        best = None
        for medium in media:
            titles, durations, ok, extra = _compare_disc(local, medium)
            rank = (ok, mean(titles) if titles else 0.0)
            if best is None or rank > best[0]:
                best = (rank, titles, durations, ok, extra)
        if best is None:  # the release has no such disc
            title_sims += [0.0] * len(local)
            continue
        title_sims += best[1]
        duration_sims += best[2]
        discs_ok += best[3]
        extras += best[4]
    return title_sims, duration_sims, discs_ok / len(discs), extras


def _one_disc(tracks: list[Track], release: Release):
    # All local discs joined in order and compared with one disc of the release
    # (3 local discs of 6 tracks vs. a release with a single disc of 18)
    best = None
    for medium in release.media:
        titles, durations, ok, extras = _compare_disc(tracks, medium, by_order=True)
        rank = (ok, mean(titles) if titles else 0.0)
        if best is None or rank > best[0]:
            best = (rank, titles, durations, ok, extras)
    if best is None:
        return None
    return best[1], best[2], 1.0 if best[3] else 0.0, best[4]


def _flat_release(tracks: list[Track], release: Release):
    # All discs of the release joined in order and compared with all local tracks as one sequence
    # (one untagged local disc of 26 tracks vs. a release with discs of 15 + 4 + 7)
    joined = [t for m in sorted(release.media, key=lambda m: m.position) for t in m.tracks]
    medium = Medium(1, tuple(RTrack(i, t.title, t.length, t.artist, t.id) for i, t in enumerate(joined, 1)))
    titles, durations, ok, extras = _compare_disc(tracks, medium, by_order=True)
    return titles, durations, 1.0 if ok else 0.0, extras


def _score(values_in, title: str | None, artist: str | None, release: Release) -> float:
    title_sims, duration_sims, count, _extras = values_in
    values = {
        "title": mean(title_sims) if title_sims else 0.0,
        "count": count,
        "album": max(_similar(title or "", release.title), _similar(strip_edition(title or ""), release.title)),
        "artist": _similar(artist or "", release.artist),
    }
    if duration_sims:
        values["duration"] = mean(duration_sims)
    weights = {k: WEIGHTS[k] for k in values}
    return sum(weights[k] * values[k] for k in values) / sum(weights.values())


def score_release(tracks: list[Track], title: str | None, artist: str | None, release: Release) -> Candidate:
    discs: dict[int, list[Track]] = defaultdict(list)
    for t in tracks:
        discs[t.discnumber or 1].append(t)
    untagged_single_disc = len(discs) == 1 and all(t.discnumber is None for t in tracks)

    options = [_per_disc(discs, release, untagged_single_disc)]
    if len(discs) > 1:
        joined = _one_disc(tracks, release)
        if joined:
            options.append(joined)
    if len(release.media) > 1:
        options.append(_flat_release(tracks, release))
    scored = [
        (_score(o, title, artist, release) - EXTRA_TRACK_PENALTY * min(o[3], 5), o[2] == 1.0, o[3]) for o in options
    ]
    score, count_ok, extras = max(scored)
    return Candidate(release, score, count_ok=count_ok, extras=extras)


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


def _interleave(lists: list[list[str]]) -> list[str]:
    # Best results of every search first, without duplicates
    seen: list[str] = []
    for rank in range(max((len(x) for x in lists), default=0)):
        for ids in lists:
            if rank < len(ids) and ids[rank] not in seen:
                seen.append(ids[rank])
    return seen


def missing_within_disc(match: Match) -> bool:
    # A disc that is present is short of the release: wait for the rest. (only used on serve)
    candidate = match.chosen if match.chosen is not None else (match.candidates[0] if match.candidates else None)
    return (
        match.status in (MATCHED, AMBIGUOUS)
        and candidate is not None
        and not candidate.count_ok
        and candidate.score >= PARTIAL_SCORE
    )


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
                if candidate.score > MIN_SCORE:  # a stale or wrong id falls through to a search
                    return Match(MATCHED, "mbid", [candidate], chosen=candidate)
        if not title:
            return Match(NO_MATCH, reason="no album tag to search with")

        searches = [mb.search_releases(artist, title, len(tracks)), mb.search_releases(artist, title)]
        plain = strip_edition(title)
        if not any(searches) and plain != title:  # "Album (Deluxe)" is often just "Album" on MusicBrainz
            searches += [mb.search_releases(artist, plain, len(tracks)), mb.search_releases(artist, plain)]
        ids = _interleave(searches)[:MAX_CANDIDATES]
        releases = [r for r in (mb.release(i) for i in ids) if r]
    except MusicBrainzError as exc:
        return Match(API_ERROR, reason=str(exc))
    return decide([score_release(tracks, title, artist, r) for r in releases])
