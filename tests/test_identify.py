"""MusicBrainz matching, offline: a fake fetcher serves a recorded release and hand-made ones."""

import copy
import json
from pathlib import Path

import pytest

from seeksorter.cli import main
from seeksorter.group import group
from seeksorter.identify import AMBIGUOUS, API_ERROR, MATCHED, NO_MATCH, identify, strip_edition, strip_featuring
from seeksorter.providers.musicbrainz import MusicBrainz, MusicBrainzError, lucene_quote, parse_release
from seeksorter.scan import scan

FIXTURES = Path(__file__).parent / "fixtures"
RECORDED = json.loads((FIXTURES / "discovery_release.json").read_text(encoding="utf-8"))  # a real response
# The generated test files are 0.1 s long, so most tests use the release without track lengths.
DISCOVERY = copy.deepcopy(RECORDED)
for _t in DISCOVERY["media"][0]["tracks"]:
    _t["length"] = _t["recording"]["length"] = None
TITLES = [t["title"] for t in DISCOVERY["media"][0]["tracks"]]


class FakeMB:
    """Stands in for the web service: serves releases by id and search results by query."""

    def __init__(self, releases, search=None):
        self.releases = {r["id"]: r for r in releases}
        self.search = search  # list of ids, or None = every release
        self.calls: list[str] = []

    def __call__(self, url, user_agent):
        self.calls.append(url)
        if "/release/" in url:
            release = self.releases.get(url.split("/release/")[1].split("?")[0])
            return (200, json.dumps(release)) if release else (404, "{}")
        if callable(self.search):
            ids = self.search(url)
        else:
            ids = self.search if self.search is not None else list(self.releases)
        return 200, json.dumps({"releases": [{"id": i} for i in ids]})


def client(tmp_path, fake):
    return MusicBrainz(tmp_path / "mb.db", "test", fetch=fake, min_interval=0, sleep=lambda s: None)


def variant(rid, group_id=None, **changes):
    r = copy.deepcopy(DISCOVERY)
    r["id"] = rid
    if group_id:
        r["release-group"]["id"] = group_id
    r.update(changes)
    return r


def album_of(tmp_path, make_track, titles=TITLES, album="Discovery", artist="Daft Punk", **extra):
    for i, title in enumerate(titles, 1):
        make_track(tmp_path / "d" / f"{i:02d}.flac", tracknumber=str(i), title=title,
                   album=album, albumartist=artist, artist=artist, **extra)
    return group(scan(tmp_path)).albums[0]


def test_parse_release_reads_real_response():
    r = parse_release(RECORDED)
    assert (r.title, r.artist, r.year, r.release_types) == ("Discovery", "Daft Punk", "2001", ("album",))
    assert len(r.media) == 1 and len(r.media[0].tracks) == 14
    assert r.media[0].tracks[0].length == pytest.approx(320.84)
    assert r.media[0].tracks[0].artist == "Daft Punk"
    assert r.media[0].tracks[0].id == "60fa767a-d85d-4991-82bc-4294e0b11ae7"  # recording id; this capture has no track id


def test_parse_release_prefers_the_track_id_and_track_artist():
    data = copy.deepcopy(DISCOVERY)
    data["media"][0]["tracks"][0]["id"] = "track-1"
    data["media"][0]["tracks"][0]["artist-credit"] = [
        {"name": "Daft Punk", "joinphrase": " feat. "}, {"name": "Romanthony"},
    ]
    track = parse_release(data).media[0].tracks[0]
    assert track.id == "track-1"
    assert track.artist == "Daft Punk feat. Romanthony"


def test_parse_release_splits_mixtape_street_and_joins_credits():
    data = variant("x", **{"artist-credit": [{"name": "Czarface", "joinphrase": " & "}, {"name": "MF DOOM"}]})
    data["release-group"]["secondary-types"] = ["Mixtape/Street", "DJ-mix"]
    r = parse_release(data)
    assert r.artist == "Czarface & MF DOOM"
    assert r.release_types == ("album", "mixtape", "street", "dj-mix")


def test_lucene_quote_escapes_special_characters():
    assert lucene_quote('AC/DC "live"') == '"AC\\/DC \\"live\\""'


def test_matches_a_well_tagged_album(tmp_path, make_track):
    album = album_of(tmp_path, make_track)
    m = identify(album, client(tmp_path, FakeMB([DISCOVERY])))
    assert m.status == MATCHED and m.method == "search"
    assert m.chosen.release.id == DISCOVERY["id"]
    assert m.chosen.count_ok and m.chosen.score >= 0.9


@pytest.mark.parametrize("raw, expected", [
    ("Monster (feat. JAY Z, Rick Ross)", "Monster"),
    ("Umbrella (with 21 Savage & Young Nudy)", "Umbrella"),
    ("Creepin' (with The Weeknd & 21 Savage]", "Creepin'"),
    ("Interlude (Part 2) [with Future & feat Don. Toliver]", "Interlude (Part 2)"),
    ("Without You", "Without You"),
    ("Withering (Reprise)", "Withering (Reprise)"),
])
def test_strip_featuring(raw, expected):
    assert strip_featuring(raw) == expected


@pytest.mark.parametrize("raw, expected", [
    ("Random Access Memories [Limited Box Set Edition]", "Random Access Memories"),
    ("In Tongues (Deluxe)", "In Tongues"),
    ("Album (Deluxe) [2023 Remaster]", "Album"),
    ("Plain", "Plain"),
    ("(Parenthesised)", "(Parenthesised)"),
])
def test_strip_edition(raw, expected):
    assert strip_edition(raw) == expected


def test_featured_artists_in_local_titles_do_not_hurt(tmp_path, make_track):
    titles = [f"{t} (feat. Somebody & with Someone Else)" for t in TITLES]
    album = album_of(tmp_path, make_track, titles=titles)
    assert identify(album, client(tmp_path, FakeMB([DISCOVERY]))).status == MATCHED


def test_curly_apostrophes_are_the_same_as_straight_ones(tmp_path, make_track):
    release = copy.deepcopy(DISCOVERY)
    release["media"][0]["tracks"][0]["title"] = "Don’t Stop"
    titles = ["Don't Stop", *TITLES[1:]]
    album = album_of(tmp_path, make_track, titles=titles)
    m = identify(album, client(tmp_path, FakeMB([release])))
    assert m.status == MATCHED and m.chosen.score > 0.99


def test_edition_suffix_is_dropped_when_nothing_is_found(tmp_path, make_track):
    album = album_of(tmp_path, make_track, album="Discovery (Deluxe)")
    fake = FakeMB([DISCOVERY], search=lambda url: [] if "Deluxe" in url else [DISCOVERY["id"]])
    m = identify(album, client(tmp_path, fake))
    assert m.status == MATCHED
    assert sum("query=" in u for u in fake.calls) == 4  # with count, without; then both again without the suffix


def test_stripped_title_search_is_also_filtered_by_track_count(tmp_path, make_track):
    # MM..FOOD 20th Anniversary: the right release ranks 10th unfiltered but 1st with the track count
    album = album_of(tmp_path, make_track, album="Discovery (20th Anniversary Edition)")
    others = [variant(f"other{i}", group_id=f"g{i}", title="Discovery (Unrelated)") for i in range(8)]
    fake = FakeMB([*others, DISCOVERY], search=lambda url: (
        [] if "Anniversary" in url else [DISCOVERY["id"]] if "tracks%3A14" in url else [o["id"] for o in others] + [DISCOVERY["id"]]))
    assert identify(album, client(tmp_path, fake)).chosen.release.id == DISCOVERY["id"]


def test_one_untagged_local_disc_matches_a_release_with_several_discs(tmp_path, make_track):
    # MM..FOOD 20th Anniversary: 26 local tracks, MusicBrainz has discs of 15 + 4 + 7
    tracks = DISCOVERY["media"][0]["tracks"]
    first, second = tracks[:8], tracks[8:]
    disc2 = [dict(t, position=i) for i, t in enumerate(second, 1)]
    release = variant("three-discs", media=[
        {"position": 1, "tracks": first}, {"position": 2, "tracks": disc2[:3]}, {"position": 3, "tracks": disc2[3:]}])
    album = album_of(tmp_path, make_track)  # 14 tracks, no disc tags
    m = identify(album, client(tmp_path, FakeMB([release])))
    assert m.status == MATCHED and m.chosen.count_ok and m.chosen.score > 0.99


def test_edition_suffix_is_kept_when_the_full_title_finds_releases(tmp_path, make_track):
    album = album_of(tmp_path, make_track, album="Discovery (Deluxe)")
    fake = FakeMB([DISCOVERY])
    identify(album, client(tmp_path, fake))
    assert sum("query=" in u for u in fake.calls) == 2


def test_search_without_track_count_finds_the_release_the_filter_misses(tmp_path, make_track):
    promo = variant("promo", group_id="promo-group", title="Discovery: Bonus Tracks",
                    media=[{"position": 1, "tracks": DISCOVERY["media"][0]["tracks"][:13]}])
    album = album_of(tmp_path, make_track, titles=TITLES[:13])  # one track missing locally
    fake = FakeMB([promo, DISCOVERY], search=lambda url: ["promo"] if "tracks%3A13" in url else [DISCOVERY["id"], "promo"])
    m = identify(album, client(tmp_path, fake))
    assert {c.release.id for c in m.candidates} == {"promo", DISCOVERY["id"]}


def test_existing_release_id_with_a_poor_fit_falls_back_to_search(tmp_path, make_track):
    bonus = variant("bonus-cd", group_id="bonus-group", title="Bonus CD",
                    media=[{"position": 1, "tracks": [{"position": 1, "title": "Unrelated", "length": None, "recording": {}}]}])
    album = album_of(tmp_path, make_track, musicbrainz_albumid="bonus-cd")
    m = identify(album, client(tmp_path, FakeMB([bonus, DISCOVERY], search=[DISCOVERY["id"]])))
    assert m.method == "search" and m.chosen.release.id == DISCOVERY["id"]


def test_existing_release_id_with_a_poor_fit_and_no_alternative_is_not_accepted(tmp_path, make_track):
    bonus = variant("bonus-cd", title="Bonus CD",
                    media=[{"position": 1, "tracks": [{"position": 1, "title": "Unrelated", "length": None, "recording": {}}]}])
    album = album_of(tmp_path, make_track, musicbrainz_albumid="bonus-cd")
    assert identify(album, client(tmp_path, FakeMB([bonus], search=[]))).status != MATCHED


def test_one_disc_of_the_release_split_over_local_discs(tmp_path, make_track):
    # Carpenter Brut - Trilogy: 3 local discs of 6 tracks, MusicBrainz has one disc of 18
    release = variant("trilogy")
    release["media"][0]["tracks"] = release["media"][0]["tracks"][:12]
    for i in range(12):
        make_track(tmp_path / "d" / f"{i}.flac", tracknumber=str((i % 4) + 1), discnumber=str(i // 4 + 1),
                   title=TITLES[i], album="Discovery", albumartist="Daft Punk")
    album = group(scan(tmp_path)).albums[0]
    m = identify(album, client(tmp_path, FakeMB([release])))
    assert m.status == MATCHED and m.chosen.count_ok


def test_local_discs_that_match_the_releases_discs_still_win(tmp_path, make_track):
    disc2 = copy.deepcopy(DISCOVERY["media"][0])
    disc2["position"] = 2
    for t, n in zip(disc2["tracks"], "ABCDEFGHIJKLMN"):
        t["title"] = f"Second {n}"
    release = variant("two-discs", media=[DISCOVERY["media"][0], disc2])
    for d, titles in ((1, TITLES), (2, [t["title"] for t in disc2["tracks"]])):
        for i, title in enumerate(titles, 1):
            make_track(tmp_path / "d" / f"{d}-{i:02d}.flac", tracknumber=str(i), discnumber=str(d), title=title,
                       album="Discovery", albumartist="Daft Punk")
    m = identify(group(scan(tmp_path)).albums[0], client(tmp_path, FakeMB([release])))
    assert m.status == MATCHED and m.chosen.score > 0.99


def test_hidden_track_zero_is_an_extra_not_a_mismatch(tmp_path, make_track):
    # Soulwax - Any Minute Now: track 0 is a hidden track that MusicBrainz doesn't list
    album = album_of(tmp_path, make_track)
    make_track(tmp_path / "d" / "00.flac", tracknumber="0", title="I Love Techno (Hidden Track)",
               album="Discovery", albumartist="Daft Punk", artist="Daft Punk")
    album = group(scan(tmp_path)).albums[0]
    m = identify(album, client(tmp_path, FakeMB([DISCOVERY])))
    assert m.status == MATCHED
    assert m.chosen.extras == 1 and m.chosen.count_ok
    assert m.chosen.score < identify(album_of(tmp_path / "x", make_track), client(tmp_path, FakeMB([DISCOVERY]))).chosen.score


def test_bonus_tracks_after_the_last_release_track_are_extras(tmp_path, make_track):
    album = album_of(tmp_path, make_track, titles=TITLES + ["Bonus Remix", "Bonus Demo"])
    m = identify(album, client(tmp_path, FakeMB([DISCOVERY])))
    assert m.status == MATCHED and m.chosen.extras == 2


def test_too_many_extra_tracks_are_not_accepted(tmp_path, make_track):
    # a 20th anniversary edition with 11 extra tracks on top of 15 is a different product
    album = album_of(tmp_path, make_track, titles=TITLES + [f"Extra {i}" for i in range(10)])
    m = identify(album, client(tmp_path, FakeMB([DISCOVERY])))
    assert m.status == AMBIGUOUS and not m.candidates[0].count_ok


def test_extra_tracks_never_hide_missing_ones(tmp_path, make_track):
    # one release track absent locally AND an extra local track: still incomplete
    titles = TITLES[:5] + TITLES[6:] + ["Something Else"]
    album = album_of(tmp_path, make_track, titles=titles)
    m = identify(album, client(tmp_path, FakeMB([DISCOVERY])))
    assert m.status != MATCHED


def test_track_durations_count_towards_the_score(tmp_path, make_track):
    album = album_of(tmp_path, make_track)  # 0.1 s files
    without = identify(album, client(tmp_path, FakeMB([DISCOVERY])))
    with_lengths = identify(album, MusicBrainz(tmp_path / "mb2.db", "test", fetch=FakeMB([RECORDED]), min_interval=0))
    assert with_lengths.candidates[0].score < without.candidates[0].score
    assert with_lengths.status == AMBIGUOUS  # right titles but every duration is off


def test_search_with_track_count_then_without(tmp_path, make_track):
    album = album_of(tmp_path, make_track)
    fake = FakeMB([DISCOVERY])
    mb = client(tmp_path, fake)
    mb.search_releases("Daft Punk", "Discovery", 14)
    assert "tracks%3A14" in fake.calls[0]


def test_existing_release_id_is_trusted(tmp_path, make_track):
    album = album_of(tmp_path, make_track, musicbrainz_albumid=DISCOVERY["id"])
    fake = FakeMB([DISCOVERY])
    m = identify(album, client(tmp_path, fake))
    assert m.status == MATCHED and m.method == "mbid"
    assert not any("query=" in url for url in fake.calls)  # no search needed


def test_bad_tags_still_match_by_tracklist(tmp_path, make_track):
    album = album_of(tmp_path, make_track, album="discovery (320kbps)", artist="daft punk")
    m = identify(album, client(tmp_path, FakeMB([DISCOVERY])))
    assert m.status == MATCHED


def test_wrong_album_is_no_match(tmp_path, make_track):
    album = album_of(tmp_path, make_track, titles=["Foo", "Bar"], album="Something Else", artist="Nobody")
    m = identify(album, client(tmp_path, FakeMB([DISCOVERY])))
    assert m.status == NO_MATCH


def test_no_results_is_no_match(tmp_path, make_track):
    album = album_of(tmp_path, make_track)
    assert identify(album, client(tmp_path, FakeMB([], search=[]))).status == NO_MATCH


def test_two_different_release_groups_are_ambiguous(tmp_path, make_track):
    album = album_of(tmp_path, make_track)
    other = variant("other-release", group_id="other-group")
    m = identify(album, client(tmp_path, FakeMB([DISCOVERY, other])))
    assert m.status == AMBIGUOUS
    assert len(m.candidates) == 2 and "too close" in m.reason


def test_pressings_of_one_release_group_are_equivalent(tmp_path, make_track):
    album = album_of(tmp_path, make_track)
    later = variant("later-pressing", date="2010-01-01", country="XW")
    unofficial = variant("bootleg", status="Bootleg", date="1999-01-01")
    m = identify(album, client(tmp_path, FakeMB([later, unofficial, DISCOVERY])))
    assert m.status == MATCHED
    assert m.chosen.release.id == DISCOVERY["id"]  # official, then earliest date


def test_missing_whole_disc_is_fine(tmp_path, make_track):
    disc2 = copy.deepcopy(DISCOVERY["media"][0])
    disc2["position"] = 2
    two_discs = variant("deluxe", media=[DISCOVERY["media"][0], disc2])
    album = album_of(tmp_path, make_track, discnumber="1")  # only disc 1 downloaded
    m = identify(album, client(tmp_path, FakeMB([two_discs])))
    assert m.status == MATCHED and m.chosen.count_ok


def test_second_disc_only_matches_that_disc(tmp_path, make_track):
    disc1 = copy.deepcopy(DISCOVERY["media"][0])
    disc2 = copy.deepcopy(DISCOVERY["media"][0])
    disc2["position"] = 2
    for t, name in zip(disc2["tracks"], "ABCDEFGHIJKLMN"):
        t["title"] = f"Bonus {name}"
    release = variant("deluxe", media=[disc1, disc2])
    album = album_of(tmp_path, make_track, titles=[t["title"] for t in disc2["tracks"]], discnumber="2")
    m = identify(album, client(tmp_path, FakeMB([release])))
    assert m.status == MATCHED


def test_missing_tracks_inside_a_disc_are_not_accepted(tmp_path, make_track):
    album = album_of(tmp_path, make_track, titles=TITLES[:9])
    m = identify(album, client(tmp_path, FakeMB([DISCOVERY])))
    assert m.status == AMBIGUOUS
    assert not m.candidates[0].count_ok and "track count differs" in m.reason


def test_unreachable_service_is_api_error(tmp_path, make_track):
    album = album_of(tmp_path, make_track)

    def down(url, agent):
        raise MusicBrainzError("network error: down")

    assert identify(album, client(tmp_path, down)).status == API_ERROR


def test_album_without_album_tag_is_not_searched(tmp_path, make_track):
    make_track(tmp_path / "d" / "1.flac", artist="X", title="Y")
    fake = FakeMB([DISCOVERY])
    m = identify(group(scan(tmp_path)).albums[0], client(tmp_path, fake))
    assert m.status == NO_MATCH and fake.calls == []


def test_responses_are_cached(tmp_path):
    fake = FakeMB([DISCOVERY])
    mb = client(tmp_path, fake)
    mb.release(DISCOVERY["id"])
    mb.release(DISCOVERY["id"])
    mb.close()
    mb = client(tmp_path, fake)  # new client, same cache file
    mb.release(DISCOVERY["id"])
    assert len(fake.calls) == 1


def test_unknown_release_is_cached_as_missing(tmp_path):
    fake = FakeMB([])
    mb = client(tmp_path, fake)
    assert mb.release("nope") is None and mb.release("nope") is None
    assert len(fake.calls) == 1


def test_requests_are_spaced_one_second_apart(tmp_path):
    now = [0.0]
    sleeps: list[float] = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    mb = MusicBrainz(tmp_path / "mb.db", "test", fetch=FakeMB([DISCOVERY, variant("b")]),
                     sleep=sleep, clock=lambda: now[0])
    mb.release(DISCOVERY["id"])
    mb.release("b")
    assert sleeps == [1.0]


def test_rate_limit_response_is_retried(tmp_path):
    answers = iter([(503, ""), (200, json.dumps(DISCOVERY))])
    mb = MusicBrainz(tmp_path / "mb.db", "test", fetch=lambda u, a: next(answers),
                     min_interval=0, sleep=lambda s: None)
    assert mb.release(DISCOVERY["id"]).title == "Discovery"


def test_network_error_is_retried_then_raised(tmp_path):
    attempts = []

    def flaky(url, agent):
        attempts.append(url)
        if len(attempts) < 2:
            raise MusicBrainzError("connection reset")
        return 200, json.dumps(DISCOVERY)

    mb = MusicBrainz(tmp_path / "mb.db", "test", fetch=flaky, min_interval=0, sleep=lambda s: None)
    assert mb.release(DISCOVERY["id"]).title == "Discovery"

    def down(url, agent):
        raise MusicBrainzError("down")

    mb = MusicBrainz(tmp_path / "mb2.db", "test", fetch=down, min_interval=0, sleep=lambda s: None)
    with pytest.raises(MusicBrainzError):
        mb.release("x")


def test_server_error_raises(tmp_path):
    mb = MusicBrainz(tmp_path / "mb.db", "test", fetch=lambda u, a: (500, ""), min_interval=0)
    with pytest.raises(MusicBrainzError):
        mb.release("x")


def test_scan_prints_match_without_touching_files(tmp_path, make_track, capsys, monkeypatch):
    album_of(tmp_path / "src", make_track, releasetype="album")
    fake = FakeMB([DISCOVERY])
    monkeypatch.setattr("seeksorter.cli.MusicBrainz",
                        lambda cache, agent: MusicBrainz(cache, agent, fetch=fake, min_interval=0, sleep=lambda s: None))
    before = sorted(p.name for p in (tmp_path / "src").rglob("*"))
    assert main(["scan", str(tmp_path / "src"), "--mb-cache", str(tmp_path / "mb.db")]) == 0
    out = capsys.readouterr().out
    assert "ambiguous" in out and "no_match" in out
    assert "Daft Punk - Discovery (2001)" in out
    assert sorted(p.name for p in (tmp_path / "src").rglob("*")) == before
