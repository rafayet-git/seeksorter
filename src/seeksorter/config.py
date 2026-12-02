"""Settings. Hard-coded defaults for now; config.yml support comes later."""

from __future__ import annotations

from dataclasses import dataclass, field

AUDIO_EXTS = frozenset(
    {"flac", "mp3", "m4a", "mp4", "aac", "ogg", "oga", "opus", "wav", "aiff", "aif", "wma", "ape", "wv"}
)
LYRICS_EXTS = frozenset({"lrc"})
# Formats whose tags can't be written reliably; albums containing them go to review.
UNTAGGABLE_EXTS = frozenset({"wav"})

# Release category -> folder name inside an artist folder.
DEFAULT_CATEGORY_FOLDERS: dict[str, str] = {
    "album": "Albums",
    "ep": "EPs",
    "single": "Singles",
    "compilation": "Compilations",
    "soundtrack": "Soundtracks",
    "live": "Live",
    "remix": "Remixes",
    "mix": "Mixes",
    "other": "Other",
}


@dataclass(frozen=True)
class Config:
    category_folders: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_CATEGORY_FOLDERS))
