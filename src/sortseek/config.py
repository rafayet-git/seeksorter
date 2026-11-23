"""Settings. Hard-coded defaults for now; config.yml support comes later."""

from __future__ import annotations

from dataclasses import dataclass, field

AUDIO_EXTS = frozenset(
    {"flac", "mp3", "m4a", "mp4", "aac", "ogg", "oga", "opus", "wav", "aiff", "aif", "wma", "ape", "wv"}
)
LYRICS_EXTS = frozenset({"lrc"})
# Formats whose tags can't be written reliably; albums containing them go to review.
UNTAGGABLE_EXTS = frozenset({"wav"})

# Matched case-insensitively against the file name (fnmatch syntax).
DEFAULT_JUNK_PATTERNS: tuple[str, ...] = (
    "*.sfk",
    "*.nfo",
    "*.html",
    "*.htm",
    "*.url",
    "thumbs.db",
    "desktop.ini",
    ".ds_store",
    "._*", 
)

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
    junk_patterns: tuple[str, ...] = DEFAULT_JUNK_PATTERNS
    category_folders: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_CATEGORY_FOLDERS))
    various_artists: str = "Various Artists"
