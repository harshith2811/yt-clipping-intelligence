"""
Where burned-in captions find their fonts.

Caption styles name the open-licence fonts shipped in ``data/fonts`` (Anton,
Archivo Black, Roboto...). libass only sees them if the subtitles filter is
given ``fontsdir``; without it Windows silently fell back to system fonts and
Linux to whatever fontconfig had. The Docker image also installs the same
fonts system-wide, so either path renders identically.
"""

from __future__ import annotations

import os
from functools import lru_cache
from typing import Optional

_REPO_FONTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "data", "fonts"))


def _has_fonts(path: Optional[str]) -> bool:
    if not path or not os.path.isdir(path):
        return False
    try:
        return any(name.lower().endswith((".ttf", ".otf")) for name in os.listdir(path))
    except OSError:
        return False


@lru_cache(maxsize=8)
def _resolve(env_value: Optional[str], cwd: str) -> Optional[str]:
    for candidate in (env_value, os.path.join(cwd, "data", "fonts"), _REPO_FONTS):
        if _has_fonts(candidate):
            return os.path.abspath(candidate)  # type: ignore[arg-type]
    return None


def caption_fonts_dir() -> Optional[str]:
    """The shipped caption fonts folder, or None when it is not on disk."""
    return _resolve(os.environ.get("YTC_FONTS_DIR"), os.getcwd())


def _escape(path: str) -> str:
    norm = path.replace("\\", "/").replace(":", "\\:").replace("'", "'\\''")
    return norm.replace("[", "\\[").replace("]", "\\]")


def fontsdir_option() -> str:
    """``:fontsdir='...'`` for a subtitles filter, or "" when no fonts folder exists."""
    folder = caption_fonts_dir()
    return f":fontsdir='{_escape(folder)}'" if folder else ""


__all__ = ["caption_fonts_dir", "fontsdir_option"]
