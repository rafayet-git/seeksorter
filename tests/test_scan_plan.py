"""End-to-end: build a small fake library, scan it, check the plan."""

from datetime import date
from pathlib import Path

import pytest

from seeksorter.config import Config
from seeksorter.group import group
from seeksorter.plan import NEEDS_LOOKUP, READY, REVIEW, LibraryPlan, build_plan
from seeksorter.scan import scan

TODAY = date(2026, 11, 23)


def run(root: Path, library: Path | None = None) -> LibraryPlan:
    result = scan(root, Config())
    return build_plan(group(result), result.root, result.junk, Config(), library_root=library, today=TODAY)


def by_source(plan: LibraryPlan, source: str):
    matches = [a for a in plan.albums if str(a.source.relative_to(plan.scan_root)) == source]
    assert len(matches) == 1, [str(a.source) for a in plan.albums]
    return matches[0]


def dests(album) -> list[str]:
    return sorted(str(m.dst) for m in album.moves)


ALBUM = dict(albumartist="Daft Punk", artist="Daft Punk", album="Discovery", date="2001", releasetype="album")


def test_complete_album_is_ready(tmp_path, make_track):
    d = tmp_path / "(2001) Discovery"
    make_track(d / "a.flac", art=True, tracknumber="1", title="One More Time", **ALBUM)
    make_track(d / "b.flac", art=True, tracknumber="2/14", title="Aerodynamic", **ALBUM)
    (d / "cover.jpg").write_bytes(b"img")

    a = by_source(run(tmp_path), "(2001) Discovery")
    assert a.status == READY
    assert str(a.dest_dir) == "Daft Punk/Albums/(2001) Discovery"
    assert dests(a) == [
        "Daft Punk/Albums/(2001) Discovery/01 One More Time.flac",
        "Daft Punk/Albums/(2001) Discovery/02 Aerodynamic.flac",
        "Daft Punk/Albums/(2001) Discovery/cover.jpg",
    ]
    assert a.warnings == []


def test_missing_release_type_needs_lookup(tmp_path, make_track):
    tags = {k: v for k, v in ALBUM.items() if k != "releasetype"}
    make_track(tmp_path / "x" / "1.flac", tracknumber="1", title="T", **tags)
    a = by_source(run(tmp_path), "x")
    assert a.status == NEEDS_LOOKUP
    assert a.dest_dir.parts[1] == "[type?]"


def test_secondary_type_wins(tmp_path, make_track):
    make_track(tmp_path / "ost" / "1.flac", tracknumber="1", title="T",
               **{**ALBUM, "releasetype": ["album", "soundtrack"]})
    assert by_source(run(tmp_path), "ost").dest_dir.parts[1] == "Soundtracks"


def test_disc_folders_are_flattened(tmp_path, make_track):
    root = tmp_path / "Pink Season"
    tags = dict(albumartist="Pink Guy", album="Pink Season", date="2017", releasetype="album")
    make_track(root / "Disc 1" / "01.flac", tracknumber="1", discnumber="1", title="A", **tags)
    make_track(root / "Disc 1" / "02.flac", tracknumber="2", discnumber="1", title="B", **tags)
    make_track(root / "Disc 2" / "01.flac", tracknumber="1", discnumber="2", title="C", **tags)
    (root / "Disc 1" / "cover.jpg").write_bytes(b"same")
    (root / "Disc 2" / "cover.jpg").write_bytes(b"same")  # identical -> junk
    (root / "Disc 2" / "back.jpg").write_bytes(b"x")
    (root / "Disc 1" / "back.jpg").write_bytes(b"y")  # differs -> renamed

    plan = run(tmp_path)
    assert len(plan.albums) == 1
    a = plan.albums[0]
    base = "Pink Guy/Albums/(2017) Pink Season"
    assert dests(a) == sorted([
        f"{base}/1-01 A.flac",
        f"{base}/1-02 B.flac",
        f"{base}/2-01 C.flac",
        f"{base}/cover.jpg",
        f"{base}/back.jpg",
        f"{base}/back (disc 2).jpg",
    ])
    assert [m.src.parent.name for m in plan.junk] == ["Disc 2"]
    assert str(plan.junk[0].dst) == "2026-11-23/Pink Season/Disc 2/cover.jpg"


def test_flat_multidisc_gets_disc_prefix(tmp_path, make_track):
    tags = dict(albumartist="Dr. Feelgood", album="Down By The Jetty", releasetype="album")
    make_track(tmp_path / "jetty" / "1-05.m4a", tracknumber="5", discnumber="1/2", title="One Weekend [Mono Mix]", **tags)
    make_track(tmp_path / "jetty" / "2-05.m4a", tracknumber="5", discnumber="2/2", title="One Weekend [Stereo Mix]", **tags)
    a = by_source(run(tmp_path), "jetty")
    assert a.status == READY
    assert [Path(d).name for d in dests(a)] == ["1-05 One Weekend [Mono Mix].m4a", "2-05 One Weekend [Stereo Mix].m4a"]
    assert str(a.dest_dir) == "Dr. Feelgood/Albums/Down By The Jetty"  # no year tag -> no prefix


def test_lone_disc_folder_with_title_is_its_own_album(tmp_path, make_track):
    tags = dict(albumartist="Nine Inch Nails", album="And All That Could Have Been", releasetype="album; live")
    make_track(tmp_path / "CD2. Still" / "01.flac", tracknumber="1", discnumber="2/2", title="Something", **tags)
    plan = run(tmp_path)
    a = by_source(plan, "CD2. Still")
    assert dests(a) == ["Nine Inch Nails/Live/And All That Could Have Been/2-01 Something.flac"]


def test_artist_folder_with_several_albums_is_split(tmp_path, make_track):
    artist = tmp_path / "macroblank"
    for album in ("ibis valley", "VANDAL CLUB"):
        make_track(artist / f"Macroblank - {album}" / "1.flac", tracknumber="1", title="t",
                   albumartist="Macroblank", album=album, releasetype="album")
    (artist / "folder.jpg").write_bytes(b"img")  # belongs to no single album

    plan = run(tmp_path)
    assert sorted(str(a.dest_dir) for a in plan.albums) == [
        "Macroblank/Albums/VANDAL CLUB",
        "Macroblank/Albums/ibis valley",
    ]
    assert [str(m.dst) for m in plan.unassigned] == ["macroblank/folder.jpg"]


def test_two_albums_in_one_folder_are_split_and_extra_files_unassigned(tmp_path, make_track):
    d = tmp_path / "dmc roll"
    make_track(d / "a.flac", tracknumber="1", title="a", albumartist="Capcom", album="Devil May Cry 3", releasetype="soundtrack")
    make_track(d / "b.flac", tracknumber="1", title="b", albumartist="Capcom", album="Devil May Cry 4", releasetype="soundtrack")
    (d / "cover.jpg").write_bytes(b"img")
    plan = run(tmp_path)
    assert len(plan.albums) == 2
    assert [m.src.name for m in plan.unassigned] == ["cover.jpg"]


def test_lyrics_follow_their_track(tmp_path, make_track):
    d = tmp_path / "x"
    make_track(d / "track one.flac", tracknumber="1", title="Real Title", **ALBUM)
    (d / "track one.lrc").write_text("[00:00] la")
    (d / "orphan.lrc").write_text("[00:00] la")
    a = by_source(run(tmp_path), "x")
    names = [Path(m).name for m in dests(a)]
    assert names == ["01 Real Title.flac", "01 Real Title.lrc", "orphan.lrc"]


def test_junk_goes_to_dated_junk_folder(tmp_path, make_track):
    d = tmp_path / "Death Stranding"
    make_track(d / "1.flac", tracknumber="1", title="t", **ALBUM)
    (d / "SUKIDESUOST.info.html").write_text("<html>")
    (d / "01.flac.sfk").write_bytes(b"x")
    plan = run(tmp_path)
    assert sorted(str(m.dst) for m in plan.junk) == [
        "2026-11-23/Death Stranding/01.flac.sfk",
        "2026-11-23/Death Stranding/SUKIDESUOST.info.html",
    ]
    assert not any(m.src.name.endswith((".html", ".sfk")) for m in plan.albums[0].moves)


def test_wav_goes_to_review(tmp_path, make_track):
    make_track(tmp_path / "PAYDAY" / "01.wav")
    a = by_source(run(tmp_path), "PAYDAY")
    assert a.status == REVIEW
    assert any("WAV" in i for i in a.issues)
    assert a.dest_dir is None


def test_loose_tracks_without_album_go_to_review(tmp_path, make_track):
    make_track(tmp_path / "saint pepsi" / "x.flac", artist="SAINT PEPSI", title="We Can Make It")
    a = by_source(run(tmp_path), "saint pepsi")
    assert a.status == REVIEW
    assert "only artist/title" in a.issues[0]


def test_missing_albumartist_on_some_tracks_is_filled(tmp_path, make_track):
    d = tmp_path / "ram"
    make_track(d / "1.flac", tracknumber="1", title="a", **ALBUM)
    tags = {k: v for k, v in ALBUM.items() if k != "albumartist"}
    make_track(d / "2.flac", tracknumber="2", title="b", **tags)
    a = by_source(run(tmp_path), "ram")
    assert a.status == READY
    assert a.albumartist == "Daft Punk"
    assert any("missing on 1 track" in w for w in a.warnings)


def test_no_albumartist_and_mixed_artists_is_various_artists(tmp_path, make_track):
    d = tmp_path / "va"
    for i, artist in enumerate(["A", "B", "C"], 1):
        make_track(d / f"{i}.flac", tracknumber=str(i), title="t", artist=artist, album="Hits", releasetype="album; compilation")
    a = by_source(run(tmp_path), "va")
    assert str(a.dest_dir) == "Various Artists/Compilations/Hits"


def test_artist_case_variants_share_one_folder(tmp_path, make_track):
    for folder, artist, n in (("a", "SAINT PEPSI", 2), ("b", "Saint Pepsi", 1)):
        for i in range(1, n + 1):
            make_track(tmp_path / folder / f"{i}.flac", tracknumber=str(i), title="t",
                       albumartist=artist, album=f"Album {folder}", releasetype="album")
    plan = run(tmp_path)
    assert {a.dest_dir.parts[0] for a in plan.albums} == {"SAINT PEPSI"}
    assert all(m.dst.parts[0] == "SAINT PEPSI" for a in plan.albums for m in a.moves)


def test_collaboration_gets_its_own_folder(tmp_path, make_track):
    make_track(tmp_path / "c" / "1.flac", tracknumber="1", title="t",
               albumartist="Czarface & MF DOOM", album="Super What?", releasetype="album")
    assert str(by_source(run(tmp_path), "c").dest_dir) == "Czarface & MF DOOM/Albums/Super What"


def test_same_album_twice_is_a_conflict(tmp_path, make_track):
    for folder in ("Woman", "Justice - Woman"):
        make_track(tmp_path / folder / "1.flac", tracknumber="1", title="t",
                   albumartist="Justice", album="Woman", date="2016", releasetype="album")
    plan = run(tmp_path)
    assert all(a.status == REVIEW for a in plan.albums)
    assert all("same destination" in a.issues[0] for a in plan.albums)


def test_existing_library_destination_is_a_conflict(tmp_path, make_track):
    src, lib = tmp_path / "src", tmp_path / "library"
    make_track(src / "d" / "1.flac", tracknumber="1", title="t", **ALBUM)
    (lib / "Daft Punk" / "Albums" / "(2001) Discovery").mkdir(parents=True)
    a = run(src, library=lib).albums[0]
    assert a.status == REVIEW
    assert "already exists" in a.issues[0]


def test_duplicate_track_numbers_go_to_review(tmp_path, make_track):
    make_track(tmp_path / "x" / "a.flac", tracknumber="1", title="a", **ALBUM)
    make_track(tmp_path / "x" / "b.flac", tracknumber="1", title="b", **ALBUM)
    a = by_source(run(tmp_path), "x")
    assert a.status == REVIEW
    assert any("duplicate track numbers" in i for i in a.issues)


@pytest.mark.parametrize("ext", ["mp3", "m4a"])
def test_other_formats_are_read(tmp_path, make_track, ext):
    make_track(tmp_path / "x" / f"1.{ext}", tracknumber="1", title="One More Time", **ALBUM)
    a = by_source(run(tmp_path), "x")
    assert a.status == READY
    assert dests(a) == [f"Daft Punk/Albums/(2001) Discovery/01 One More Time.{ext}"]


def test_scan_is_read_only(tmp_path, make_track):
    d = tmp_path / "x"
    make_track(d / "1.flac", tracknumber="1", title="t", **ALBUM)
    (d / "album.nfo").write_text("nfo")
    before = {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*")}
    run(tmp_path)
    assert {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*")} == before
