"""Plex & Jellyfin compliant file renaming, folder organization, and undo support.

Supports movies, TV episodes, specials, multi-episode files, optional provider
ID tags ({imdb-tt...} for Plex, [imdbid-tt...] for Jellyfin), release edition
tags, optional Movies/ & TV Shows/ library splitting, sidecar moving, collision
protection, and reversible undo manifests.
"""

from __future__ import annotations

import datetime
import json
import re
import secrets
import shutil
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from .paths import glob_escape

SIDECAR_EXTENSIONS = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup", ".nfo"}
VALID_NAMING_STYLES = ("standard", "plex", "jellyfin")
UNDO_MANIFEST_PREFIX = "media_rename_undo_"

# Characters unsafe on macOS / Windows / Linux / SMB shares
_ILLEGAL_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


def sanitize_filename(name: str) -> str:
    """Clean a title for cross-platform Plex/Jellyfin filesystem safety."""
    cleaned = unicodedata.normalize("NFC", name)
    cleaned = cleaned.replace(": ", " - ").replace(":", " - ")
    cleaned = _ILLEGAL_CHARS_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = cleaned.rstrip(". ")
    if not cleaned:
        return "Unknown"
    if cleaned.upper() in _WINDOWS_RESERVED_NAMES:
        cleaned = f"{cleaned}_"
    return cleaned


def _format_provider_tag(
    naming_style: str,
    imdb_id: Optional[str] = None,
    tvdb_id: Optional[str] = None,
    tmdb_id: Optional[str] = None,
) -> str:
    style = (naming_style or "standard").lower().strip()
    if style == "plex":
        if imdb_id:
            return f" {{imdb-{imdb_id}}}"
        if tvdb_id:
            return f" {{tvdb-{tvdb_id}}}"
        if tmdb_id:
            return f" {{tmdb-{tmdb_id}}}"
    elif style == "jellyfin":
        if imdb_id:
            return f" [imdbid-{imdb_id}]"
        if tvdb_id:
            return f" [tvdbid-{tvdb_id}]"
        if tmdb_id:
            return f" [tmdbid-{tmdb_id}]"
    return ""


def _format_edition_tag(naming_style: str, edition: str) -> str:
    clean_ed = sanitize_filename(edition) if edition else ""
    if not clean_ed or clean_ed == "Unknown":
        return ""
    style = (naming_style or "standard").lower().strip()
    if style == "plex":
        return f" {{edition-{clean_ed}}}"
    if style == "jellyfin":
        return f" - {clean_ed}"
    return f" {{edition-{clean_ed}}}"


def format_plex_jellyfin_target(
    output_root: Path,
    source_path: Path,
    media_type: str,
    title: str,
    year: Optional[int] = None,
    season: Optional[int] = None,
    episode: Optional[int] = None,
    episode_end: Optional[int] = None,
    episode_title: str = "",
    edition: str = "",
    imdb_id: Optional[str] = None,
    tvdb_id: Optional[str] = None,
    tmdb_id: Optional[str] = None,
    organize_folders: bool = True,
    naming_style: str = "standard",
    separate_libraries: bool = False,
) -> Path:
    """Compute the Plex & Jellyfin compliant destination path for any video file.

    Standard (universal Plex & Jellyfin):
      Movie:   <root>/<Movie (Year)>/<Movie (Year)>.<ext>
      TV Show: <root>/<Show (Year)>/Season 01/<Show (Year)> - S01E01 - <Episode Title>.<ext>

    Plex style (adds official provider ID & edition tags):
      Movie:   <root>/<Movie (Year)> {imdb-tt...}/<Movie (Year)> {imdb-tt...} {edition-...}.<ext>
      TV Show: <root>/<Show (Year)> {imdb-tt...}/Season 01/<Show (Year)> - S01E01 - <Episode Title>.<ext>

    Jellyfin style (adds official provider ID & edition tags):
      Movie:   <root>/<Movie (Year)> [imdbid-tt...]/<Movie (Year)> [imdbid-tt...] - <Edition>.<ext>
      TV Show: <root>/<Show (Year)> [imdbid-tt...]/Season 01/<Show (Year)> - S01E01 - <Episode Title>.<ext>
    """
    ext = source_path.suffix or ".mkv"
    safe_title = sanitize_filename(title)
    title_with_year = f"{safe_title} ({year})" if year else safe_title
    id_tag = _format_provider_tag(naming_style, imdb_id=imdb_id, tvdb_id=tvdb_id, tmdb_id=tmdb_id)

    if media_type == "episode" and season is not None and episode is not None:
        if episode_end is not None and episode_end > episode:
            code = f"S{season:02d}E{episode:02d}-E{episode_end:02d}"
        else:
            code = f"S{season:02d}E{episode:02d}"

        safe_ep = sanitize_filename(episode_title) if episode_title else ""
        if safe_ep and safe_ep.lower() not in {"untitled", "unknown"}:
            filename = f"{title_with_year} - {code} - {safe_ep}{ext}"
        else:
            filename = f"{title_with_year} - {code}{ext}"

        if organize_folders:
            base = output_root / "TV Shows" if separate_libraries else output_root
            show_folder = f"{title_with_year}{id_tag}"
            season_folder = f"Season {season:02d}"
            return base / show_folder / season_folder / filename
        return source_path.parent / filename

    # Movie
    edition_tag = _format_edition_tag(naming_style, edition)
    folder_name = f"{title_with_year}{id_tag}"
    filename = f"{title_with_year}{id_tag}{edition_tag}{ext}"
    if organize_folders:
        base = output_root / "Movies" if separate_libraries else output_root
        return base / folder_name / filename
    return source_path.parent / filename


@dataclass
class RenameAction:
    source: Path
    destination: Path
    media_type: str  # "movie" or "episode"
    display_label: str
    confidence: float
    margin: float
    match_method: str = "subtitle"  # "subtitle", "filename", "container", "quote"
    imdb_id: Optional[str] = None
    matched_phrases: List[str] = field(default_factory=list)
    sidecars: List[Tuple[Path, Path]] = field(default_factory=list)
    status: str = "planned"  # planned, already_organized, collision, skipped, applied, error
    note: str = ""


def find_matching_sidecars(source_video: Path, dest_video: Path) -> List[Tuple[Path, Path]]:
    """Find companion subtitle/metadata files next to source_video and compute target paths."""
    stem = source_video.stem
    parent = source_video.parent
    pairs: List[Tuple[Path, Path]] = []

    for candidate in parent.glob(f"{glob_escape(stem)}*"):
        if candidate == source_video or not candidate.is_file():
            continue
        ext = candidate.suffix.lower()
        if ext not in SIDECAR_EXTENSIONS:
            continue
        suffix_rest = candidate.name[len(stem) :]
        if not suffix_rest.startswith("."):
            continue
        target = dest_video.parent / f"{dest_video.stem}{suffix_rest}"
        pairs.append((candidate, target))
    return pairs


def plan_renames(actions: List[RenameAction]) -> List[RenameAction]:
    """Detect already-organized files and destination collisions before executing."""
    claimed: Dict[Path, RenameAction] = {}

    indexed = sorted(enumerate(actions), key=lambda item: item[1].confidence, reverse=True)
    for _, act in indexed:
        if act.status != "planned":
            continue
        src_res = act.source.resolve()
        dst_res = act.destination.resolve()

        if src_res == dst_res:
            act.status = "already_organized"
            act.note = "Already at target Plex/Jellyfin path"
            claimed[dst_res] = act
            continue

        if dst_res in claimed:
            other = claimed[dst_res]
            act.status = "collision"
            act.note = f"Duplicate match with {other.source.name} (skipped to avoid overwrite)"
            continue

        if act.destination.exists():
            act.status = "collision"
            act.note = "Target file already exists on disk (skipped to avoid overwrite)"
            continue

        act.sidecars = find_matching_sidecars(act.source, act.destination)
        claimed[dst_res] = act

    return actions


def execute_renames(
    actions: List[RenameAction],
    copy_mode: bool = False,
    undo_dir: Optional[Path] = None,
    cleanup_empty_dirs_under: Optional[Path] = None,
) -> Tuple[int, Optional[Path]]:
    """Execute planned rename/move/copy actions and write a reversible undo manifest."""
    applied_records: List[Dict[str, str]] = []
    applied_count = 0
    touched_source_dirs: Set[Path] = set()

    for act in actions:
        if act.status != "planned":
            continue
        try:
            act.destination.parent.mkdir(parents=True, exist_ok=True)
            if copy_mode:
                shutil.copy2(str(act.source), str(act.destination))
            else:
                shutil.move(str(act.source), str(act.destination))
                touched_source_dirs.add(act.source.parent)

            applied_records.append(
                {
                    "mode": "copy" if copy_mode else "move",
                    "source": str(act.source.resolve()),
                    "destination": str(act.destination.resolve()),
                }
            )

            for sc_src, sc_dst in act.sidecars:
                if sc_dst.exists():
                    continue
                sc_dst.parent.mkdir(parents=True, exist_ok=True)
                if copy_mode:
                    shutil.copy2(str(sc_src), str(sc_dst))
                else:
                    shutil.move(str(sc_src), str(sc_dst))
                applied_records.append(
                    {
                        "mode": "copy" if copy_mode else "move",
                        "source": str(sc_src.resolve()),
                        "destination": str(sc_dst.resolve()),
                    }
                )

            act.status = "applied"
            applied_count += 1
        except Exception as exc:
            act.status = "error"
            act.note = str(exc)

    manifest_path: Optional[Path] = None
    if applied_records and undo_dir is not None:
        undo_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        suffix = secrets.token_hex(3)
        manifest_path = undo_dir / f"{UNDO_MANIFEST_PREFIX}{stamp}_{suffix}.json"
        payload = {
            "created_at": datetime.datetime.now().isoformat(),
            "operations": applied_records,
        }
        manifest_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    if cleanup_empty_dirs_under is not None and not copy_mode:
        root_res = cleanup_empty_dirs_under.resolve()
        _prune_empty_dirs(touched_source_dirs, root_res)

    return applied_count, manifest_path


def _prune_empty_dirs(dirs: Set[Path], stop_at: Path) -> None:
    """Remove empty directories up to (but never including) stop_at."""
    for d in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
        cur = d.resolve()
        while cur != stop_at and stop_at in cur.parents:
            try:
                if any(cur.iterdir()):
                    break
                cur.rmdir()
            except OSError:
                break
            cur = cur.parent


def undo_from_manifest(manifest_path: Path) -> Tuple[int, List[str]]:
    """Revert a previous apply run using its JSON undo manifest."""
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    ops = data.get("operations") or []
    reverted = 0
    errors: List[str] = []

    for op in reversed(ops):
        mode = op.get("mode", "move")
        src = Path(op["source"])
        dst = Path(op["destination"])
        try:
            if not dst.exists():
                errors.append(f"Missing destination file, cannot revert: {dst}")
                continue
            if mode == "copy":
                dst.unlink()
                reverted += 1
            else:
                if src.exists():
                    errors.append(f"Original path already occupied, skipped: {src}")
                    continue
                src.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(dst), str(src))
                reverted += 1
        except Exception as exc:
            errors.append(f"Failed reverting {dst} -> {src}: {exc}")

    return reverted, errors
