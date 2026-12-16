"""Command-line interface for media-rename (Plex & Jellyfin Media Organizer)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from . import __version__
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
from .paths import (
    VIDEO_EXTENSIONS,
    default_cache_db_path,
    default_undo_dir,
    discover_video_files,
)
from .renamer import (
    VALID_NAMING_STYLES,
    RenameAction,
    execute_renames,
    plan_renames,
    undo_from_manifest,
)


def _parse_ext_list(raw: Optional[str]) -> Optional[List[str]]:
    if not raw or not raw.strip():
        return None
    return [part.strip() for part in raw.split(",") if part.strip()]


def cmd_inspect(args: argparse.Namespace) -> int:
    target = Path(args.inspect).expanduser()
    if not target.exists():
        print(f"Error: path not found: {target}", file=sys.stderr)
        return 1

    files = discover_video_files(
        target,
        recursive=not args.no_recursive,
        extensions=_parse_ext_list(args.extensions),
    )
    if not files:
        print(f"No supported video files found at: {target}")
        return 1

    limit = args.max_files if args.max_files > 0 else len(files)
    for video in files[:limit]:
        print(f"\n=== {video} ===")
        parsed = parse_media_filename(video)
        if parsed.has_usable_hint:
            if parsed.media_type == "episode":
                ep_code = f"S{parsed.season:02d}E{parsed.episode:02d}"
                if parsed.episode_end:
                    ep_code += f"-E{parsed.episode_end:02d}"
                print(
                    f"Filename hint: TV EPISODE | show='{parsed.title}' "
                    f"year={parsed.year or '?'} {ep_code}"
                    + (f" '{parsed.episode_title}'" if parsed.episode_title else "")
                )
            else:
                print(
                    f"Filename hint: MOVIE | title='{parsed.title}' "
                    f"year={parsed.year or '?'}"
                    + (f" edition='{parsed.edition}'" if parsed.edition else "")
                )
        else:
            print("Filename hint: Generic / unlabeled (will use container metadata or subtitle matching)")

        res = extract_media_info(
            video,
            preferred_lang=args.lang,
            max_cues=args.max_cues,
            extractor=args.extractor,
        )
        if not res.container_metadata.is_empty:
            cm = res.container_metadata
            print(
                f"Container metadata: type={cm.media_type or '?'} title='{cm.title}' "
                f"show='{cm.show_name}' year={cm.year or '?'}"
            )

        if res.all_subtitle_tracks:
            print("Embedded subtitle tracks:")
            for t in res.all_subtitle_tracks:
                kind = "TEXT" if t.is_text else ("IMAGE/OCR" if t.is_image else "OTHER")
                flags = []
                if t.flag_default:
                    flags.append("default")
                if t.flag_forced:
                    flags.append("forced")
                flag_str = f" [{', '.join(flags)}]" if flags else ""
                name_str = f' "{t.name}"' if t.name else ""
                print(f"  Track #{t.track_number}: {t.codec_id} ({kind}) lang={t.language}{name_str}{flag_str}")
        else:
            print("Embedded subtitle tracks: none detected")

        if res.error:
            print(f"Subtitles: {res.error}")
            continue

        print(f"Subtitles: {res.source} | Extracted lines: {len(res.lines)}")
        quotes = select_distinctive_quotes(res.lines, count=5)
        if quotes:
            print("Sample distinctive dialogue lines:")
            for q in quotes:
                print(f'  - "{q}"')
    return 0


def print_summary(
    actions: List[RenameAction],
    failures: List[Tuple[Path, str]],
    input_root: Path,
    output_root: Path,
    applied: bool,
    manifest_path: Optional[Path],
    http: PoliteHttpClient,
    total_found: int,
    processed_count: int,
    stop_reason: Optional[str],
) -> None:
    print("\n" + "=" * 72)
    mode_tag = "APPLIED CHANGES" if applied else "DRY-RUN PREVIEW (no files were modified)"
    print(f"SUMMARY — {mode_tag}")
    print("=" * 72)

    if actions:
        for act in actions:
            try:
                rel_src = act.source.relative_to(input_root)
            except ValueError:
                rel_src = act.source
            try:
                rel_dst = act.destination.relative_to(output_root)
            except ValueError:
                rel_dst = act.destination

            tag = act.status.upper()
            mtype = "TV" if act.media_type == "episode" else "MOVIE"
            print(f"\n[{tag}] [{mtype} | {act.match_method}] {rel_src}")
            print(f"      -> {rel_dst}")
            print(f"      Confidence: {act.confidence:.1%} (margin +{act.margin:.1%})")
            if act.matched_phrases:
                quoted = ", ".join(f'"{p}"' for p in act.matched_phrases)
                print(f"      Matched dialogue: {quoted}")
            if act.sidecars:
                print(f"      Sidecars: {len(act.sidecars)} file(s)")
            if act.note:
                print(f"      Note: {act.note}")

    if failures:
        print(f"\nUnmatched / Skipped ({len(failures)}):")
        for path, reason in failures:
            print(f"  - {path.name}: {reason}")

    remaining_files = max(0, total_found - processed_count)
    print("\n" + "-" * 72)
    print(
        f"Files in batch: {processed_count}/{total_found} "
        f"({remaining_files} remaining) | "
        f"Web requests this run: {http.requests_made_this_run} "
        f"(cache hits: {http.cache_hits}) | "
        f"Daily requests used: {http.cache.get_today_request_count()}"
    )
    if stop_reason:
        print(f"Rate limit notice: {stop_reason}")
    if manifest_path:
        print(f"Undo manifest saved: {manifest_path}")
        print(f'To undo this batch: media-rename --undo "{manifest_path}"')
    elif not applied and any(a.status == "planned" for a in actions):
        print("Re-run with --apply to execute these renames.")
    print("-" * 72)


def build_parser() -> argparse.ArgumentParser:
    exts_preview = ", ".join(sorted(VIDEO_EXTENSIONS))
    p = argparse.ArgumentParser(
        prog="media-rename",
        description=(
            "Identify movies and TV episodes across video formats (MKV, MP4, M4V, MOV, AVI, TS, etc.) "
            "using filename/container metadata and embedded/sidecar subtitles, then rename and organize "
            "them for Plex and Jellyfin. Dry-run by default; pass --apply to modify files."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "input_path",
        nargs="?",
        help=f"Folder or single video file to scan. Supported formats: {exts_preview}.",
    )

    target_grp = p.add_argument_group("Identification Mode (defaults to unbiased Auto mode)")
    target_grp.add_argument(
        "--movie",
        help='Target a known movie title (e.g. "Inception").',
    )
    target_grp.add_argument(
        "--show",
        help='Target a known TV series name (e.g. "Planet Earth").',
    )
    target_grp.add_argument(
        "--year",
        type=int,
        default=None,
        help="Optional release/premiere year hint to disambiguate matching titles.",
    )
    target_grp.add_argument(
        "--imdb",
        help="Optional IMDb ID (e.g. tt1375666) to resolve a known movie or TV series directly.",
    )
    target_grp.add_argument(
        "--series-url",
        help="Optional direct transcript URL for a TV series.",
    )
    target_grp.add_argument(
        "--season",
        help="Optional season filter in --show mode (e.g. '1', '1,2', or '1-3').",
    )
    target_grp.add_argument(
        "--strategy",
        choices=("auto", "filename", "subtitles"),
        default="auto",
        help="Identification strategy: 'auto' combines filename/container metadata and subtitle matching.",
    )

    naming_grp = p.add_argument_group("Plex & Jellyfin Organization")
    naming_grp.add_argument(
        "--output",
        help="Destination root folder for the organized library (defaults to input folder).",
    )
    naming_grp.add_argument(
        "--naming-style",
        choices=VALID_NAMING_STYLES,
        default="standard",
        help=(
            "Folder & file naming format: 'standard' (works on both Plex & Jellyfin), "
            "'plex' (adds {imdb-tt...} / {edition-...}), or 'jellyfin' (adds [imdbid-tt...])."
        ),
    )
    naming_grp.add_argument(
        "--separate-libraries",
        action="store_true",
        help="Place movies under '<output>/Movies/' and TV shows under '<output>/TV Shows/'.",
    )
    naming_grp.add_argument(
        "--no-organize-folders",
        action="store_true",
        help="Rename files in place without creating Movie/Show/Season folders.",
    )
    naming_grp.add_argument(
        "--no-edition",
        action="store_true",
        help="Do not append detected movie editions (e.g. Director's Cut, Extended).",
    )
    naming_grp.add_argument(
        "--apply",
        action="store_true",
        help="Execute renames/moves. Without this flag, runs in safe dry-run preview mode.",
    )
    naming_grp.add_argument(
        "--copy",
        action="store_true",
        help="Copy files instead of moving them (only with --apply).",
    )
    naming_grp.add_argument(
        "--cleanup-empty-dirs",
        action="store_true",
        help="Remove empty subfolders under input_path after moving files (only with --apply).",
    )

    limits = p.add_argument_group("Rate Limits & Batching")
    limits.add_argument(
        "--max-files",
        type=int,
        default=25,
        help="Maximum video files to process per run (0 = no limit).",
    )
    limits.add_argument(
        "--offset",
        type=int,
        default=0,
        help="Skip the first N discovered video files (for batch paging).",
    )
    limits.add_argument(
        "--max-requests",
        type=int,
        default=30,
        help="Maximum outbound web requests allowed in a single run (0 = unlimited).",
    )
    limits.add_argument(
        "--daily-limit",
        type=int,
        default=150,
        help="Persistent daily outbound web request cap tracked in local cache (0 = unlimited).",
    )
    limits.add_argument(
        "--delay",
        type=float,
        default=1.5,
        help="Minimum polite delay in seconds between web requests to the same host.",
    )
    limits.add_argument(
        "--offline",
        action="store_true",
        help="Use only locally cached metadata and transcripts (0 web requests).",
    )

    tuning = p.add_argument_group("Extraction & Matching Tuning")
    tuning.add_argument(
        "--extensions",
        help="Comma-separated list of video extensions to include (e.g. '.mkv,.mp4,.avi').",
    )
    tuning.add_argument(
        "--lang",
        default="eng",
        help="Preferred subtitle language code (e.g. eng, spa, fre).",
    )
    tuning.add_argument(
        "--max-cues",
        type=int,
        default=200,
        help="Maximum subtitle lines to read per video file.",
    )
    tuning.add_argument(
        "--extractor",
        choices=("auto", "builtin", "ffmpeg"),
        default="auto",
        help="Subtitle extractor backend ('builtin' needs zero external tools).",
    )
    tuning.add_argument(
        "--min-confidence",
        type=float,
        default=0.20,
        help="Minimum subtitle match score (0.0-1.0) required to rename a file.",
    )
    tuning.add_argument(
        "--min-margin",
        type=float,
        default=0.05,
        help="Minimum score lead over the #2 candidate required in multi-candidate matching.",
    )
    tuning.add_argument(
        "--quotes-per-file",
        type=int,
        default=3,
        help="Number of distinctive dialogue quotes to query per unlabeled file.",
    )
    tuning.add_argument(
        "--no-recursive",
        action="store_true",
        help="Only scan the top-level input folder (do not descend into subfolders).",
    )
    tuning.add_argument(
        "--cache-db",
        default=str(default_cache_db_path()),
        help="Path to persistent SQLite cache & daily quota database.",
    )
    tuning.add_argument(
        "--undo-dir",
        default=str(default_undo_dir()),
        help="Directory where reversible JSON undo manifests are saved.",
    )

    utils = p.add_argument_group("Utilities")
    utils.add_argument(
        "--inspect",
        metavar="PATH",
        help="Inspect filename hints, container metadata, subtitle tracks & sample dialogue (0 web requests).",
    )
    utils.add_argument(
        "--cache-stats",
        action="store_true",
        help="Display local cache contents and today's outbound request count.",
    )
    utils.add_argument(
        "--undo",
        metavar="MANIFEST_JSON",
        help="Revert a previous --apply run using its saved undo manifest JSON.",
    )
    utils.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.undo:
        manifest = Path(args.undo).expanduser()
        if not manifest.is_file():
            print(f"Error: undo manifest not found: {manifest}", file=sys.stderr)
            return 1
        reverted, errors = undo_from_manifest(manifest)
        print(f"Reverted {reverted} file operation(s) from {manifest}.")
        for err in errors:
            print(f"  Warning: {err}", file=sys.stderr)
        return 0 if not errors else 1

    if args.inspect:
        return cmd_inspect(args)

    cache_path = Path(args.cache_db).expanduser()
    with MediaCache(cache_path) as cache:
        if args.cache_stats:
            stats = cache.get_stats()
            print("Cache & Rate-Limit Statistics:")
            for k, v in stats.items():
                print(f"  {k}: {v}")
            return 0

        if not args.input_path:
            parser.print_help()
            return 2

        if args.movie and args.show:
            print("Error: pass either --movie or --show, not both.", file=sys.stderr)
            return 2

        input_path = Path(args.input_path).expanduser().resolve()
        if not input_path.exists():
            print(f"Error: input path does not exist: {input_path}", file=sys.stderr)
            return 1

        input_root = input_path if input_path.is_dir() else input_path.parent
        output_root = Path(args.output).expanduser().resolve() if args.output else input_root

        all_videos = discover_video_files(
            input_path,
            recursive=not args.no_recursive,
            extensions=_parse_ext_list(args.extensions),
        )
        if not all_videos:
            print(f"No supported video files found under: {input_path}")
            return 0

        start_idx = max(0, args.offset)
        batch_videos = (
            all_videos[start_idx : start_idx + args.max_files]
            if args.max_files > 0
            else all_videos[start_idx:]
        )

        print(
            f"Found {len(all_videos)} video file(s) under {input_path}. "
            f"Processing batch of {len(batch_videos)} (offset={start_idx}, max-files={args.max_files})."
        )

        rate_cfg = RateLimitConfig(
            delay_seconds=max(0.0, args.delay),
            max_requests_per_run=max(0, args.max_requests),
            daily_limit=max(0, args.daily_limit),
        )
        http = PoliteHttpClient(cache=cache, config=rate_cfg, offline=args.offline)

        if args.show or args.series_url:
            mode = "series"
            title_hint = args.show or ""
            imdb_or_url = args.imdb or args.series_url or ""
        elif args.movie:
            mode = "movie"
            title_hint = args.movie
            imdb_or_url = args.imdb or ""
        else:
            mode = "auto"
            title_hint = ""
            imdb_or_url = args.imdb or ""

        cfg = IdentifyConfig(
            mode=mode,
            strategy=args.strategy,
            title_hint=title_hint,
            imdb_or_url=imdb_or_url,
            year_hint=args.year,
            season_filter=parse_season_filter(args.season),
            lang=args.lang,
            max_cues=args.max_cues,
            extractor=args.extractor,
            min_confidence=args.min_confidence,
            min_margin=args.min_margin,
            quotes_per_file=args.quotes_per_file,
            organize_folders=not args.no_organize_folders,
            naming_style=args.naming_style,
            separate_libraries=args.separate_libraries,
            preserve_edition=not args.no_edition,
        )

        try:
            res = identify_media_batch(
                files=batch_videos,
                output_root=output_root,
                cache=cache,
                http=http,
                cfg=cfg,
                log_cb=lambda msg: print(f"  {msg}"),
            )
        except (RateLimitBudgetExceeded, RemoteRateLimitedError, RuntimeError) as exc:
            print(f"\nStopped: {exc}", file=sys.stderr)
            return 1

        plan_renames(res.actions)

        manifest_path: Optional[Path] = None
        if args.apply:
            undo_dir = Path(args.undo_dir).expanduser()
            cleanup_root = input_root if args.cleanup_empty_dirs else None
            _, manifest_path = execute_renames(
                res.actions,
                copy_mode=args.copy,
                undo_dir=undo_dir,
                cleanup_empty_dirs_under=cleanup_root,
            )

        print_summary(
            actions=res.actions,
            failures=res.failures,
            input_root=input_root,
            output_root=output_root,
            applied=bool(args.apply),
            manifest_path=manifest_path,
            http=http,
            total_found=len(all_videos),
            processed_count=len(batch_videos),
            stop_reason=res.stop_reason,
        )
        return 0


if __name__ == "__main__":
    sys.exit(main())
