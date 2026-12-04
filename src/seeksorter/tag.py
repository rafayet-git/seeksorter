"""Write MusicBrainz tags and cover art onto an album and check that they read back."""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass, field
from pathlib import Path

import mutagen
from mutagen.easymp4 import EasyMP4Tags
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover

from .config import UNTAGGABLE_EXTS
from .group import Album
from .identify import _track_similar
from .providers.coverart import CoverArt
from .providers.musicbrainz import Medium, Release, RTrack
from .scan import Track, read_track

# Track numbers are only trusted when the titles agree. Otherwise pair by title.
_NUMBER_MIN_SIM = 0.5
_NUMBER_MEAN_SIM = 0.8
_TITLE_MIN_SIM = 0.8

# These formats store the total in the number itself ("1/14") and have no freeform keys.
_PACKED = {".mp3", ".m4a", ".mp4", ".aac"}
_MP4 = {".m4a", ".mp4", ".aac"}

if "musicbrainz_releasegroupid" not in EasyMP4Tags.Get:
    EasyMP4Tags.RegisterFreeformKey("musicbrainz_releasegroupid", "MusicBrainz Release Group Id")

Pair = tuple[Medium, RTrack] | None


@dataclass
class TagResult:
    written: int = 0  # files whose tags read back correctly
    failed: list[tuple[Path, str]] = field(default_factory=list)
    unpaired: int = 0  # local tracks the release doesn't have

    @property
    def ok(self) -> bool:
        return not self.failed


def _album_tags(release: Release) -> dict[str, list[str]]:
    tags = {
        "album": [release.title],
        "albumartist": [release.artist],
        "musicbrainz_albumid": [release.id],
        "musicbrainz_releasegroupid": [release.group_id],
    }
    if release.date:
        tags["date"] = [release.date]
    if release.release_types:
        tags["releasetype"] = list(release.release_types)
    return tags


def _track_tags(release: Release, medium: Medium, rtrack: RTrack) -> dict[str, list[str]]:
    tags = _album_tags(release)
    tags["artist"] = [rtrack.artist or release.artist]
    tags["title"] = [rtrack.title]
    tags["tracknumber"] = [str(rtrack.position)]
    tags["tracktotal"] = [str(len(medium.tracks))]
    tags["discnumber"] = [str(medium.position)]
    tags["disctotal"] = [str(len(release.media))]
    if rtrack.id:
        tags["musicbrainz_trackid"] = [rtrack.id]
    return tags


def _quality(pairing: dict[int, Pair], tracks: list[Track]) -> tuple[int, float]:
    sims = []
    seen: set[tuple[int, int]] = set()
    for track in tracks:
        link = pairing.get(id(track))
        if not link:
            continue
        medium, rtrack = link
        seen.add((medium.position, rtrack.position))
        sims.append(_track_similar(track.title or "", rtrack.title))
    if not sims:
        return (0, 0.0)
    return (len(seen), sum(sims) / len(sims))


def _pair_by_number(tracks: list[Track], release: Release) -> dict[int, Pair] | None:
    # Disc and track numbers, but only when every present disc is complete and the titles agree.
    if not tracks:
        return {}
    if all(t.discnumber is None for t in tracks):
        if len(release.media) != 1:
            return None  # one untagged disc may actually be several release discs
        medium = release.media[0]
        grouped = {medium.position: list(tracks)}
        media_for = {medium.position: medium}
    elif any(t.discnumber is None for t in tracks):
        return None
    else:
        grouped = {}
        for track in tracks:
            grouped.setdefault(track.discnumber, []).append(track)
        media_for = {}
        for number in grouped:
            found = [m for m in release.media if m.position == number]
            if len(found) != 1:
                return None
            media_for[number] = found[0]

    pairing: dict[int, Pair] = {}
    sims: list[float] = []
    for number, local in grouped.items():
        medium = media_for[number]
        remote = {rt.position: rt for rt in medium.tracks}
        nums = [t.tracknumber for t in local]
        if any(n is None for n in nums) or len(set(nums)) != len(nums):
            return None
        paired: set[int] = set()
        for track in local:
            hit = remote.get(track.tracknumber)
            if hit is None:
                pairing[id(track)] = None  # hidden/bonus track
            else:
                pairing[id(track)] = (medium, hit)
                paired.add(track.tracknumber)
                sims.append(_track_similar(track.title or "", hit.title))
        if paired != set(remote):  # a gap means the numbers don't describe this disc
            return None
    if not sims or min(sims) < _NUMBER_MIN_SIM or (sum(sims) / len(sims)) < _NUMBER_MEAN_SIM:
        return None
    return pairing


def _assign(local: list[Track], remotes: list[tuple[Medium, RTrack]]) -> dict[int, Pair]:
    scored = [
        (_track_similar(track.title or "", rtrack.title), id(track), medium, rtrack)
        for track in local
        for medium, rtrack in remotes
    ]
    scored.sort(key=lambda row: -row[0])
    pairing: dict[int, Pair] = {id(track): None for track in local}
    used_tracks: set[int] = set()
    used_remote: set[tuple[int, int]] = set()
    for score, track_id, medium, rtrack in scored:
        if score < _TITLE_MIN_SIM:
            break
        remote_id = (medium.position, rtrack.position)
        if track_id in used_tracks or remote_id in used_remote:
            continue
        pairing[track_id] = (medium, rtrack)
        used_tracks.add(track_id)
        used_remote.add(remote_id)
    return pairing


def _pair_by_title(tracks: list[Track], release: Release) -> dict[int, Pair]:
    remotes = [(medium, rtrack) for medium in release.media for rtrack in medium.tracks]
    return _assign(tracks, remotes)


def _pair_by_title_per_disc(tracks: list[Track], release: Release) -> dict[int, Pair] | None:
    if not tracks or any(t.discnumber is None for t in tracks):
        return None
    grouped: dict[int, list[Track]] = {}
    for track in tracks:
        grouped.setdefault(track.discnumber, []).append(track)
    media = {m.position: m for m in release.media}
    if any(number not in media for number in grouped):
        return None
    pairing: dict[int, Pair] = {}
    for number, local in grouped.items():
        medium = media[number]
        pairing.update(_assign(local, [(medium, rtrack) for rtrack in medium.tracks]))
    return pairing


def pair_tracks(tracks: list[Track], release: Release) -> dict[int, Pair]:
    """Local track id() -> release track. None means the release has no such track.

    Numbers are used when they line up. Missing or disagreeing numbers fall back to titles.
    """
    options = []
    numbered = _pair_by_number(tracks, release)
    if numbered is not None:
        options.append(numbered)
    per_disc = _pair_by_title_per_disc(tracks, release)
    if per_disc is not None:
        options.append(per_disc)
    options.append(_pair_by_title(tracks, release))
    best = max(range(len(options)), key=lambda i: (_quality(options[i], tracks), -i))
    return options[best]


def _for_format(path: Path, tags: dict[str, list[str]]) -> dict[str, list[str]]:
    # Where each format actually keeps these values, so a re-read can see them.
    ext = path.suffix.lower()
    out = {key: list(values) for key, values in tags.items()}
    if ext not in _PACKED:
        return out
    if "releasetype" in out:
        types = out.pop("releasetype")
        out["musicbrainz_albumtype"] = ["; ".join(types)] if ext in _MP4 else types
    total = out.pop("tracktotal", [""])[0]
    if total and out.get("tracknumber"):
        out["tracknumber"] = [f"{out['tracknumber'][0]}/{total}"]
    dtotal = out.pop("disctotal", [""])[0]
    if dtotal and out.get("discnumber"):
        out["discnumber"] = [f"{out['discnumber'][0]}/{dtotal}"]
    return out


def _drop(audio, *keys: str) -> None:
    for key in keys:
        try:
            del audio[key]
        except (KeyError, ValueError):
            pass


def write_track(path: Path, tags: dict[str, list[str]], *, drop: tuple[str, ...] = ()) -> None:
    audio = mutagen.File(path, easy=True)
    if audio is None:
        raise OSError(f"unrecognized audio format: {path.name}")
    if audio.tags is None:
        audio.add_tags()
    stored = _for_format(path, tags)
    # Drop the other spelling
    aliases = ["release type"]
    if "releasetype" in stored:
        aliases.append("musicbrainz_albumtype")
    if "musicbrainz_albumtype" in stored:
        aliases.append("releasetype")
    # originaldate would hide the MusicBrainz date: the reader prefers it over date.
    _drop(audio, "originaldate", "originalyear", *drop, *aliases)
    for key, values in stored.items():
        audio[key] = values
    audio.save()


def _types(values: list[str]) -> tuple[str, ...]:
    found: list[str] = []
    for value in values:
        for part in re.split(r"[;,/]", value):
            part = part.strip().lower()
            if part and part not in found:
                found.append(part)
    return tuple(found)


def _seen_total(track: Track) -> str | None:
    direct = track.tag("tracktotal", "totaltracks")
    if direct and direct.strip().isdigit():
        return str(int(direct))
    numbered = track.tag("tracknumber") or ""
    if "/" in numbered:
        total = numbered.split("/", 1)[1].strip()
        if total.isdigit():
            return str(int(total))
    return None


def _stuck(track: Track, expected: dict[str, list[str]]) -> bool:
    if track.error:
        return False
    checks = {
        "album": track.album,
        "albumartist": track.albumartist,
        "artist": track.artist,
        "title": track.title,
        "date": track.tag("date"),
        "musicbrainz_albumid": track.mb_albumid,
        "musicbrainz_releasegroupid": track.tag("musicbrainz_releasegroupid"),
        "musicbrainz_trackid": track.tag("musicbrainz_trackid"),
    }
    for key, got in checks.items():
        if key in expected and got != expected[key][0]:
            return False
    if "tracknumber" in expected and track.tracknumber != int(expected["tracknumber"][0]):
        return False
    if "discnumber" in expected and track.discnumber != int(expected["discnumber"][0]):
        return False
    if "disctotal" in expected and track.disctotal != int(expected["disctotal"][0]):
        return False
    if "tracktotal" in expected and _seen_total(track) != expected["tracktotal"][0]:
        return False
    if "releasetype" in expected and track.release_types != _types(expected["releasetype"]):
        return False
    if "musicbrainz_trackid" not in expected and track.tag("musicbrainz_trackid"):
        return False  # an extra track must not keep a stale track id
    return True


def _refresh(track: Track, fresh: Track) -> None:
    track.tags = fresh.tags
    track.has_art = fresh.has_art
    track.duration = fresh.duration
    track.error = fresh.error


def embed_cover(path: Path, data: bytes, mime: str) -> None:
    """Add a front cover. A file that already has art is left untouched.

    PNG, JPEG, and WebP are embedded. M4A only stores PNG or JPEG.
    """
    ext = path.suffix.lower()
    if mime not in {"image/jpeg", "image/png", "image/webp"}:
        return
    if ext in {".m4a", ".mp4"} and mime == "image/webp":
        return
    if ext == ".flac":
        audio = FLAC(path)
        if audio.pictures:
            return
        pic = Picture()
        pic.data, pic.type, pic.mime = data, 3, mime
        audio.add_picture(pic)
        audio.save()
        return
    if ext == ".mp3":
        audio = MP3(path)
        if audio.tags is None:
            audio.add_tags()
        if any(str(k).startswith("APIC") for k in audio.tags.keys()):
            return
        audio.tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=data))
        audio.save()
        return
    if ext in {".m4a", ".mp4"}:
        audio = MP4(path)
        if audio.tags is None:
            audio.add_tags()
        if audio.tags.get("covr"):
            return
        fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
        audio.tags["covr"] = [MP4Cover(data, imageformat=fmt)]
        audio.save()
        return
    if ext in {".ogg", ".oga", ".opus"}:
        audio = mutagen.File(path)
        if audio is None or audio.tags is None:
            return
        if "metadata_block_picture" in audio.tags:
            return
        pic = Picture()
        pic.data, pic.type, pic.mime = data, 3, mime
        audio.tags["metadata_block_picture"] = [base64.b64encode(pic.write()).decode("ascii")]
        audio.save()


def _fill_art(album: Album, release: Release, covers: CoverArt | None) -> None:
    if covers is None or not any(not t.has_art for t in album.tracks):
        return
    try:
        found = covers.find(release, album.others, album.root)
    except Exception:
        return  # no cover just means the album is sorted without one
    if not found:
        return
    data, mime = found
    for track in album.tracks:
        if track.has_art:
            continue
        try:
            embed_cover(track.path, data, mime)
        except Exception:
            continue
        track.has_art = read_track(track.path).has_art


def write_album(album: Album, release: Release, covers: CoverArt | None = None, *, embed: bool = True) -> TagResult:
    """Write the release onto the album. A failure leaves earlier files as they were written."""
    if any(t.ext in UNTAGGABLE_EXTS for t in album.tracks):
        bad = [t.path for t in album.tracks if t.ext in UNTAGGABLE_EXTS]
        return TagResult(failed=[(path, "untaggable format") for path in bad])

    pairing = pair_tracks(album.tracks, release)
    if album.tracks and not any(pairing.get(id(t)) for t in album.tracks):
        return TagResult(failed=[(t.path, "could not pair with the release") for t in album.tracks])

    result = TagResult()
    for track in album.tracks:
        link = pairing.get(id(track))
        drop: tuple[str, ...] = ()
        if link is None:
            tags = _album_tags(release)
            drop = ("musicbrainz_trackid",)
            result.unpaired += 1
        else:
            tags = _track_tags(release, *link)
            if "musicbrainz_trackid" not in tags:
                drop = ("musicbrainz_trackid",)
        try:
            write_track(track.path, tags, drop=drop)
            fresh = read_track(track.path)
            if not _stuck(fresh, tags):
                result.failed.append((track.path, "re-read tags do not match"))
                continue
            _refresh(track, fresh)
            result.written += 1
        except Exception as exc:
            result.failed.append((track.path, str(exc)))
    if result.ok and embed:
        _fill_art(album, release, covers)
    return result
