"""Webhook, settle check, and sweep. MusicBrainz is a fake; nothing is downloaded."""

import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from seeksorter.providers.musicbrainz import MusicBrainz
from seeksorter.server import Service, Settings, map_download

TAGS = dict(album="Discovery", albumartist="Daft Punk", artist="Daft Punk")


def release(discs):
    """discs: a list of title lists, one per disc."""
    return {
        "id": "rel",
        "title": "Discovery",
        "date": "2001-02-26",
        "status": "Official",
        "artist-credit": [{"name": "Daft Punk"}],
        "release-group": {"id": "grp", "primary-type": "Album", "secondary-types": []},
        "media": [
            {"position": number, "tracks": [
                {"position": i, "title": title, "id": f"{number}-{i}", "length": None, "recording": {}}
                for i, title in enumerate(titles, 1)
            ]}
            for number, titles in enumerate(discs, 1)
        ],
    }


class FakeMB:
    def __init__(self, payload):
        self.payload = payload

    def __call__(self, url, agent):
        if "/release/" in url:
            return 200, json.dumps(self.payload)
        return 200, json.dumps({"releases": [{"id": "rel"}]})


class NoCover:
    def __init__(self, *args, **kwargs):
        pass

    def find(self, *args, **kwargs):
        return None

    def close(self):
        pass


def service(tmp_path, monkeypatch, payload, **kw) -> Service:
    monkeypatch.setattr(
        "seeksorter.cli.MusicBrainz",
        lambda cache, agent: MusicBrainz(cache, agent, fetch=FakeMB(payload), min_interval=0, sleep=lambda s: None),
    )
    monkeypatch.setattr("seeksorter.cli.CoverArt", NoCover)
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    (tmp_path / "library").mkdir()
    fields = dict(
        downloads=downloads,
        downloads_prefix="/downloads",
        library=tmp_path / "library",
        review=tmp_path / "_review",
        db=tmp_path / "data" / "db",
        mb_cache=tmp_path / "data" / "mb.db",
        user_agent="seeksorter/test",
        token="secret",
        settle_minutes=0,
        host="127.0.0.1",
        port=0,
    )
    fields.update(kw)
    settings = Settings(**fields)
    return Service(settings)


def age(folder, seconds):
    stamp = time.time() - seconds
    for path in [folder, *folder.rglob("*")]:
        os.utime(path, (stamp, stamp))


def clock():
    return datetime.now(timezone.utc).replace(microsecond=0)


def post(port, body, token="secret"):
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/hook",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "X-Seeksorter-Token": token},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, json.loads(raw) if raw else {}


def listen(svc: Service):
    httpd = svc.server()
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, thread


def test_replayed_webhook_is_processed_once(tmp_path, make_track, monkeypatch):
    svc = service(tmp_path, monkeypatch, release([["One"]]))
    folder = svc.settings.downloads / "Album"
    make_track(folder / "1.flac", tracknumber="1", title="One", **TAGS)
    age(folder, 3600)
    httpd, thread = listen(svc)
    port = httpd.server_address[1]
    body = {
        "type": "DownloadDirectoryComplete",
        "id": "event-1",
        "localDirectoryName": "/downloads/Album",
        "remoteDirectoryName": "/music/album",
        "timestamp": "2026-12-02T00:00:00Z",
    }
    try:
        assert post(port, body, token="nope")[0] == 401
        assert post(port, {**body, "localDirectoryName": "/downloads/../secret"})[0] == 400
        assert post(port, {**body, "localDirectoryName": "/music/Album"})[0] == 400
        first, again = post(port, body), post(port, body)
        assert first[0] == 202 and first[1]["created"] is True
        assert again == (202, {"id": first[1]["id"], "path": first[1]["path"], "created": False})
        assert len(svc.jobs.rows) == 1
        svc.tick(clock())
    finally:
        httpd.shutdown()
        thread.join(timeout=5)

    moved = svc.settings.library / "Daft Punk" / "Albums" / "(2001) Discovery" / "01 One.flac"
    assert moved.is_file()
    assert not folder.exists()


def test_sweep_picks_up_a_folder_with_no_webhook(tmp_path, make_track, monkeypatch):
    svc = service(tmp_path, monkeypatch, release([["One"]]))
    folder = svc.settings.downloads / "Album"
    make_track(folder / "1.flac", tracknumber="1", title="One", **TAGS)
    age(folder, 3600)
    svc.tick(clock())
    job = svc.jobs.rows[0]
    assert job["event_id"] is None and job["status"] == "done"
    assert (svc.settings.library / "Daft Punk" / "Albums" / "(2001) Discovery" / "01 One.flac").is_file()


def test_a_fresh_folder_waits_out_the_settle_time(tmp_path, make_track, monkeypatch):
    svc = service(tmp_path, monkeypatch, release([["One"]]), settle_minutes=2)
    folder = svc.settings.downloads / "Album"
    make_track(folder / "1.flac", tracknumber="1", title="One", **TAGS)
    now = clock()
    svc.tick(now)
    assert (folder / "1.flac").is_file()
    assert svc.jobs.rows[0]["reason"] == "settling"
    age(folder, 3600)
    svc.tick(now + timedelta(minutes=3))
    assert (svc.settings.library / "Daft Punk" / "Albums" / "(2001) Discovery" / "01 One.flac").is_file()


def test_partial_album_waits_then_goes_to_review(tmp_path, make_track, monkeypatch):
    svc = service(tmp_path, monkeypatch, release([["One", "Two"]]))
    folder = svc.settings.downloads / "Album"
    make_track(folder / "01.flac", tracknumber="1", title="One", musicbrainz_albumid="rel", **TAGS)
    age(folder, 3600)
    now = clock()
    svc.tick(now)
    assert (folder / "01.flac").is_file()
    row = svc.jobs.rows[0]
    assert (row["status"], row["reason"]) == ("waiting", "incomplete")
    svc.tick(now + timedelta(hours=24))
    assert (svc.settings.review / "Album" / "01.flac").is_file()
    assert not folder.exists()
    note = sqlite3.connect(svc.settings.db).execute("SELECT note FROM moves").fetchone()[0]
    assert note == "incomplete"
    assert (svc.jobs.rows[0]["status"], svc.jobs.rows[0]["reason"]) == ("review", "incomplete")


def test_review_reason_is_logged(tmp_path, make_track, monkeypatch, capsys):
    def no_hits(url, agent):
        return 200, json.dumps({"releases": []})

    svc = service(tmp_path, monkeypatch, release([["One"]]))
    monkeypatch.setattr(
        "seeksorter.cli.MusicBrainz",
        lambda cache, agent: MusicBrainz(cache, agent, fetch=no_hits, min_interval=0, sleep=lambda s: None),
    )
    folder = svc.settings.downloads / "Album"
    make_track(folder / "01.flac", tracknumber="1", title="One", **TAGS)
    age(folder, 3600)
    svc.tick(clock())
    reason = "no_match: MusicBrainz has no release matching this album"
    assert (svc.jobs.rows[0]["status"], svc.jobs.rows[0]["reason"]) == ("review", reason)
    assert f"review ({reason})" in capsys.readouterr().err
    assert (svc.settings.review / "Album" / "01.flac").is_file()


def test_missing_whole_disc_is_sorted(tmp_path, make_track, monkeypatch):
    svc = service(tmp_path, monkeypatch, release([["One"], ["Two"]]))
    folder = svc.settings.downloads / "Album"
    make_track(folder / "1.flac", tracknumber="1", discnumber="1", title="One", **TAGS)
    age(folder, 3600)
    svc.tick(clock())
    assert (svc.settings.library / "Daft Punk" / "Albums" / "(2001) Discovery" / "1-01 One.flac").is_file()


def test_download_path_must_stay_inside_the_prefix(tmp_path):
    root = tmp_path / "downloads"
    assert map_download("/downloads/Album", "/downloads", root) == (root / "Album").resolve()
    assert map_download("/downloads/../secret", "/downloads", root) is None
    assert map_download("/music/Album", "/downloads", root) is None


def test_ten_of_fourteen_tracks_still_count_as_a_short_album(tmp_path, make_track, monkeypatch):
    titles = [f"Song {i}" for i in range(1, 15)]
    svc = service(tmp_path, monkeypatch, release([titles]))
    folder = svc.settings.downloads / "Album"
    for i in range(1, 11):
        make_track(folder / f"{i:02d}.flac", tracknumber=str(i), title=titles[i - 1], **TAGS)
    age(folder, 3600)
    svc.tick(clock())
    assert (svc.jobs.rows[0]["status"], svc.jobs.rows[0]["reason"]) == ("waiting", "incomplete")


def test_a_wrong_album_does_not_wait_for_missing_tracks(tmp_path, make_track, monkeypatch):
    svc = service(tmp_path, monkeypatch, release([["Alpha", "Beta", "Gamma", "Delta"]]))
    folder = svc.settings.downloads / "Album"
    make_track(folder / "01.flac", tracknumber="1", title="Unrelated", album="Something Else",
               albumartist="Nobody", artist="Nobody", musicbrainz_albumid="rel")
    age(folder, 3600)
    svc.tick(clock())
    assert svc.jobs.rows[0]["reason"] != "incomplete"


def test_a_failing_job_does_not_stop_the_other_jobs(tmp_path, make_track, monkeypatch, capsys):
    svc = service(tmp_path, monkeypatch, release([["One"]]))
    for name in ("A", "B"):
        folder = svc.settings.downloads / name
        make_track(folder / "1.flac", tracknumber="1", title="One", musicbrainz_albumid="rel", **TAGS)
        age(folder, 3600)
    calls = []
    real = svc._sort

    def flaky(folder, created, now):
        calls.append(folder.name)
        if folder.name == "A":
            raise OSError("disk full")
        return real(folder, created, now)

    monkeypatch.setattr(svc, "_sort", flaky)
    svc.tick(clock())  # does not raise
    assert calls == ["A", "B"]
    rows = {r["path"].rsplit("/", 1)[1]: r for r in svc.jobs.rows}
    assert rows["A"]["status"] == "waiting" and "disk full" in rows["A"]["reason"]
    assert rows["B"]["status"] == "done"
    assert "disk full" in capsys.readouterr().err


def test_a_busy_journal_makes_the_job_wait_instead_of_stopping_the_service(tmp_path, make_track, monkeypatch):
    from seeksorter.cli import _locked

    svc = service(tmp_path, monkeypatch, release([["One"]]))
    folder = svc.settings.downloads / "Album"
    make_track(folder / "1.flac", tracknumber="1", title="One", musicbrainz_albumid="rel", **TAGS)
    age(folder, 3600)
    with _locked(svc.settings.db):  # a manual `seeksorter run` holds the journal
        svc.tick(clock())  # does not raise
    row = svc.jobs.rows[0]
    assert row["status"] == "waiting" and "already using" in row["reason"]
    assert (folder / "1.flac").is_file()
    svc.tick(clock() + timedelta(minutes=31))
    assert svc.jobs.rows[0]["status"] == "done"


def test_stop_request_finishes_the_current_job_and_skips_the_rest(tmp_path, make_track, monkeypatch):
    svc = service(tmp_path, monkeypatch, release([["One"]]))
    for name in ("A", "B"):
        folder = svc.settings.downloads / name
        make_track(folder / "1.flac", tracknumber="1", title="One", musicbrainz_albumid="rel", **TAGS)
        age(folder, 3600)
    real = svc._sort

    def stop_after_first(folder, created, now):
        svc.stopping.set()  # SIGTERM arrives during the first job
        return real(folder, created, now)

    monkeypatch.setattr(svc, "_sort", stop_after_first)
    svc.tick(clock())
    assert sorted(r["status"] for r in svc.jobs.rows) == ["done", "queued"]
