"""Fixtures: tiny silent audio files, tagged per test. No real music is touched."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import mutagen
import pytest
from mutagen.flac import FLAC, Picture

_FORMATS = {"flac": [], "mp3": ["-c:a", "libmp3lame"], "m4a": ["-c:a", "aac"], "wav": []}


@pytest.fixture(scope="session")
def silent(tmp_path_factory) -> dict[str, Path]:
    """One 0.1 s silent file per format, generated once per test session."""
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is needed to generate test audio")
    out = tmp_path_factory.mktemp("silent")
    files = {}
    for ext, codec in _FORMATS.items():
        path = out / f"silent.{ext}"
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
             "-t", "0.1", *codec, str(path)],
            check=True,
        )
        files[ext] = path
    return files


@pytest.fixture
def make_track(silent):
    """make_track(path, art=False, **tags) copies a silent file of path's format and tags it."""

    def _make(path: Path, art: bool = False, **tags: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(silent[path.suffix.lstrip(".")], path)
        if tags:
            f = mutagen.File(path, easy=True)
            if f.tags is None:
                f.add_tags()
            for key, value in tags.items():
                if key == "releasetype" and path.suffix != ".flac":
                    key = "musicbrainz_albumtype"  # where Picard puts it in ID3 / MP4
                f[key] = value
            f.save()
        if art:
            f = FLAC(path)
            pic = Picture()
            pic.type, pic.mime, pic.data = 3, "image/png", b"\x89PNG fake"
            f.add_picture(pic)
            f.save()
        return path

    return _make
