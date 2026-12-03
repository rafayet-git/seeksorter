"""Tag writing: pair local tracks with a release, write tags, re-read them."""

import copy
import json
import shutil
import subprocess
from pathlib import Path

import mutagen
import pytest
from mutagen.flac import FLAC

from seeksorter.cli import main
from seeksorter.group import group
from seeksorter.providers.musicbrainz import MusicBrainz, MusicBrainzError, parse_release
from seeksorter.scan import Track, read_track, scan
from seeksorter.tag import pair_tracks, write_album

FIXTURES = Path(__file__).parent / "fixtures"
DISCOVERY = json.loads((FIXTURES / "discovery_release.json").read_text(encoding="utf-8"))
for _t in DISCOVERY["media"][0]["tracks"]:
    _t["length"] = _t["recording"]["length"] = None
TITLES = [t["title"] for t in DISCOVERY["media"][0]["tracks"]]


class FakeMB:
    def __init__(self, releases, search=None, fail=False):
        self.releases = {r["id"]: r for r in releases}
        self.search = search
        self.fail = fail

    def __call__(self, url, user_agent):
        if self.fail:
            raise MusicBrainzError("down")
        if "/release/" in url:
            release = self.releases.get(url.split("/release/")[1].split("?")[0])
            return (200, json.dumps(release)) if release else (404, "{}")
        ids = self.search if self.search is not None else list(self.releases)
        return 200, json.dumps({"releases": [{"id": i} for i in ids]})


def client(tmp_path, fake):
    return MusicBrainz(tmp_path / "mb.db", "test", fetch=fake, min_interval=0, sleep=lambda s: None)


def use_fake(monkeypatch, fake):
    monkeypatch.setattr(
        "seeksorter.cli.MusicBrainz",
        lambda cache, agent: MusicBrainz(cache, agent, fetch=fake, min_interval=0, sleep=lambda s: None),
    )


def release_of(data=None):
    return parse_release(data or DISCOVERY)


def local(name, title, number=None, disc=None, **extra):
    tags = {"title": [title], "album": ["Discovery"], "albumartist": ["Daft Punk"], **extra}
    if number is not None:
        tags["tracknumber"] = [str(number)]
    if disc is not None:
        tags["discnumber"] = [str(disc)]
    return Track(Path(name), tags=tags)


def paired_title(tracks, release, index=0):
    link = pair_tracks(tracks, release)[id(tracks[index])]
    assert link is not None
    return link[1].title


def test_numbers_pair_a_well_tagged_album():
    tracks = [local(f"{i}.flac", title, i) for i, title in enumerate(TITLES, 1)]
    release = release_of()
    pairing = pair_tracks(tracks, release)
    assert paired_title(tracks, release, 0) == "One More Time"
    assert pairing[id(tracks[0])][1].position == 1
    assert pairing[id(tracks[0])][0].position == 1


def test_missing_numbers_pair_by_title():
    tracks = [local(f"{i}.flac", title) for i, title in enumerate(TITLES, 1)]
    assert paired_title(tracks, release_of(), 3) == "Harder, Better, Faster, Stronger"


def test_duplicate_numbers_pair_by_title():
    tracks = [local(f"{i}.flac", title, number=1) for i, title in enumerate(TITLES, 1)]
    assert paired_title(tracks, release_of(), 1) == "Aerodynamic"


def test_one_local_disc_picks_up_release_disc_numbers():
    first, second = TITLES[:2], TITLES[2:4]
    data = copy.deepcopy(DISCOVERY)
    data["media"] = [
        {"position": 1, "tracks": data["media"][0]["tracks"][:2]},
        {"position": 2, "tracks": [{**t, "position": i} for i, t in enumerate(data["media"][0]["tracks"][2:4], 1)]},
    ]
    tracks = [local(f"{i}.flac", title) for i, title in enumerate(first + second, 1)]
    pairing = pair_tracks(tracks, release_of(data))
    assert [pairing[id(t)][0].position for t in tracks] == [1, 1, 2, 2]
    assert [pairing[id(t)][1].position for t in tracks] == [1, 2, 1, 2]


def test_extra_track_is_left_unpaired():
    tracks = [local(f"{i}.flac", title, i) for i, title in enumerate(TITLES, 1)]
    tracks.append(local("15.flac", "Hidden Bonus", 15))
    pairing = pair_tracks(tracks, release_of())
    assert pairing[id(tracks[-1])] is None
    assert pairing[id(tracks[0])] is not None


def _run(tmp_path, *extra):
    return main([
        "run", str(tmp_path / "main"), "--library", str(tmp_path / "library"),
        "--db", str(tmp_path / "data" / "db"), "--mb-cache", str(tmp_path / "mb.db"), *extra,
    ])


def _album(tmp_path, make_track, titles=TITLES, **tags):
    root = tmp_path / "main" / "messy"
    for i, title in enumerate(titles, 1):
        make_track(root / f"{i:02d}.flac", tracknumber=str(i), title=title, artist="daft punk",
                   album="discovery (320kbps)", albumartist="daft punk", originaldate="1999", **tags)
    return root


def test_apply_rewrites_tags_then_moves_and_undo_keeps_them(tmp_path, make_track, monkeypatch):
    root = _album(tmp_path, make_track)
    use_fake(monkeypatch, FakeMB([DISCOVERY]))

    assert _run(tmp_path, "--apply") == 0

    lib = tmp_path / "library" / "Daft Punk" / "Albums" / "(2001) Discovery"
    moved = lib / "01 One More Time.flac"
    assert moved.is_file()
    track = read_track(moved)
    assert track.album == "Discovery"
    assert track.albumartist == "Daft Punk"
    assert track.artist == "Daft Punk"
    assert track.title == "One More Time"
    assert track.tracknumber == 1 and track.tag("tracktotal") == "14"
    assert track.discnumber == 1 and track.disctotal == 1
    assert track.tag("date") == "2001-02-26"
    assert track.tag("originaldate") is None  # it would hide the MusicBrainz date
    assert track.release_types == ("album",)
    assert track.mb_albumid == DISCOVERY["id"]
    assert track.tag("musicbrainz_releasegroupid") == DISCOVERY["release-group"]["id"]
    assert track.tag("musicbrainz_trackid") == DISCOVERY["media"][0]["tracks"][0]["recording"]["id"]
    assert not root.exists()

    assert main(["undo", "--db", str(tmp_path / "data" / "db")]) == 0
    restored = read_track(root / "01.flac")
    assert restored.album == "Discovery"  # paths come back, the new tags stay
    assert restored.title == "One More Time"


def test_dry_run_does_not_write_or_move(tmp_path, make_track, monkeypatch):
    root = _album(tmp_path, make_track)
    use_fake(monkeypatch, FakeMB([DISCOVERY]))
    assert _run(tmp_path) == 0
    assert read_track(root / "01.flac").album == "discovery (320kbps)"
    assert not (tmp_path / "library").exists()


def test_no_match_goes_to_review_without_new_tags(tmp_path, make_track, monkeypatch):
    root = _album(tmp_path, make_track)
    use_fake(monkeypatch, FakeMB([DISCOVERY], search=[]))
    assert _run(tmp_path, "--apply") == 0
    assert (tmp_path / "_review" / "messy" / "01.flac").is_file()
    assert read_track(tmp_path / "_review" / "messy" / "01.flac").album == "discovery (320kbps)"


def test_ambiguous_goes_to_review(tmp_path, make_track, monkeypatch):
    _album(tmp_path, make_track)
    other = copy.deepcopy(DISCOVERY)
    other["id"] = "other-release"
    other["release-group"]["id"] = "other-group"
    use_fake(monkeypatch, FakeMB([DISCOVERY, other]))
    assert _run(tmp_path, "--apply") == 0
    assert (tmp_path / "_review" / "messy" / "01.flac").is_file()
    assert not (tmp_path / "library").exists()


def test_api_error_leaves_the_album_in_place(tmp_path, make_track, monkeypatch):
    # Complete tags, so this would be moved if a failed lookup didn't hold it.
    root = _album(tmp_path, make_track, releasetype="album")
    use_fake(monkeypatch, FakeMB([DISCOVERY], fail=True))
    before = sorted(p.relative_to(tmp_path) for p in root.rglob("*.flac"))
    assert _run(tmp_path, "--apply") == 0
    assert sorted(p.relative_to(tmp_path) for p in (tmp_path / "main").rglob("*.flac")) == before


def test_tag_write_failure_sends_the_album_to_review(tmp_path, make_track, monkeypatch):
    _album(tmp_path, make_track)
    use_fake(monkeypatch, FakeMB([DISCOVERY]))

    def boom(path, tags, *, drop=()):
        raise OSError("disk full")

    monkeypatch.setattr("seeksorter.tag.write_track", boom)
    assert _run(tmp_path, "--apply") == 0
    assert (tmp_path / "_review" / "messy" / "01.flac").is_file()


def test_missing_track_numbers_are_filled_before_the_move(tmp_path, make_track, monkeypatch):
    root = tmp_path / "main" / "loose"
    for i, title in enumerate(TITLES, 1):
        make_track(root / f"{i:02d}.flac", title=title, album="Discovery", albumartist="Daft Punk", artist="Daft Punk")
    use_fake(monkeypatch, FakeMB([DISCOVERY]))
    assert _run(tmp_path, "--apply") == 0
    lib = tmp_path / "library" / "Daft Punk" / "Albums" / "(2001) Discovery"
    assert (lib / "04 Harder, Better, Faster, Stronger.flac").is_file()
    assert read_track(lib / "04 Harder, Better, Faster, Stronger.flac").tracknumber == 4


def test_stale_split_albumtype_is_replaced(tmp_path, make_track):
    # Some files store MUSICBRAINZ_ALBUMTYPE as one letter per value ("a","l","b","u","m").
    path = tmp_path / "1.flac"
    make_track(path, tracknumber="1", title="One More Time", album="x", albumartist="y", artist="z")
    audio = FLAC(path)
    audio["musicbrainz_albumtype"] = list("album")
    audio.save()
    data = copy.deepcopy(DISCOVERY)
    data["media"] = [{"position": 1, "tracks": data["media"][0]["tracks"][:1]}]
    result = write_album(group(scan(tmp_path)).albums[0], release_of(data))
    assert result.ok, result.failed
    assert read_track(path).release_types == ("album",)
    assert "musicbrainz_albumtype" not in {k.lower() for k, _ in FLAC(path).tags}


def test_embedded_art_is_kept(tmp_path, make_track):
    path = tmp_path / "d" / "1.flac"
    make_track(path, art=True, tracknumber="1", title="One More Time", album="x", albumartist="y", artist="z")
    before = FLAC(path).pictures[0].data
    album = group(scan(tmp_path)).albums[0]
    data = copy.deepcopy(DISCOVERY)
    data["media"][0]["tracks"] = data["media"][0]["tracks"][:1]
    result = write_album(album, release_of(data))
    assert result.ok
    assert FLAC(path).pictures[0].data == before
    assert read_track(path).has_art


@pytest.mark.parametrize("ext,codec", [
    ("flac", []),
    ("mp3", ["-c:a", "libmp3lame"]),
    ("m4a", ["-c:a", "aac"]),
    ("ogg", ["-c:a", "libvorbis"]),
    ("opus", ["-c:a", "libopus"]),
])
def test_tags_round_trip_every_format(tmp_path, silent, ext, codec):
    if ext not in silent:
        if shutil.which("ffmpeg") is None:
            pytest.skip("ffmpeg is needed")
        path = tmp_path / f"t.{ext}"
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
             "-t", "0.1", *codec, str(path)],
            check=True,
        )
    else:
        path = tmp_path / f"t.{ext}"
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(silent[ext], path)
    audio = mutagen.File(path, easy=True)
    if audio.tags is None:
        audio.add_tags()
    audio["title"] = "One More Time"
    audio["album"] = "Wrong"
    audio["artist"] = "Wrong"
    audio["albumartist"] = "Wrong"
    audio["tracknumber"] = "1"
    audio.save()

    data = copy.deepcopy(DISCOVERY)
    data["media"] = [{"position": 1, "tracks": data["media"][0]["tracks"][:1]}]
    data["release-group"]["secondary-types"] = ["Live"]
    album = group(scan(tmp_path)).albums[0]
    result = write_album(album, release_of(data))
    assert result.ok, result.failed
    track = read_track(path)
    assert (track.album, track.albumartist, track.artist, track.title) == (
        "Discovery", "Daft Punk", "Daft Punk", "One More Time")
    assert track.tracknumber == 1 and track.discnumber == 1 and track.disctotal == 1
    assert track.tag("date") == "2001-02-26"
    assert track.release_types == ("album", "live")
    assert track.mb_albumid == DISCOVERY["id"]
    assert track.tag("musicbrainz_releasegroupid") == DISCOVERY["release-group"]["id"]
    assert track.tag("musicbrainz_trackid")


def test_dry_run_plans_from_the_match_and_apply_agrees(tmp_path, make_track, monkeypatch, capsys):
    _album(tmp_path, make_track)  # tags say "discovery (320kbps)" / "daft punk", no release type
    use_fake(monkeypatch, FakeMB([DISCOVERY]))

    assert _run(tmp_path) == 0
    planned = "library/Daft Punk/Albums/(2001) Discovery"
    assert planned in capsys.readouterr().out

    assert _run(tmp_path, "--apply") == 0
    assert (tmp_path / planned).is_dir()
