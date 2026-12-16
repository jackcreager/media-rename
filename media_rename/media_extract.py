"""Unified multi-format media subtitle & container metadata extractor.

Supports all common Plex & Jellyfin video containers:
  - Matroska / WebM (.mkv, .webm): Pure-Python EBML text subtitles, Segment title,
    and Blu-ray PGS (S_HDMV/PGS) OCR.
  - MP4 / M4V / MOV (.mp4, .m4v, .mov): Pure-Python ISO BMFF timed-text subtitles
    (tx3g, text, wvtt) and iTunes/QuickTime metadata atoms.
  - Any video format (.avi, .ts, .m2ts, .wmv, .mpg, .flv, .vob, etc.):
    Companion sidecar subtitles (.srt, .ass, .ssa, .vtt) and optional ffmpeg/ffprobe
    extraction fallback if installed on PATH.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

from .ebml_mkv import (
    SubtitleTrack,
    clean_subtitle_cue,
    extract_mkv_pgs_subtitles,
    extract_mkv_text_subtitles,
    select_best_subtitle_track,
)
from .mp4_parser import extract_mp4_subtitles_and_metadata
from .paths import MATROSKA_EXTENSIONS, MP4_EXTENSIONS, glob_escape


@dataclass
class ContainerMetadata:
    title: str = ""
    show_name: str = ""
    year: Optional[int] = None
    season: Optional[int] = None
    episode: Optional[int] = None
    media_type: str = ""  # "movie", "episode", or ""

    @property
    def is_empty(self) -> bool:
        return not (self.title or self.show_name)


@dataclass
class MediaExtractionResult:
    container: str = ""
    lines: List[str] = field(default_factory=list)
    source: str = ""
    selected_track: Optional[SubtitleTrack] = None
    all_subtitle_tracks: List[SubtitleTrack] = field(default_factory=list)
    container_metadata: ContainerMetadata = field(default_factory=ContainerMetadata)
    error: Optional[str] = None

    @property
    def full_text(self) -> str:
        return "\n".join(self.lines)


def parse_srt_or_vtt_file(path: Path, max_cues: int = 200) -> List[str]:
    """Parse an external .srt, .vtt, or .ass/.ssa subtitle file into clean dialogue lines."""
    raw = None
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            raw = path.read_text(encoding=enc)
            break
        except UnicodeDecodeError:
            continue
    if raw is None:
        raw = path.read_text(encoding="utf-8", errors="replace")

    ext = path.suffix.lower()
    lines: List[str] = []

    if ext in {".ass", ".ssa"}:
        for raw_line in raw.splitlines():
            if raw_line.startswith("Dialogue:"):
                payload = raw_line[len("Dialogue:") :].strip()
                parts = payload.split(",", 9)
                if len(parts) == 10:
                    lines.extend(clean_subtitle_cue(parts[9], "S_TEXT/UTF8"))
            if len(lines) >= max_cues:
                break
        return lines[:max_cues]

    for raw_line in raw.splitlines():
        s = raw_line.strip()
        if not s:
            continue
        if s.upper() == "WEBVTT" or s.isdigit():
            continue
        if "-->" in s:
            continue
        lines.extend(clean_subtitle_cue(s, "S_TEXT/UTF8"))
        if len(lines) >= max_cues:
            break
    return lines[:max_cues]


def find_sidecar_subtitle(video_path: Path, preferred_lang: str = "eng") -> Optional[Path]:
    """Look for a companion .srt/.ass/.ssa/.vtt file next to any video file."""
    stem = video_path.stem
    parent = video_path.parent
    pref = preferred_lang.lower().strip()
    pref_short = pref[:2]

    candidates: List[Tuple[int, Path]] = []
    for ext in (".srt", ".ass", ".ssa", ".vtt"):
        exact = parent / f"{stem}{ext}"
        if exact.is_file():
            candidates.append((3, exact))
        for p in parent.glob(f"{glob_escape(stem)}.*{ext}"):
            if not p.is_file():
                continue
            name_low = p.name.lower()
            if f".{pref}." in name_low or f".{pref_short}." in name_low:
                score = 2 if "forced" not in name_low else 0
            else:
                score = 1
            candidates.append((score, p))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _probe_subtitle_tracks_ffprobe(video_path: Path) -> List[SubtitleTrack]:
    """Use ffprobe (if installed) to inspect subtitle streams in any video container."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return []
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "s",
                "-show_entries",
                "stream=index,codec_name:stream_disposition=default,forced:stream_tags=language,title",
                "-of",
                "json",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if proc.returncode != 0:
            return []
        data = json.loads(proc.stdout or "{}")
        tracks: List[SubtitleTrack] = []
        for idx, st in enumerate(data.get("streams") or []):
            tags = st.get("tags") or {}
            disp = st.get("disposition") or {}
            tracks.append(
                SubtitleTrack(
                    track_number=idx,
                    codec_id=str(st.get("codec_name") or "unknown"),
                    language=str(tags.get("language") or "und").lower(),
                    name=str(tags.get("title") or ""),
                    flag_default=bool(disp.get("default")),
                    flag_forced=bool(disp.get("forced")),
                )
            )
        return tracks
    except Exception:
        return []


def extract_subtitles_ffmpeg(
    video_path: Path,
    preferred_lang: str = "eng",
    max_cues: int = 200,
) -> MediaExtractionResult:
    """Optional fallback using ffmpeg/ffprobe for any video format."""
    ext = video_path.suffix.lower().lstrip(".")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return MediaExtractionResult(
            container=ext, source="ffmpeg", error="ffmpeg is not installed on PATH."
        )

    probed_tracks = _probe_subtitle_tracks_ffprobe(video_path)
    best_track = select_best_subtitle_track(probed_tracks, preferred_lang=preferred_lang) if probed_tracks else None
    stream_spec = f"0:s:{best_track.track_number}" if best_track is not None else "0:s:0"

    with tempfile.NamedTemporaryFile(suffix=".srt", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        cmd = [
            ffmpeg,
            "-y",
            "-v",
            "error",
            "-i",
            str(video_path),
            "-map",
            stream_spec,
            "-c:s",
            "srt",
            str(tmp_path),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if proc.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size == 0:
            err = proc.stderr.strip() or "ffmpeg could not extract a text subtitle track."
            return MediaExtractionResult(
                container=ext,
                source="ffmpeg",
                all_subtitle_tracks=probed_tracks,
                error=err,
            )
        lines = parse_srt_or_vtt_file(tmp_path, max_cues=max_cues)
        return MediaExtractionResult(
            container=ext,
            lines=lines,
            source="ffmpeg",
            selected_track=best_track,
            all_subtitle_tracks=probed_tracks,
        )
    except Exception as exc:
        return MediaExtractionResult(container=ext, source="ffmpeg", error=str(exc))
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def extract_media_info(
    video_path: Path,
    preferred_lang: str = "eng",
    max_cues: int = 200,
    extractor: str = "auto",
) -> MediaExtractionResult:
    """Extract subtitle dialogue lines and embedded container metadata from any video file.

    extractor:
      - "auto": Container-native pure-Python extraction (MKV/WebM EBML, MP4/M4V/MOV ISO BMFF),
                then companion sidecar (.srt/.ass/.ssa/.vtt), then Blu-ray PGS OCR (MKV),
                then ffmpeg if installed.
      - "builtin": Pure-Python container extractors (plus PGS OCR for MKV) only.
      - "ffmpeg": ffmpeg CLI only.
    """
    ext = video_path.suffix.lower()
    container = ext.lstrip(".")

    if extractor == "ffmpeg":
        return extract_subtitles_ffmpeg(video_path, preferred_lang=preferred_lang, max_cues=max_cues)

    result = MediaExtractionResult(container=container)

    # 1. Container-native pure-Python extraction
    if ext in MATROSKA_EXTENSIONS:
        mkv_res = extract_mkv_text_subtitles(video_path, preferred_lang=preferred_lang, max_cues=max_cues)
        result.all_subtitle_tracks = mkv_res.all_subtitle_tracks
        result.selected_track = mkv_res.selected_track
        result.source = mkv_res.source
        result.error = mkv_res.error
        if mkv_res.segment_title:
            result.container_metadata.title = mkv_res.segment_title
        if mkv_res.lines:
            result.lines = mkv_res.lines
            return result
    elif ext in MP4_EXTENSIONS:
        mp4_res = extract_mp4_subtitles_and_metadata(
            video_path, preferred_lang=preferred_lang, max_cues=max_cues
        )
        result.all_subtitle_tracks = mp4_res.all_subtitle_tracks
        result.selected_track = mp4_res.selected_track
        result.source = mp4_res.source
        result.error = mp4_res.error
        result.container_metadata = ContainerMetadata(
            title=mp4_res.metadata.title,
            show_name=mp4_res.metadata.show_name,
            year=mp4_res.metadata.year,
            season=mp4_res.metadata.season,
            episode=mp4_res.metadata.episode,
            media_type=mp4_res.metadata.media_type,
        )
        if mp4_res.lines:
            result.lines = mp4_res.lines
            return result

    # 2. Companion sidecar subtitles (instant, zero dependencies, works for ALL video formats)
    if extractor != "builtin":
        sidecar = find_sidecar_subtitle(video_path, preferred_lang=preferred_lang)
        if sidecar:
            lines = parse_srt_or_vtt_file(sidecar, max_cues=max_cues)
            if lines:
                result.lines = lines
                result.source = f"sidecar:{sidecar.name}"
                result.error = None
                return result

    # 3. Built-in Blu-ray PGS (S_HDMV/PGS) bitmap decoding + OS-native OCR (for MKV/WebM)
    if ext in MATROSKA_EXTENSIONS:
        has_pgs = any(t.codec_id.upper() == "S_HDMV/PGS" for t in result.all_subtitle_tracks)
        if has_pgs:
            pgs_res = extract_mkv_pgs_subtitles(
                video_path,
                preferred_lang=preferred_lang,
                max_bitmaps=min(40, max(16, max_cues // 5)),
            )
            result.selected_track = pgs_res.selected_track
            if pgs_res.lines:
                result.lines = pgs_res.lines
                result.source = pgs_res.source
                result.error = None
                return result
            result.error = pgs_res.error

    if extractor == "builtin":
        if not result.error and not result.lines:
            result.error = f"No built-in subtitle extractor for .{container} containers."
        return result

    # 4. Optional ffmpeg fallback for AVI, TS, M2TS, WMV, or unhandled codecs
    if shutil.which("ffmpeg"):
        ff_res = extract_subtitles_ffmpeg(video_path, preferred_lang=preferred_lang, max_cues=max_cues)
        if ff_res.lines:
            result.lines = ff_res.lines
            result.source = ff_res.source
            result.selected_track = ff_res.selected_track
            if not result.all_subtitle_tracks:
                result.all_subtitle_tracks = ff_res.all_subtitle_tracks
            result.error = None
            return result
        if not result.all_subtitle_tracks and ff_res.all_subtitle_tracks:
            result.all_subtitle_tracks = ff_res.all_subtitle_tracks

    if not result.error and not result.lines:
        result.error = (
            f"No embedded or sidecar text subtitles found for .{container} file "
            "(filename/metadata matching can still identify this file)."
        )
    return result
