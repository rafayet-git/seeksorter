"""Moving files for real (inside a temp folder): run --apply and undo."""

from seeksorter.cli import main

ALBUM = dict(albumartist="Daft Punk", album="Discovery", date="2001", releasetype="album")


def sort(tmp_path, *extra):
    return main(["run", str(tmp_path / "main"), "--library", str(tmp_path / "library"),
                 "--db", str(tmp_path / "data" / "db"), "--no-match", *extra])


def files(tmp_path):
    """Every music-folder file, as paths relative to tmp_path (the journal in data/ is ignored)."""
    return sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*")
                  if p.is_file() and "data" not in p.relative_to(tmp_path).parts)


def test_dry_run_moves_nothing(tmp_path, make_track):
    make_track(tmp_path / "main" / "d" / "1.flac", tracknumber="1", title="One", **ALBUM)
    before = files(tmp_path)
    assert sort(tmp_path) == 0
    assert files(tmp_path) == before


def test_apply_sorts_the_album(tmp_path, make_track):
    make_track(tmp_path / "main" / "d" / "1.flac", tracknumber="1", title="One", **ALBUM)
    (tmp_path / "main" / "d" / "cover.jpg").write_bytes(b"img")
    (tmp_path / "main" / "d" / "album.nfo").write_text("junk")

    assert sort(tmp_path, "--yes") == 0

    lib = "library/Daft Punk/Albums/(2001) Discovery"
    assert files(tmp_path) == [f"{lib}/01 One.flac", f"{lib}/album.nfo", f"{lib}/cover.jpg"]
    assert not (tmp_path / "main" / "d").exists()  # emptied folder removed


def test_problem_album_goes_to_review(tmp_path, make_track):
    make_track(tmp_path / "main" / "wav stuff" / "1.wav")
    assert sort(tmp_path, "--yes") == 0
    assert files(tmp_path) == ["_review/wav stuff/1.wav"]


def test_unknown_release_type_stays_put(tmp_path, make_track):
    make_track(tmp_path / "main" / "d" / "1.flac", tracknumber="1", title="One",
               albumartist="Daft Punk", album="Discovery")
    before = files(tmp_path)
    assert sort(tmp_path, "--yes") == 0
    assert files(tmp_path) == before


def test_undo_restores_everything(tmp_path, make_track):
    make_track(tmp_path / "main" / "d" / "1.flac", tracknumber="1", title="One", **ALBUM)
    (tmp_path / "main" / "d" / "album.nfo").write_text("junk")
    make_track(tmp_path / "main" / "wav stuff" / "1.wav")
    before = files(tmp_path)

    sort(tmp_path, "--yes")
    assert files(tmp_path) != before
    assert main(["undo", "--db", str(tmp_path / "data" / "db")]) == 0

    assert files(tmp_path) == before
    assert list((tmp_path / "library").iterdir()) == []  # artist/category folders the run created are removed


def test_existing_album_folder_goes_to_review(tmp_path, make_track):
    lib = tmp_path / "library" / "Daft Punk" / "Albums" / "(2001) Discovery"
    make_track(lib / "01 One.flac", tracknumber="1", title="One", **ALBUM)
    make_track(tmp_path / "main" / "d" / "2.flac", tracknumber="2", title="Two", **ALBUM)

    sort(tmp_path, "--yes")
    assert [p.name for p in lib.iterdir()] == ["01 One.flac"]  # library untouched
    assert files(tmp_path).count("_review/d/2.flac") == 1


def test_library_inside_source_is_refused(tmp_path, make_track):
    make_track(tmp_path / "main" / "d" / "1.flac", tracknumber="1", title="One", **ALBUM)
    before = files(tmp_path)
    code = main(["run", str(tmp_path / "main"), "--library", str(tmp_path / "main" / "library"),
                 "--db", str(tmp_path / "data" / "db"), "--yes"])
    assert code == 2
    assert files(tmp_path) == before


def test_prompt_answer_decides(tmp_path, make_track, monkeypatch):
    make_track(tmp_path / "main" / "d" / "1.flac", tracknumber="1", title="One", **ALBUM)
    before = files(tmp_path)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)

    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    assert sort(tmp_path) == 0
    assert files(tmp_path) == before

    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    assert sort(tmp_path) == 0
    assert files(tmp_path) != before


def test_serve_refuses_a_library_inside_the_downloads_folder(tmp_path, capsys):
    (tmp_path / "dl" / "lib").mkdir(parents=True)
    code = main(["serve", "--downloads", str(tmp_path / "dl"), "--library", str(tmp_path / "dl" / "lib"),
                 "--token", "x", "--db", str(tmp_path / "db")])
    assert code == 2
    assert "separate folders" in capsys.readouterr().err


def test_run_reports_a_busy_journal(tmp_path, make_track, capsys):
    from seeksorter.cli import _locked

    make_track(tmp_path / "main" / "d" / "1.flac", tracknumber="1", title="One", **ALBUM)
    with _locked(tmp_path / "data" / "db"):
        assert sort(tmp_path, "--yes") == 1
    assert "already using this journal" in capsys.readouterr().err
    assert (tmp_path / "main" / "d" / "1.flac").is_file()
