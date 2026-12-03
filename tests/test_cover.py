"""Cover art: keep what is embedded, otherwise folder image, then CAA, Deezer, iTunes."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from mutagen.flac import FLAC

from seeksorter.cli import main
from seeksorter.group import group
from seeksorter.providers.coverart import CoverArt
from seeksorter.providers.musicbrainz import MusicBrainz, Release, Medium, RTrack
from seeksorter.scan import read_track, scan
from seeksorter.tag import embed_cover, write_album

JPEG = b"\xff\xd8\xff" + b"\x00" * 16 + b"jpeg-from-the-web"
OTHER = b"\xff\xd8\xff" + b"\x00" * 16 + b"jpeg-from-deezer"
FOLDER = b"\xff\xd8\xff" + b"\x00" * 16 + b"jpeg-already-in-the-folder"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16 + b"png-cover"
WEBP = b"RIFF" + b"\x00\x00\x00\x00" + b"WEBP" + b"\x00" * 16 + b"webp-cover"
GIF = b"GIF89a" + b"\x00" * 16 + b"gif-cover"

RELEASE = Release(
    id="rel", title="Discovery", artist="Daft Punk", date="2001-02-26", country="FR",
    status="Official", group_id="grp", release_types=("album",),
    media=(Medium(1, (RTrack(1, "One More Time", None, "Daft Punk", "rec"),)),),
)

CAA = {
    "images": [
        {"front": False, "types": ["Back"], "image": "https://images.example/back.jpg"},
        {"front": True, "types": ["Front"], "thumbnails": {"large": "https://images.example/front-500.jpg",
                                                            "1200": "https://images.example/front-1200.jpg"},
         "image": "https://images.example/front.jpg"},
    ]
}


def art(tmp_path, fetch) -> CoverArt:
    return CoverArt(tmp_path / "cover.db", "seeksorter/test", fetch=fetch, min_interval=0, sleep=lambda s: None)


def release_json():
    return {
        "id": "rel", "title": "Discovery", "date": "2001-02-26", "status": "Official",
        "artist-credit": [{"name": "Daft Punk"}],
        "release-group": {"id": "grp", "primary-type": "Album", "secondary-types": []},
        "media": [{"position": 1, "tracks": [
            {"position": 1, "title": "One More Time", "id": "rec", "length": None, "recording": {}}
        ]}],
    }


class Routes:
    def __init__(self, routes):
        self.routes = routes  # first matching substring wins
        self.urls: list[str] = []
        self.agents: list[str] = []

    def __call__(self, url, agent):
        self.urls.append(url)
        self.agents.append(agent)
        for key, response in self.routes:
            if key in url:
                body, status, ctype = response
                return status, body, ctype
        return 404, b"", ""


def caa_then(extra=()):
    body = json.dumps(CAA).encode()
    return Routes([
        ("coverartarchive.org/release-group/", (b"", 404, "")),
        ("coverartarchive.org/release/", (body, 200, "application/json")),
        ("front-1200", (JPEG, 200, "image/jpeg")),
        *extra,
    ])


def test_folder_image_is_used_and_the_network_is_not(tmp_path, make_track):
    path = tmp_path / "1.flac"
    make_track(path, tracknumber="1", title="One More Time", album="Discovery", albumartist="Daft Punk", artist="Daft Punk")
    (tmp_path / "back.jpg").write_bytes(OTHER)
    (tmp_path / "cover.jpg").write_bytes(FOLDER)
    (tmp_path / "scans").mkdir()
    (tmp_path / "scans" / "cover.jpg").write_bytes(OTHER)  # a nested file loses to the one in the album folder
    fetch = caa_then()
    result = write_album(group(scan(tmp_path)).albums[0], RELEASE, art(tmp_path, fetch))
    assert result.ok
    assert FLAC(path).pictures[0].data == FOLDER
    assert fetch.urls == []


def test_back_booklet_inlay_and_spine_are_not_used(tmp_path, make_track):
    path = tmp_path / "1.flac"
    make_track(path, tracknumber="1", title="One More Time", album="Discovery", albumartist="Daft Punk", artist="Daft Punk")
    (tmp_path / "back.jpg").write_bytes(OTHER)
    (tmp_path / "booklet.png").write_bytes(PNG)
    (tmp_path / "inlay.webp").write_bytes(WEBP)
    (tmp_path / "spine.jpg").write_bytes(FOLDER)
    fetch = caa_then()
    assert write_album(group(scan(tmp_path)).albums[0], RELEASE, art(tmp_path, fetch)).ok
    assert FLAC(path).pictures[0].data == JPEG
    assert any("front-1200" in url for url in fetch.urls)


def test_folder_prefers_png_then_jpeg_then_webp(tmp_path, make_track):
    path = tmp_path / "1.flac"
    make_track(path, tracknumber="1", title="One More Time", album="Discovery", albumartist="Daft Punk", artist="Daft Punk")
    (tmp_path / "cover.webp").write_bytes(WEBP)
    (tmp_path / "cover.jpg").write_bytes(FOLDER)
    (tmp_path / "cover.png").write_bytes(PNG)
    (tmp_path / "cover.gif").write_bytes(GIF)
    album = group(scan(tmp_path)).albums[0]
    assert write_album(album, RELEASE, art(tmp_path, caa_then())).ok
    assert FLAC(path).pictures[0].data == PNG

    (tmp_path / "cover.png").unlink()
    bare = tmp_path / "2.flac"
    make_track(bare, tracknumber="2", title="Bonus", album="Discovery", albumartist="Daft Punk", artist="Daft Punk")
    assert write_album(group(scan(tmp_path)).albums[0], RELEASE, art(tmp_path, caa_then())).ok
    assert FLAC(bare).pictures[0].data == FOLDER

    (tmp_path / "cover.jpg").unlink()
    third = tmp_path / "3.flac"
    make_track(third, tracknumber="3", title="Extra", album="Discovery", albumartist="Daft Punk", artist="Daft Punk")
    assert write_album(group(scan(tmp_path)).albums[0], RELEASE, art(tmp_path, caa_then())).ok
    assert FLAC(third).pictures[0].data == WEBP
    assert FLAC(third).pictures[0].mime == "image/webp"


def test_caa_prefers_png_and_skips_gif(tmp_path):
    body = json.dumps({"images": [
        {"front": True, "types": ["Front"], "image": "https://images.example/front.gif",
         "thumbnails": {"1200": "https://images.example/gif-1200.jpg"}},
        {"front": True, "types": ["Front"], "image": "https://images.example/front.png",
         "thumbnails": {"1200": "https://images.example/front-1200.jpg"}},
    ]}).encode()
    fetch = Routes([
        ("coverartarchive.org/release/", (body, 200, "application/json")),
        ("front.png", (PNG, 200, "image/png")),
        ("front-1200", (JPEG, 200, "image/jpeg")),
        ("gif-1200", (OTHER, 200, "image/jpeg")),
    ])
    assert art(tmp_path, fetch).find(RELEASE, []) == (PNG, "image/png")
    assert not any(url.endswith("front.gif") or "1200" in url for url in fetch.urls)


def test_caa_uses_webp_when_that_is_all_there_is(tmp_path):
    body = json.dumps({"images": [
        {"front": True, "types": ["Front"], "image": "https://images.example/front.webp"},
    ]}).encode()
    fetch = Routes([
        ("coverartarchive.org/release/", (body, 200, "application/json")),
        ("front.webp", (WEBP, 200, "image/webp")),
    ])
    assert art(tmp_path, fetch).find(RELEASE, []) == (WEBP, "image/webp")


def test_gif_is_not_embedded_and_webp_is(tmp_path, make_track):
    path = tmp_path / "1.flac"
    make_track(path, tracknumber="1", title="One More Time")
    embed_cover(path, GIF, "image/gif")
    assert not read_track(path).has_art
    embed_cover(path, WEBP, "image/webp")
    picture = FLAC(path).pictures[0]
    assert picture.data == WEBP
    assert picture.mime == "image/webp"
    m4a = tmp_path / "1.m4a"
    make_track(m4a, tracknumber="1", title="One More Time")
    embed_cover(m4a, WEBP, "image/webp")
    assert not read_track(m4a).has_art


def test_existing_art_is_not_replaced_or_looked_up(tmp_path, make_track):
    path = tmp_path / "1.flac"
    make_track(path, art=True, tracknumber="1", title="One More Time", album="Discovery", albumartist="Daft Punk", artist="Daft Punk")
    before = FLAC(path).pictures[0].data
    fetch = caa_then()
    result = write_album(group(scan(tmp_path)).albums[0], RELEASE, art(tmp_path, fetch))
    assert result.ok
    assert FLAC(path).pictures[0].data == before
    assert fetch.urls == []


def test_track_with_art_keeps_it_and_the_other_is_filled(tmp_path, make_track):
    keep = tmp_path / "1.flac"
    bare = tmp_path / "2.flac"
    tags = dict(album="Discovery", albumartist="Daft Punk", artist="Daft Punk")
    make_track(keep, art=True, tracknumber="1", title="One More Time", **tags)
    make_track(bare, tracknumber="2", title="Bonus", **tags)
    before = FLAC(keep).pictures[0].data
    fetch = caa_then()
    assert write_album(group(scan(tmp_path)).albums[0], RELEASE, art(tmp_path, fetch)).ok
    assert FLAC(keep).pictures[0].data == before
    assert FLAC(bare).pictures[0].data == JPEG
    assert "front-1200" in fetch.urls[-1]
    assert not any("release-group" in url for url in fetch.urls)


def test_caa_miss_falls_through_to_deezer(tmp_path, make_track):
    path = tmp_path / "1.flac"
    make_track(path, tracknumber="1", title="One More Time", album="Discovery", albumartist="Daft Punk", artist="Daft Punk")
    deezer = {
        "data": [
            {"title": "Homework", "nb_tracks": 1, "artist": {"name": "Daft Punk"}, "cover_xl": "https://images.example/wrong.jpg"},
            {"title": "Discovery", "nb_tracks": 1, "artist": {"name": "Daft Punk"}, "cover_xl": "https://images.example/deezer.jpg"},
        ]
    }
    fetch = Routes([
        ("coverartarchive.org/", (b"", 404, "")),
        ("api.deezer.com/", (json.dumps(deezer).encode(), 200, "application/json")),
        ("deezer.jpg", (OTHER, 200, "image/jpeg")),
        ("wrong.jpg", (JPEG, 200, "image/jpeg")),
    ])
    assert write_album(group(scan(tmp_path)).albums[0], RELEASE, art(tmp_path, fetch)).ok
    assert FLAC(path).pictures[0].data == OTHER
    assert not any("wrong.jpg" in url for url in fetch.urls)


def test_deezer_blank_cover_falls_through_to_itunes(tmp_path, make_track):
    path = tmp_path / "1.flac"
    make_track(path, tracknumber="1", title="One More Time", album="Discovery", albumartist="Daft Punk", artist="Daft Punk")
    blank = "https://cdn.example/d41d8cd98f00b204e9800998ecf8427e/1000x1000.jpg"
    deezer = {"data": [{"title": "Discovery", "nb_tracks": 1, "artist": {"name": "Daft Punk"}, "cover_xl": blank}]}
    itunes = {"results": [{
        "collectionName": "Discovery", "artistName": "Daft Punk", "trackCount": 1,
        "artworkUrl100": "https://images.example/100x100bb.jpg",
    }]}
    fetch = Routes([
        ("coverartarchive.org/", (b"", 404, "")),
        ("api.deezer.com/", (json.dumps(deezer).encode(), 200, "application/json")),
        ("itunes.apple.com/", (json.dumps(itunes).encode(), 200, "application/json")),
        ("600x600bb", (JPEG, 200, "image/jpeg")),
    ])
    assert write_album(group(scan(tmp_path)).albums[0], RELEASE, art(tmp_path, fetch)).ok
    assert FLAC(path).pictures[0].data == JPEG
    assert any("600x600bb.jpg" in url for url in fetch.urls)
    assert fetch.agents == ["seeksorter/test"] * len(fetch.urls)


def test_no_cover_anywhere_still_sorts(tmp_path, make_track):
    path = tmp_path / "1.flac"
    make_track(path, tracknumber="1", title="One More Time", album="Discovery", albumartist="Daft Punk", artist="Daft Punk")
    fetch = Routes([])
    result = write_album(group(scan(tmp_path)).albums[0], RELEASE, art(tmp_path, fetch))
    assert result.ok
    assert not read_track(path).has_art


def test_embed_failure_does_not_fail_the_album(tmp_path, make_track, monkeypatch):
    path = tmp_path / "1.flac"
    make_track(path, tracknumber="1", title="One More Time", album="Discovery", albumartist="Daft Punk", artist="Daft Punk")

    def boom(path, data, mime):
        raise OSError("disk full")

    monkeypatch.setattr("seeksorter.tag.embed_cover", boom)
    result = write_album(group(scan(tmp_path)).albums[0], RELEASE, art(tmp_path, caa_then()))
    assert result.ok
    assert not read_track(path).has_art


def test_release_group_is_used_when_the_release_has_no_art(tmp_path):
    fetch = Routes([
        ("coverartarchive.org/release-group/", (json.dumps(CAA).encode(), 200, "application/json")),
        ("coverartarchive.org/release/", (b"", 404, "")),
        ("front-1200", (JPEG, 200, "image/jpeg")),
    ])
    # "release/" is also in "release-group/", so list the group rule first. Routes matches in order.
    found = art(tmp_path, fetch).find(RELEASE, [])
    assert found is not None and found[0] == JPEG
    assert any("release-group/grp" in url for url in fetch.urls)


def test_a_cached_image_is_not_downloaded_again(tmp_path):
    fetch = caa_then()
    covers = art(tmp_path, fetch)
    assert covers.find(RELEASE, [])[0] == JPEG
    first = covers.requests
    assert covers.find(RELEASE, [])[0] == JPEG
    assert covers.requests == first


def test_requests_are_spaced_one_second_apart(tmp_path):
    sleeps = []
    now = [0.0]

    def clock():
        return now[0]

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    covers = CoverArt(tmp_path / "c.db", "test", fetch=caa_then(), min_interval=1, sleep=sleep, clock=clock)
    covers.find(RELEASE, [])
    assert sleeps == [1.0]  # the JSON lookup, then the image


@pytest.mark.parametrize("ext", ["flac", "mp3", "m4a"])
def test_cover_is_embedded_without_touching_tags(tmp_path, make_track, ext):
    path = tmp_path / f"1.{ext}"
    make_track(path, tracknumber="1", title="One More Time", album="Discovery", albumartist="Daft Punk", artist="Daft Punk")
    embed_cover(path, JPEG, "image/jpeg")
    track = read_track(path)
    assert track.has_art
    assert track.title == "One More Time"
    assert track.album == "Discovery"


def test_ogg_cover_is_embedded(tmp_path):
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is needed")
    path = tmp_path / "1.ogg"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
         "-t", "0.1", "-c:a", "libvorbis", str(path)],
        check=True,
    )
    import mutagen
    audio = mutagen.File(path, easy=True)
    audio["title"] = "One More Time"
    audio["album"] = "Discovery"
    audio.save()
    embed_cover(path, PNG, "image/png")
    track = read_track(path)
    assert track.has_art
    assert track.title == "One More Time"


@pytest.mark.parametrize("custom", [False, True])
def test_apply_embeds_caa_art(tmp_path, make_track, monkeypatch, custom):
    root = tmp_path / "main" / "d"
    make_track(root / "01.flac", tracknumber="1", title="One More Time", album="Discovery",
               albumartist="Daft Punk", artist="Daft Punk")
    recorded = release_json()

    def fake_mb(url, agent):
        if "/release/" in url:
            return 200, json.dumps(recorded)
        return 200, json.dumps({"releases": [{"id": "rel"}]})

    fetch = caa_then()
    monkeypatch.setattr(
        "seeksorter.cli.MusicBrainz",
        lambda cache, agent: MusicBrainz(cache, agent, fetch=fake_mb, min_interval=0, sleep=lambda s: None),
    )
    monkeypatch.setattr(
        "seeksorter.cli.CoverArt",
        lambda cache, agent: CoverArt(cache, agent, fetch=fetch, min_interval=0, sleep=lambda s: None),
    )
    code = main([
        "run", str(tmp_path / "main"), "--library", str(tmp_path / "library"),
        "--db", str(tmp_path / "db"), "--mb-cache", str(tmp_path / "mb.db"), "--yes",
        *(["--cover-cache", str(tmp_path / "elsewhere" / "covers.db")] if custom else []),
    ])
    assert code == 0
    # the cover cache is next to the MusicBrainz one unless --cover-cache says otherwise
    assert (tmp_path / "elsewhere" / "covers.db").is_file() == custom
    assert (tmp_path / "coverart.db").is_file() == (not custom)
    moved = tmp_path / "library" / "Daft Punk" / "Albums" / "(2001) Discovery" / "01 One More Time.flac"
    assert moved.is_file()
    assert FLAC(moved).pictures[0].data == JPEG
    assert read_track(moved).title == "One More Time"
