"""Zero-dependency local HTTP server & JSON API for the Media Rename browser UI."""

from __future__ import annotations

import datetime
import json
import mimetypes
import os
import secrets
import string
import sys
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .cache import MediaCache
from .filename_parser import parse_media_filename
from .http_client import (
    PoliteHttpClient,
    RateLimitBudgetExceeded,
    RateLimitConfig,
    RemoteRateLimitedError,
)
from .identifier import IdentifyConfig, identify_media_batch, parse_season_filter
from .matcher import select_distinctive_quotes
from .media_extract import extract_media_info
from .metadata import MovieMetadataClient, TVMazeClient
from .paths import (
    VIDEO_EXTENSIONS,
    default_cache_db_path,
    default_undo_dir,
    discover_video_files,
    is_video_file,
)
from .renamer import (
    UNDO_MANIFEST_PREFIX,
    VALID_NAMING_STYLES,
    RenameAction,
    execute_renames,
    format_plex_jellyfin_target,
    plan_renames,
    undo_from_manifest,
)

WEB_ASSETS_DIR = Path(__file__).resolve().parent / "web"
BROWSE_ROOTS_SENTINEL = "__ROOTS__"


def list_system_roots() -> List[Dict[str, str]]:
    """Return browsable drive/mount roots across Windows, macOS, and Linux."""
    roots: List[Dict[str, str]] = []
    if os.name == "nt":
        drive_type_names = {
            2: "Removable",
            3: "Local Disk",
            4: "Network Drive",
            5: "CD/DVD",
            6: "RAM Disk",
        }
        bitmask = 0
        get_drive_type = None
        try:
            import ctypes

            bitmask = int(ctypes.windll.kernel32.GetLogicalDrives())
            get_drive_type = ctypes.windll.kernel32.GetDriveTypeW
        except Exception:
            bitmask = 0

        for idx, letter in enumerate(string.ascii_uppercase):
            drive_path = f"{letter}:\\"
            present = bool(bitmask & (1 << idx)) if bitmask else os.path.exists(drive_path)
            if not present:
                continue
            label = drive_path
            if get_drive_type is not None:
                try:
                    dtype = int(get_drive_type(drive_path))
                    kind = drive_type_names.get(dtype)
                    if kind:
                        label = f"{drive_path} ({kind})"
                except Exception:
                    pass
            roots.append({"name": label, "path": drive_path, "kind": "drive"})
        return roots

    roots.append({"name": f"Home ({Path.home()})", "path": str(Path.home()), "kind": "drive"})
    if sys.platform == "darwin":
        vol_dir = Path("/Volumes")
        try:
            if vol_dir.is_dir():
                roots.append({"name": "/Volumes (All Drives & Network)", "path": "/Volumes", "kind": "drive"})
                for entry in sorted(vol_dir.iterdir(), key=lambda p: p.name.lower()):
                    try:
                        if entry.is_dir() and not entry.name.startswith("."):
                            roots.append({"name": entry.name, "path": str(entry), "kind": "drive"})
                    except OSError:
                        continue
        except OSError:
            pass
    else:
        for mount in ("/mnt", "/media"):
            try:
                if Path(mount).is_dir():
                    roots.append({"name": mount, "path": mount, "kind": "drive"})
            except OSError:
                continue
    roots.append({"name": "/ (Root)", "path": "/", "kind": "drive"})
    return roots


def browse_directory(raw_dir: Optional[str]) -> Dict[str, Any]:
    """Browse a local directory, Windows drive, UNC network share, or virtual roots list.

    Returns both subdirectories and supported video files directly inside the folder
    so users can select either a whole folder or a single video file without typing.
    """
    platform_name = "windows" if os.name == "nt" else ("macos" if sys.platform == "darwin" else "linux")
    req = (raw_dir or "").strip()

    if req == BROWSE_ROOTS_SENTINEL:
        roots = list_system_roots()
        return {
            "current": "",
            "display_current": "Drives & Network Locations",
            "parent": None,
            "is_roots": True,
            "platform": platform_name,
            "directories": roots,
            "files": [],
            "video_count_direct": 0,
            "selected_file": None,
            "error": None,
        }

    selected_file: Optional[str] = None
    if not req:
        target = Path.home()
    else:
        if os.name == "nt" and len(req) == 2 and req[1] == ":" and req[0].isalpha():
            req = req + "\\"
        target = Path(req).expanduser()

    try:
        if target.exists() and target.is_file():
            selected_file = str(target.resolve())
            target = target.parent
        exists_dir = target.exists() and target.is_dir()
    except OSError:
        exists_dir = False

    if not exists_dir:
        if req:
            return {
                "current": req,
                "display_current": req,
                "parent": BROWSE_ROOTS_SENTINEL,
                "is_roots": False,
                "platform": platform_name,
                "directories": [],
                "files": [],
                "video_count_direct": 0,
                "selected_file": None,
                "error": (
                    f"Folder not found or unreachable: {req}. "
                    "Check the path, drive letter, or network share."
                ),
            }
        target = Path.home()

    try:
        resolved = target.resolve()
        current_str = str(resolved)
    except OSError:
        resolved = target
        current_str = str(target)

    dirs: List[Dict[str, str]] = []
    files: List[Dict[str, Any]] = []
    error_msg: Optional[str] = None
    try:
        entries = sorted(resolved.iterdir(), key=lambda p: p.name.lower())
        for entry in entries:
            if entry.name.startswith("."):
                continue
            try:
                if entry.is_dir():
                    dirs.append({"name": entry.name, "path": str(entry), "kind": "dir"})
                elif is_video_file(entry):
                    try:
                        size_mb = round(entry.stat().st_size / (1024 * 1024), 1)
                    except OSError:
                        size_mb = 0.0
                    files.append(
                        {
                            "name": entry.name,
                            "path": str(entry),
                            "kind": "file",
                            "ext": entry.suffix.lower().lstrip(".").upper(),
                            "size_mb": size_mb,
                        }
                    )
            except OSError:
                continue
    except PermissionError:
        error_msg = "Permission denied reading this directory."
    except OSError as exc:
        error_msg = f"Could not read directory: {exc}"

    parent: Optional[str] = str(resolved.parent) if resolved.parent != resolved else BROWSE_ROOTS_SENTINEL

    return {
        "current": current_str,
        "display_current": current_str,
        "parent": parent,
        "is_roots": False,
        "platform": platform_name,
        "directories": dirs,
        "files": files,
        "video_count_direct": len(files),
        "selected_file": selected_file,
        "error": error_msg,
    }


class JobCancelledError(Exception):
    """Raised when a user cancels an active scan job."""


@dataclass
class ScanJob:
    job_id: str
    status: str = "running"  # running, done, error, cancelled
    created_at: float = field(default_factory=time.time)
    phase: str = "Initializing..."
    logs: List[str] = field(default_factory=list)
    total_files_found: int = 0
    batch_files_count: int = 0
    requests_made: int = 0
    cache_hits: int = 0
    daily_requests_used: int = 0
    stop_reason: Optional[str] = None
    error: Optional[str] = None
    input_root: str = ""
    output_root: str = ""
    naming_style: str = "standard"
    organize_folders: bool = True
    separate_libraries: bool = False
    preserve_edition: bool = True
    actions: List[RenameAction] = field(default_factory=list)
    failures: List[Dict[str, str]] = field(default_factory=list)
    cancel_event: threading.Event = field(default_factory=threading.Event)

    def log(self, message: str) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self.logs.append(f"[{ts}] {message}")

    def serialize_actions(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        in_root = Path(self.input_root) if self.input_root else None
        out_root = Path(self.output_root) if self.output_root else None
        for idx, act in enumerate(self.actions):
            try:
                rel_src = str(act.source.relative_to(in_root)) if in_root else act.source.name
            except ValueError:
                rel_src = str(act.source)
            try:
                rel_dst = str(act.destination.relative_to(out_root)) if out_root else act.destination.name
            except ValueError:
                rel_dst = str(act.destination)
            out.append(
                {
                    "index": idx,
                    "source": str(act.source),
                    "source_rel": rel_src,
                    "destination": str(act.destination),
                    "destination_rel": rel_dst,
                    "media_type": act.media_type,
                    "match_method": act.match_method,
                    "imdb_id": act.imdb_id,
                    "display_label": act.display_label,
                    "confidence": round(act.confidence, 4),
                    "margin": round(act.margin, 4),
                    "matched_phrases": act.matched_phrases,
                    "sidecar_count": len(act.sidecars),
                    "status": act.status,
                    "note": act.note,
                }
            )
        return out

    def to_dict(self) -> Dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "phase": self.phase,
            "logs": list(self.logs[-200:]),
            "total_files_found": self.total_files_found,
            "batch_files_count": self.batch_files_count,
            "requests_made": self.requests_made,
            "cache_hits": self.cache_hits,
            "daily_requests_used": self.daily_requests_used,
            "stop_reason": self.stop_reason,
            "error": self.error,
            "input_root": self.input_root,
            "output_root": self.output_root,
            "actions": self.serialize_actions(),
            "failures": list(self.failures),
        }


class WebAppState:
    """Shared thread-safe application state for the local web UI server."""

    def __init__(self, cache_db_path: Path, undo_dir: Optional[Path] = None):
        self.cache_db_path = Path(cache_db_path).expanduser().resolve()
        self.undo_dir = Path(undo_dir).expanduser().resolve() if undo_dir else default_undo_dir().resolve()
        self.csrf_token = secrets.token_hex(24)
        self._lock = threading.Lock()
        self.jobs: Dict[str, ScanJob] = {}
        with MediaCache(self.cache_db_path):
            pass

    def get_stats(self) -> Dict[str, Any]:
        with MediaCache(self.cache_db_path) as cache:
            stats = cache.get_stats()
        stats["undo_manifests"] = self.list_undo_manifests()
        stats["default_browse_dir"] = str(Path.home())
        stats["supported_extensions"] = sorted(VIDEO_EXTENSIONS)
        stats["platform"] = "windows" if os.name == "nt" else ("macos" if sys.platform == "darwin" else "linux")
        return stats

    def list_undo_manifests(self) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        if not self.undo_dir.exists():
            return results
        for p in sorted(self.undo_dir.glob(f"{UNDO_MANIFEST_PREFIX}*.json"), reverse=True)[:25]:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                ops = data.get("operations") or []
                results.append(
                    {
                        "name": p.name,
                        "path": str(p),
                        "created_at": data.get("created_at", ""),
                        "operation_count": len(ops),
                    }
                )
            except Exception:
                continue
        return results

    def start_scan_job(self, params: Dict[str, Any]) -> ScanJob:
        job_id = uuid.uuid4().hex[:12]
        job = ScanJob(job_id=job_id)
        with self._lock:
            self.jobs[job_id] = job
        thread = threading.Thread(target=self._run_scan_job, args=(job, params), daemon=True)
        thread.start()
        return job

    def get_job(self, job_id: str) -> Optional[ScanJob]:
        with self._lock:
            return self.jobs.get(job_id)

    def search_titles(
        self,
        media_type: str,
        query: str,
        year: Optional[int] = None,
        daily_limit: int = 150,
        offline: bool = False,
    ) -> Dict[str, Any]:
        """Interactive partial-title search for movies or TV series (diacritic-insensitive)."""
        q = query.strip()
        if len(q) < 2:
            return {"results": [], "error": None}

        mtype = media_type.strip().lower()
        results: List[Dict[str, Any]] = []
        with MediaCache(self.cache_db_path) as cache:
            http = PoliteHttpClient(
                cache=cache,
                config=RateLimitConfig(
                    delay_seconds=0.3,
                    jitter_seconds=0.0,
                    max_requests_per_run=10,
                    daily_limit=max(0, daily_limit),
                ),
                offline=offline,
            )
            if mtype == "series":
                client = TVMazeClient(http)
                for show in client.search_shows(q, limit=10):
                    results.append(
                        {
                            "media_type": "episode",
                            "title": show.name,
                            "year": show.year,
                            "imdb_id": show.imdb_id or "",
                            "tvdb_id": show.tvdb_id or "",
                        }
                    )
            else:
                client = MovieMetadataClient(http)
                for movie in client.search_movies(q, year=year, limit=10):
                    results.append(
                        {
                            "media_type": "movie",
                            "title": movie.title,
                            "year": movie.year,
                            "imdb_id": movie.imdb_id or "",
                            "tvdb_id": "",
                        }
                    )
            stats = cache.get_stats()
        return {"results": results, "requests_today": stats["requests_today"]}

    def assign_manual_match(self, job: ScanJob, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Assign a user-chosen movie or TV episode match to a file from a completed job."""
        raw_file = str(payload.get("file_path") or "").strip()
        if not raw_file:
            raise ValueError("file_path is required")
        video = Path(raw_file).expanduser().resolve()
        if not video.is_file():
            raise ValueError(f"Video file not found: {video}")

        media_type = str(payload.get("media_type") or "movie").strip().lower()
        title = str(payload.get("title") or "").strip()
        if not title:
            raise ValueError("title is required")

        raw_year = str(payload.get("year") or "").strip()
        year = int(raw_year) if raw_year.isdigit() else None
        imdb_id = str(payload.get("imdb_id") or "").strip() or None
        tvdb_id = str(payload.get("tvdb_id") or "").strip() or None
        edition = str(payload.get("edition") or "").strip()

        season: Optional[int] = None
        episode: Optional[int] = None
        episode_title = str(payload.get("episode_title") or "").strip()

        if media_type == "episode":
            raw_s = str(payload.get("season") if payload.get("season") is not None else "").strip()
            raw_e = str(payload.get("episode") if payload.get("episode") is not None else "").strip()
            if not raw_s.isdigit() or not raw_e.isdigit():
                raise ValueError("season and episode numbers are required for a TV episode match")
            season = int(raw_s)
            episode = int(raw_e)
            if not episode_title:
                # Best-effort lookup of canonical episode title from TVmaze cache/API
                try:
                    with MediaCache(self.cache_db_path) as cache:
                        http = PoliteHttpClient(
                            cache=cache,
                            config=RateLimitConfig(delay_seconds=0.2, jitter_seconds=0.0, max_requests_per_run=5),
                        )
                        tvm = TVMazeClient(http)
                        show = tvm.lookup_by_imdb(imdb_id) if imdb_id else tvm.lookup_show(title, year=year)
                        if show:
                            episode_title = show.episodes.get((season, episode), "")
                            if not year and show.year:
                                year = show.year
                            if not imdb_id and show.imdb_id:
                                imdb_id = show.imdb_id
                            if not tvdb_id and show.tvdb_id:
                                tvdb_id = show.tvdb_id
                except Exception:
                    pass
        else:
            media_type = "movie"
            if not edition:
                edition = parse_media_filename(video).edition

        output_root = Path(job.output_root) if job.output_root else video.parent
        dst = format_plex_jellyfin_target(
            output_root=output_root,
            source_path=video,
            media_type=media_type,
            title=title,
            year=year,
            season=season,
            episode=episode,
            episode_title=episode_title,
            edition=edition if job.preserve_edition else "",
            imdb_id=imdb_id,
            tvdb_id=tvdb_id,
            organize_folders=job.organize_folders,
            naming_style=job.naming_style,
            separate_libraries=job.separate_libraries,
        )

        if media_type == "episode" and season is not None and episode is not None:
            ep_code = f"S{season:02d}E{episode:02d}"
            label = f"{title} - {ep_code}" + (f" - {episode_title}" if episode_title else "")
        else:
            label = f"{title} ({year})" if year else title
            if edition and job.preserve_edition:
                label += f" [{edition}]"

        new_action = RenameAction(
            source=video,
            destination=dst,
            media_type=media_type,
            display_label=label,
            confidence=1.0,
            margin=1.0,
            match_method="manual",
            imdb_id=imdb_id,
            note="Manually selected match",
        )

        # Remove any previous planned entry or failure entry for this exact file
        job.actions = [a for a in job.actions if a.source.resolve() != video]
        job.failures = [f for f in job.failures if Path(f["path"]).resolve() != video]
        job.actions.append(new_action)
        # Re-evaluate collision & sidecar planning across planned actions
        for act in job.actions:
            if act.status in ("collision", "already_organized"):
                act.status = "planned"
                act.note = ""
        plan_renames(job.actions)
        job.log(f"Manually matched {video.name} -> {label}")
        return job.to_dict()

    def _run_scan_job(self, job: ScanJob, params: Dict[str, Any]) -> None:
        try:
            raw_input = str(params.get("input_path") or "").strip()
            if not raw_input:
                raise ValueError("Please provide an input folder or video file path.")

            input_path = Path(raw_input).expanduser().resolve()
            if not input_path.exists():
                raise ValueError(f"Path does not exist: {input_path}")

            input_root = input_path if input_path.is_dir() else input_path.parent
            raw_output = str(params.get("output_path") or "").strip()
            output_root = Path(raw_output).expanduser().resolve() if raw_output else input_root

            job.input_root = str(input_root)
            job.output_root = str(output_root)

            recursive = bool(params.get("recursive", True))
            mode = str(params.get("mode") or "auto").strip().lower()
            if mode not in ("auto", "movie", "series"):
                mode = "auto"
            strategy = str(params.get("strategy") or "auto").strip().lower()
            if strategy not in ("auto", "filename", "subtitles"):
                strategy = "auto"

            title_hint = str(params.get("title") or params.get("show") or "").strip()
            imdb_or_url = str(params.get("imdb_or_url") or params.get("series_url") or "").strip()
            year_raw = str(params.get("year") or "").strip()
            year_hint = int(year_raw) if year_raw.isdigit() else None
            season_raw = str(params.get("season") or "").strip()
            lang = str(params.get("lang") or "eng").strip() or "eng"
            max_files = max(0, int(params.get("max_files", 25)))
            offset = max(0, int(params.get("offset", 0)))
            max_requests = max(0, int(params.get("max_requests", 30)))
            daily_limit = max(0, int(params.get("daily_limit", 150)))
            delay = max(0.0, float(params.get("delay", 1.5)))
            offline = bool(params.get("offline", False))
            organize_folders = bool(params.get("organize_folders", True))
            separate_libraries = bool(params.get("separate_libraries", False))
            preserve_edition = bool(params.get("preserve_edition", True))
            naming_style = str(params.get("naming_style") or "standard").strip().lower()
            if naming_style not in VALID_NAMING_STYLES:
                naming_style = "standard"

            job.naming_style = naming_style
            job.organize_folders = organize_folders
            job.separate_libraries = separate_libraries
            job.preserve_edition = preserve_edition

            max_cues = max(20, int(params.get("max_cues", 200)))
            min_confidence = float(params.get("min_confidence", 0.20))
            min_margin = float(params.get("min_margin", 0.05))
            quotes_per_file = max(1, min(6, int(params.get("quotes_per_file", 3))))

            job.phase = "Scanning folder for video files..."
            all_videos = discover_video_files(input_path, recursive=recursive)
            job.total_files_found = len(all_videos)
            if not all_videos:
                job.log(f"No supported video files found under {input_path}")
                job.phase = "Completed (no video files found)"
                job.status = "done"
                return

            batch_videos = all_videos[offset : offset + max_files] if max_files > 0 else all_videos[offset:]
            job.batch_files_count = len(batch_videos)
            job.log(
                f"Found {len(all_videos)} video file(s). Processing batch of {len(batch_videos)} "
                f"(offset={offset}, max_files={max_files})."
            )

            with MediaCache(self.cache_db_path) as cache:
                rate_cfg = RateLimitConfig(
                    delay_seconds=delay,
                    max_requests_per_run=max_requests,
                    daily_limit=daily_limit,
                )
                http = PoliteHttpClient(cache=cache, config=rate_cfg, offline=offline)

                def _sync_metrics() -> None:
                    job.requests_made = http.requests_made_this_run
                    job.cache_hits = http.cache_hits
                    job.daily_requests_used = cache.get_today_request_count()

                def _check_cancel() -> None:
                    if job.cancel_event.is_set():
                        raise JobCancelledError("Cancelled by user.")

                def _on_log(msg: str) -> None:
                    _sync_metrics()
                    job.log(msg)

                def _on_phase(phase: str) -> None:
                    _sync_metrics()
                    job.phase = phase

                cfg = IdentifyConfig(
                    mode=mode,
                    strategy=strategy,
                    title_hint=title_hint,
                    imdb_or_url=imdb_or_url,
                    year_hint=year_hint,
                    season_filter=parse_season_filter(season_raw),
                    lang=lang,
                    max_cues=max_cues,
                    extractor="auto",
                    min_confidence=min_confidence,
                    min_margin=min_margin,
                    quotes_per_file=quotes_per_file,
                    organize_folders=organize_folders,
                    naming_style=naming_style,
                    separate_libraries=separate_libraries,
                    preserve_edition=preserve_edition,
                )

                res = identify_media_batch(
                    files=batch_videos,
                    output_root=output_root,
                    cache=cache,
                    http=http,
                    cfg=cfg,
                    log_cb=_on_log,
                    phase_cb=_on_phase,
                    cancel_check=_check_cancel,
                )

                plan_renames(res.actions)
                _sync_metrics()
                job.stop_reason = res.stop_reason
                job.actions = res.actions
                job.failures = [
                    {"file": p.name, "path": str(p), "reason": reason}
                    for p, reason in res.failures
                ]
                job.phase = "Dry-run preview ready"
                job.status = "done"

        except JobCancelledError:
            job.status = "cancelled"
            job.phase = "Cancelled"
            job.log("Job cancelled by user.")
        except (RateLimitBudgetExceeded, RemoteRateLimitedError) as exc:
            job.status = "error"
            job.stop_reason = str(exc)
            job.error = str(exc)
            job.phase = "Rate limit reached"
            job.log(f"Stopped: {exc}")
        except Exception as exc:
            job.status = "error"
            job.error = str(exc)
            job.phase = "Error"
            job.log(f"Error: {exc}")


def make_handler(state: WebAppState):
    class MediaRenameHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(self, data: bytes, content_type: str, status: int = HTTPStatus.OK) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _read_json_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 2_000_000))
            return json.loads(raw.decode("utf-8"))

        def _verify_csrf(self) -> bool:
            token = self.headers.get("X-CSRF-Token", "")
            return secrets.compare_digest(token, state.csrf_token)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                html_path = WEB_ASSETS_DIR / "index.html"
                html_text = html_path.read_text(encoding="utf-8").replace(
                    "__CSRF_TOKEN__", state.csrf_token
                )
                self._send_bytes(html_text.encode("utf-8"), "text/html; charset=utf-8")
                return

            if path.startswith("/static/"):
                rel = path[len("/static/") :]
                if ".." in rel or "/" in rel or "\\" in rel:
                    self._send_json({"error": "Invalid asset path"}, HTTPStatus.BAD_REQUEST)
                    return
                asset = WEB_ASSETS_DIR / rel
                if not asset.is_file():
                    self._send_json({"error": "Asset not found"}, HTTPStatus.NOT_FOUND)
                    return
                ctype, _ = mimetypes.guess_type(str(asset))
                self._send_bytes(asset.read_bytes(), (ctype or "application/octet-stream") + "; charset=utf-8")
                return

            if path == "/api/stats":
                self._send_json(state.get_stats())
                return

            if path == "/api/browse":
                raw_dir = (query.get("path") or [str(Path.home())])[0]
                self._send_json(browse_directory(raw_dir))
                return

            if path == "/api/list_files":
                raw_target = (query.get("path") or [""])[0].strip()
                if not raw_target:
                    self._send_json({"error": "path is required"}, HTTPStatus.BAD_REQUEST)
                    return
                target = Path(raw_target).expanduser()
                if not target.exists():
                    self._send_json({"error": f"Path not found: {target}"}, HTTPStatus.BAD_REQUEST)
                    return
                recursive = (query.get("recursive") or ["1"])[0] != "0"
                all_vids = discover_video_files(target, recursive=recursive)
                base_root = target.resolve() if target.is_dir() else target.resolve().parent
                items = []
                for p in all_vids[:500]:
                    try:
                        rel = str(p.resolve().relative_to(base_root))
                    except ValueError:
                        rel = p.name
                    items.append(
                        {
                            "name": p.name,
                            "rel": rel,
                            "path": str(p),
                            "ext": p.suffix.lower().lstrip(".").upper(),
                        }
                    )
                self._send_json(
                    {
                        "root": str(base_root),
                        "total": len(all_vids),
                        "truncated": len(all_vids) > 500,
                        "files": items,
                    }
                )
                return

            if path == "/api/search":
                q = (query.get("q") or [""])[0]
                mtype = (query.get("type") or ["movie"])[0]
                raw_year = (query.get("year") or [""])[0].strip()
                year = int(raw_year) if raw_year.isdigit() else None
                raw_daily = (query.get("daily_limit") or ["150"])[0].strip()
                daily_limit = int(raw_daily) if raw_daily.isdigit() else 150
                offline = (query.get("offline") or ["0"])[0] == "1"
                try:
                    data = state.search_titles(
                        media_type=mtype,
                        query=q,
                        year=year,
                        daily_limit=daily_limit,
                        offline=offline,
                    )
                    self._send_json(data)
                except (RateLimitBudgetExceeded, RemoteRateLimitedError) as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.TOO_MANY_REQUESTS)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return

            if path.startswith("/api/jobs/"):
                job_id = path[len("/api/jobs/") :].strip("/")
                job = state.get_job(job_id)
                if not job:
                    self._send_json({"error": "Job not found"}, HTTPStatus.NOT_FOUND)
                    return
                self._send_json(job.to_dict())
                return

            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            if not self._verify_csrf():
                self._send_json({"error": "Invalid or missing CSRF token"}, HTTPStatus.FORBIDDEN)
                return

            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            try:
                body = self._read_json_body()
            except Exception:
                self._send_json({"error": "Invalid JSON request body"}, HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/inspect":
                raw_target = str(body.get("input_path") or "").strip()
                if not raw_target:
                    self._send_json({"error": "input_path is required"}, HTTPStatus.BAD_REQUEST)
                    return
                target = Path(raw_target).expanduser().resolve()
                if not target.exists():
                    self._send_json({"error": f"Path not found: {target}"}, HTTPStatus.BAD_REQUEST)
                    return
                max_files = max(1, min(25, int(body.get("max_files", 6))))
                lang = str(body.get("lang") or "eng")
                recursive = bool(body.get("recursive", True))
                files = discover_video_files(target, recursive=recursive)
                inspected: List[Dict[str, Any]] = []
                for video in files[:max_files]:
                    hint = parse_media_filename(video)
                    res = extract_media_info(video, preferred_lang=lang, max_cues=150, extractor="auto")
                    quotes = select_distinctive_quotes(res.lines, count=4) if res.lines else []
                    inspected.append(
                        {
                            "name": video.name,
                            "path": str(video),
                            "container": res.container.upper(),
                            "source": res.source,
                            "line_count": len(res.lines),
                            "error": res.error,
                            "quotes": quotes,
                            "filename_hint": {
                                "usable": hint.has_usable_hint,
                                "media_type": hint.media_type,
                                "title": hint.title,
                                "year": hint.year,
                                "season": hint.season,
                                "episode": hint.episode,
                                "edition": hint.edition,
                            },
                            "container_metadata": {
                                "title": res.container_metadata.title,
                                "show_name": res.container_metadata.show_name,
                                "year": res.container_metadata.year,
                                "media_type": res.container_metadata.media_type,
                            },
                            "tracks": [
                                {
                                    "track_number": t.track_number,
                                    "codec_id": t.codec_id,
                                    "kind": "TEXT" if t.is_text else ("IMAGE" if t.is_image else "OTHER"),
                                    "language": t.language,
                                    "name": t.name,
                                    "forced": t.flag_forced,
                                    "default": t.flag_default,
                                }
                                for t in res.all_subtitle_tracks
                            ],
                        }
                    )
                self._send_json(
                    {
                        "total_videos_found": len(files),
                        "inspected_count": len(inspected),
                        "files": inspected,
                    }
                )
                return

            if path == "/api/scan":
                job = state.start_scan_job(body)
                self._send_json({"job_id": job.job_id, "status": job.status}, HTTPStatus.ACCEPTED)
                return

            if path.startswith("/api/jobs/") and path.endswith("/cancel"):
                job_id = path[len("/api/jobs/") : -len("/cancel")].strip("/")
                job = state.get_job(job_id)
                if not job:
                    self._send_json({"error": "Job not found"}, HTTPStatus.NOT_FOUND)
                    return
                job.cancel_event.set()
                self._send_json({"job_id": job_id, "cancelling": True})
                return

            if path.startswith("/api/jobs/") and path.endswith("/assign"):
                job_id = path[len("/api/jobs/") : -len("/assign")].strip("/")
                job = state.get_job(job_id)
                if not job:
                    self._send_json({"error": "Job not found"}, HTTPStatus.NOT_FOUND)
                    return
                if job.status != "done":
                    self._send_json({"error": "Wait until scan job finishes before editing matches"}, HTTPStatus.CONFLICT)
                    return
                try:
                    updated = state.assign_manual_match(job, body)
                    self._send_json(updated)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/apply":
                job_id = str(body.get("job_id") or "").strip()
                selected_indices = {int(i) for i in (body.get("selected_indices") or [])}
                copy_mode = bool(body.get("copy_mode", False))
                cleanup_empty = bool(body.get("cleanup_empty_dirs", False))

                job = state.get_job(job_id)
                if not job:
                    self._send_json({"error": "Scan job not found"}, HTTPStatus.NOT_FOUND)
                    return
                if job.status != "done":
                    self._send_json({"error": "Scan job is not complete yet"}, HTTPStatus.CONFLICT)
                    return

                chosen: List[RenameAction] = [
                    act for idx, act in enumerate(job.actions)
                    if idx in selected_indices and act.status == "planned"
                ]
                if not chosen:
                    self._send_json({"error": "No planned files selected to apply"}, HTTPStatus.BAD_REQUEST)
                    return

                input_root = Path(job.input_root) if (cleanup_empty and job.input_root) else None
                applied_count, manifest_path = execute_renames(
                    chosen,
                    copy_mode=copy_mode,
                    undo_dir=state.undo_dir,
                    cleanup_empty_dirs_under=input_root,
                )
                self._send_json(
                    {
                        "applied_count": applied_count,
                        "manifest_path": str(manifest_path) if manifest_path else None,
                        "actions": job.serialize_actions(),
                        "stats": state.get_stats(),
                    }
                )
                return

            if path == "/api/undo":
                raw_manifest = str(body.get("manifest_path") or "").strip()
                if not raw_manifest:
                    self._send_json({"error": "manifest_path is required"}, HTTPStatus.BAD_REQUEST)
                    return
                manifest = Path(raw_manifest).expanduser().resolve()
                if manifest.parent != state.undo_dir or not manifest.name.startswith(UNDO_MANIFEST_PREFIX):
                    self._send_json({"error": "Invalid undo manifest location"}, HTTPStatus.FORBIDDEN)
                    return
                if not manifest.is_file():
                    self._send_json({"error": "Undo manifest not found"}, HTTPStatus.NOT_FOUND)
                    return
                reverted, errors = undo_from_manifest(manifest)
                self._send_json(
                    {
                        "reverted_count": reverted,
                        "errors": errors,
                        "stats": state.get_stats(),
                    }
                )
                return

            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    return MediaRenameHandler


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    cache_db_path: Optional[Path] = None,
    undo_dir: Optional[Path] = None,
) -> Tuple[ThreadingHTTPServer, WebAppState]:
    db_path = cache_db_path or default_cache_db_path()
    state = WebAppState(cache_db_path=db_path, undo_dir=undo_dir)
    server = ThreadingHTTPServer((host, port), make_handler(state))
    return server, state
