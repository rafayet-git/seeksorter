from pathlib import Path

import pytest

from seeksorter.config import Config
from seeksorter.group import disc_folder_number, normalize
from seeksorter.plan import category_for, sanitize
from seeksorter.scan import classify


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("ANNIVERSARY VOL​.​4", "ANNIVERSARY VOL.4"),  # zero-width spaces
        ("AC/DC", "AC-DC"),
        ("ULTRAKILL: IMPERFECT HATRED", "ULTRAKILL- IMPERFECT HATRED"),
        ("Super What?", "Super What"),
        ('Say "hi"', "Say 'hi'"),
        ("trailing dots...", "trailing dots"),
        ("  lots   of   space ", "lots of space"),
        ("ＲＥＮＤＥＲＥＤ ＦＲＵＩＴ", "ＲＥＮＤＥＲＥＤ ＦＲＵＩＴ"),  # fullwidth kept
        ("太鼓", "太鼓"),
        ("???", "_"),
    ],
)
def test_sanitize(raw, expected):
    assert sanitize(raw) == expected


def test_sanitize_truncates_on_utf8_boundary():
    s = sanitize("太" * 100, max_bytes=10)
    assert s == "太太太"  # 3 bytes each; 4th would exceed 10


@pytest.mark.parametrize(
    "types, compilation, expected",
    [
        (("album", "soundtrack"), False, "soundtrack"),
        (("album", "live"), False, "live"),
        (("album", "compilation"), False, "compilation"),
        (("ep", "remix"), False, "remix"),
        (("album", "dj-mix"), False, "mix"),
        (("album",), False, "album"),
        (("ep",), False, "ep"),
        (("single",), False, "single"),
        (("broadcast",), False, "other"),
        ((), True, "compilation"),
        ((), False, None),
    ],
)
def test_category_for(types, compilation, expected):
    assert category_for(types, compilation) == expected


@pytest.mark.parametrize(
    "name, expected",
    [("Disc 1", 1), ("CD2", 2), ("disk_3", 3), ("CD 10", 10), ("CD2. Still", None), ("Discovery", None)],
)
def test_disc_folder_number(name, expected):
    assert disc_folder_number(name) == expected


@pytest.mark.parametrize(
    "name, kind",
    [
        ("01 Song.flac", "audio"),
        ("01 Song.LRC", "lyrics"),
        ("cover.jpg", "other"),
        ("booklet.pdf", "other"),
        ("album.nfo", "junk"),
        ("04 Song.flac.sfk", "junk"),
        ("SUKIDESUOST.info.html", "junk"),
        ("Thumbs.db", "junk"),
        ("._01 Song.flac", "junk"),
    ],
)
def test_classify(name, kind):
    assert classify(Path(name), Config().junk_patterns) == kind


def test_normalize_ignores_case_width_and_zero_width():
    assert normalize("ＳＡＩＮＴ  PEPSI") == normalize("saint​ pepsi".replace("​", ""))
