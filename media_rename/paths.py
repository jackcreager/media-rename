"""Cross-platform application directories and multi-format video file discovery."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Iterable, List, Optional, Set

# Broad set of video container extensions supported by Plex & Jellyfin
VIDEO_EXTENSIONS: Set[str] = {
    ".mkv",
    ".mp4",
    ".m4v",
    ".mov",
    ".avi",
    ".webm",
    ".ts",
    ".m2ts",
    ".mts",
    ".mpg",
    ".mpeg",
    ".wmv",
    ".flv",
    ".ogv",
    ".vob",
    ".divx",
}

MATROSKA_EXTENSIONS: Set[str] = {".mkv", ".webm"}
MP4_EXTENSIONS: Set[str] = {".mp4", ".m4v", ".mov"}

APP_NAME = "media-rename"


def default_cache_dir() -> Path:
    """Return the platform-appropriate user cache directory (outside the repo)."""
    env_override = os.environ.get("MEDIA_RENAME_CACHE_DIR")
    if env_override:
        return Path(env_override).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / APP_NAME
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / APP_NAME / "cache"
    xdg = os.environ.get("XDG_CACHE_HOME")
    return (Path(xdg).expanduser() if xdg else Path.home() / ".cache") / APP_NAME


def default_state_dir() -> Path:
    """Return the platform-appropriate user state directory for undo manifests."""
    env_override = os.environ.get("MEDIA_RENAME_STATE_DIR")
    if env_override:
        return Path(env_override).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / APP_NAME / "state"
    xdg = os.environ.get("XDG_STATE_HOME")
    return (Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state") / APP_NAME


def default_cache_db_path() -> Path:
    return default_cache_dir() / "cache.db"


def default_undo_dir() -> Path:
    return default_state_dir() / "undo"


def glob_escape(text: str) -> str:
    """Escape glob special characters in a literal filename prefix."""
    return re.sub(r"([*?\[\]])", r"[\1]", text)


def normalize_extensions(extensions: Optional[Iterable[str]] = None) -> Set[str]:
    if extensions is None:
        return set(VIDEO_EXTENSIONS)
    out: Set[str] = set()
    for ext in extensions:
        clean = ext.strip().lower()
        if not clean:
            continue
        if not clean.startswith("."):
            clean = "." + clean
        out.add(clean)
    return out or set(VIDEO_EXTENSIONS)


def is_video_file(path: Path, extensions: Optional[Set[str]] = None) -> bool:
    if not path.is_file() or path.name.startswith("._") or path.name.startswith("."):
        return False
    allowed = extensions if extensions is not None else VIDEO_EXTENSIONS
    return path.suffix.lower() in allowed


def discover_video_files(
    input_path: Path,
    recursive: bool = True,
    extensions: Optional[Iterable[str]] = None,
) -> List[Path]:
    """Find all supported video files under input_path (single file or directory)."""
    allowed = normalize_extensions(extensions)
    if input_path.is_file():
        return [input_path] if is_video_file(input_path, allowed) else []

    files: List[Path] = []
    seen: Set[Path] = set()

    iterator = input_path.rglob("*") if recursive else input_path.iterdir()
    for entry in iterator:
        try:
            if not is_video_file(entry, allowed):
                continue
            res = entry.resolve()
        except OSError:
            continue
        if res not in seen:
            seen.add(res)
            files.append(entry)

    files.sort(key=lambda p: str(p).lower())
    return files
