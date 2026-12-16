"""Unified media identification engine for movies and TV episodes across all video formats.

Shared by both the CLI and the local web server so behavior is 100% consistent.
Supports three unbiased operating modes:
  - "auto" (default): Identifies both movies and TV episodes automatically using
    filename/container metadata + online canonical lookup AND/OR subtitle dialogue
    matching for unlabeled rips.
  - "movie": Targets a known movie (by title or IMDb ID), resolving canonical
    metadata and optionally verifying unlabeled files against the movie transcript.
  - "series": Targets a known TV series (by title, IMDb ID, or optional URL),
    identifying episodes via subtitle dialogue matching or filename SxxExx hints.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from .cache import MediaCache
from .filename_parser import ParsedFilename, parse_media_filename
from .http_client import PoliteHttpClient, RateLimitBudgetExceeded, RemoteRateLimitedError
from .matcher import TranscriptIndex, select_distinctive_quotes
from .media_extract import ContainerMetadata, MediaExtractionResult, extract_media_info
from .metadata import (
    CaptchaBlockedError,
    EpisodeRef,
    MovieInfo,
    MovieMetadataClient,
    OpenSubtitlesV3Client,
    QuoDBClient,
    SubslikescriptScraper,
    TVMazeClient,
    TVMazeShow,
    TranscriptDoc,
)
from .renamer import RenameAction, format_plex_jellyfin_target


@dataclass
class IdentifyConfig:
    mode: str = "auto"  # "auto", "movie", "series"
    strategy: str = "auto"  # "auto" (filename+subtitles), "filename", "subtitles"
    title_hint: str = ""  # --movie or --show value
    imdb_or_url: str = ""  # --imdb or --series-url value
    year_hint: Optional[int] = None
    season_filter: Optional[Set[int]] = None
    lang: str = "eng"
    max_cues: int = 200
    extractor: str = "auto"
    min_confidence: float = 0.20
    min_margin: float = 0.05
    quotes_per_file: int = 3
    organize_folders: bool = True
    naming_style: str = "standard"  # "standard", "plex", "jellyfin"
    separate_libraries: bool = False
    preserve_edition: bool = True


@dataclass
class IdentifyResult:
    actions: List[RenameAction] = field(default_factory=list)
    failures: List[Tuple[Path, str]] = field(default_factory=list)
    stop_reason: Optional[str] = None


def parse_season_filter(raw: Optional[str]) -> Optional[Set[int]]:
    if not raw or not raw.strip():
        return None
    seasons: Set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo, hi = part.split("-", 1)
            seasons.update(range(int(lo.strip()), int(hi.strip()) + 1))
        else:
            seasons.add(int(part))
    return seasons or None


def get_media_extraction_cached(
    video_path: Path,
    cache: MediaCache,
    lang: str,
    max_cues: int,
    extractor: str,
) -> MediaExtractionResult:
    file_key = cache.make_file_key(video_path, max_cues=max_cues, lang=lang)
    cached = cache.get_media_extraction(file_key)
    if cached and (cached.get("lines") or cached.get("metadata")):
        meta_raw = cached.get("metadata") or {}
        return MediaExtractionResult(
            container=video_path.suffix.lower().lstrip("."),
            lines=cached.get("lines") or [],
            source=f"{cached.get('source', 'cached')} (cached)",
            container_metadata=ContainerMetadata(
                title=meta_raw.get("title", ""),
                show_name=meta_raw.get("show_name", ""),
                year=meta_raw.get("year"),
                season=meta_raw.get("season"),
                episode=meta_raw.get("episode"),
                media_type=meta_raw.get("media_type", ""),
            ),
        )

    res = extract_media_info(video_path, preferred_lang=lang, max_cues=max_cues, extractor=extractor)
    if res.lines or not res.container_metadata.is_empty:
        meta_dict = {
            "title": res.container_metadata.title,
            "show_name": res.container_metadata.show_name,
            "year": res.container_metadata.year,
            "season": res.container_metadata.season,
            "episode": res.container_metadata.episode,
            "media_type": res.container_metadata.media_type,
        }
        cache.set_media_extraction(file_key, res.lines, res.source, metadata=meta_dict)
    return res


def _merge_container_hint(parsed: ParsedFilename, meta: ContainerMetadata) -> ParsedFilename:
    """Fill missing filename hints using embedded MP4/MKV container metadata."""
    if meta.is_empty:
        return parsed
    if parsed.has_usable_hint:
        if parsed.year is None and meta.year is not None:
            parsed.year = meta.year
        return parsed

    if meta.media_type == "episode" and meta.show_name and meta.season is not None and meta.episode is not None:
        return ParsedFilename(
            media_type="episode",
            title=meta.show_name,
            year=meta.year,
            season=meta.season,
            episode=meta.episode,
            episode_title=meta.title,
            edition=parsed.edition,
            imdb_id=parsed.imdb_id,
            tvdb_id=parsed.tvdb_id,
            tmdb_id=parsed.tmdb_id,
            is_generic=False,
        )

    if meta.title:
        # Run filename parser over the embedded container title to clean any junk
        synthetic = parse_media_filename(Path(f"{meta.title}.mkv"))
        if synthetic.has_usable_hint:
            if synthetic.year is None and meta.year is not None:
                synthetic.year = meta.year
            if not synthetic.edition and parsed.edition:
                synthetic.edition = parsed.edition
            if not synthetic.imdb_id and parsed.imdb_id:
                synthetic.imdb_id = parsed.imdb_id
            return synthetic
    return parsed


def _enrich_episode_metadata(
    doc: TranscriptDoc, tvmaze: Optional[TVMazeShow]
) -> Tuple[str, Optional[int], str, Optional[str], Optional[str]]:
    show_name = doc.show_name
    year = doc.year
    ep_title = doc.episode_title
    imdb_id: Optional[str] = None
    tvdb_id: Optional[str] = None

    if doc.media_type == "episode" and tvmaze is not None:
        show_name = tvmaze.name or show_name
        year = tvmaze.year or year
        imdb_id = tvmaze.imdb_id
        tvdb_id = tvmaze.tvdb_id
        if doc.season is not None and doc.episode is not None:
            official_ep = tvmaze.episodes.get((doc.season, doc.episode))
            if official_ep:
                ep_title = official_ep
    return show_name, year, ep_title, imdb_id, tvdb_id


def _build_movie_action(
    video: Path,
    output_root: Path,
    cfg: IdentifyConfig,
    title: str,
    year: Optional[int],
    imdb_id: Optional[str],
    edition: str,
    confidence: float,
    margin: float,
    match_method: str,
    matched_phrases: Optional[List[str]] = None,
    note: str = "",
) -> RenameAction:
    ed = edition if cfg.preserve_edition else ""
    target = format_plex_jellyfin_target(
        output_root=output_root,
        source_path=video,
        media_type="movie",
        title=title,
        year=year,
        edition=ed,
        imdb_id=imdb_id,
        organize_folders=cfg.organize_folders,
        naming_style=cfg.naming_style,
        separate_libraries=cfg.separate_libraries,
    )
    label = f"{title} ({year})" if year else title
    if ed:
        label += f" [{ed}]"
    return RenameAction(
        source=video,
        destination=target,
        media_type="movie",
        display_label=label,
        confidence=confidence,
        margin=margin,
        match_method=match_method,
        imdb_id=imdb_id,
        matched_phrases=matched_phrases or [],
        note=note,
    )


def _build_episode_action(
    video: Path,
    output_root: Path,
    cfg: IdentifyConfig,
    show_name: str,
    year: Optional[int],
    season: int,
    episode: int,
    episode_end: Optional[int],
    episode_title: str,
    imdb_id: Optional[str],
    tvdb_id: Optional[str],
    confidence: float,
    margin: float,
    match_method: str,
    matched_phrases: Optional[List[str]] = None,
    note: str = "",
) -> RenameAction:
    target = format_plex_jellyfin_target(
        output_root=output_root,
        source_path=video,
        media_type="episode",
        title=show_name,
        year=year,
        season=season,
        episode=episode,
        episode_end=episode_end,
        episode_title=episode_title,
        imdb_id=imdb_id,
        tvdb_id=tvdb_id,
        organize_folders=cfg.organize_folders,
        naming_style=cfg.naming_style,
        separate_libraries=cfg.separate_libraries,
    )
    ep_code = (
        f"S{season:02d}E{episode:02d}-E{episode_end:02d}"
        if episode_end and episode_end > episode
        else f"S{season:02d}E{episode:02d}"
    )
    label = f"{show_name} - {ep_code}" + (f" - {episode_title}" if episode_title else "")
    return RenameAction(
        source=video,
        destination=target,
        media_type="episode",
        display_label=label,
        confidence=confidence,
        margin=margin,
        match_method=match_method,
        imdb_id=imdb_id,
        matched_phrases=matched_phrases or [],
        note=note,
    )


def identify_known_series(
    files: List[Path],
    output_root: Path,
    cache: MediaCache,
    http: PoliteHttpClient,
    cfg: IdentifyConfig,
    log_cb: Optional[Callable[[str], None]] = None,
    phase_cb: Optional[Callable[[str], None]] = None,
    cancel_check: Optional[Callable[[], None]] = None,
) -> IdentifyResult:
    """Identify files belonging to a known TV series via subtitles or filename SxxExx."""
    log = log_cb or (lambda _m: None)
    set_phase = phase_cb or (lambda _p: None)
    check_cancel = cancel_check or (lambda: None)

    tvmaze_client = TVMazeClient(http)
    osv3 = OpenSubtitlesV3Client(http, cache)

    extra = (cfg.imdb_or_url or "").strip()
    show_hint = (cfg.title_hint or "").strip()
    imdb_override = ""
    series_url = ""
    if extra.lower().startswith("tt") and extra[2:].isdigit():
        imdb_override = extra.lower()
    else:
        series_url = extra

    tvmaze_show: Optional[TVMazeShow] = None
    episodes: List[EpisodeRef] = []

    check_cancel()
    if series_url and "subslikescript.com" in series_url.lower():
        use_osv3 = False
        scraper = SubslikescriptScraper(http, cache)
        set_phase("Loading Subslikescript series episode index...")
        log("Loading Subslikescript series episode index...")
        episodes = scraper.get_series_episodes(series_url, show_name_hint=show_hint)
        if not episodes:
            raise RuntimeError(f"No episodes found on series page: {series_url}")
    else:
        use_osv3 = True
        if imdb_override:
            set_phase(f"Looking up IMDb {imdb_override} on TVmaze...")
            log(f"Looking up IMDb {imdb_override} on TVmaze...")
            tvmaze_show = tvmaze_client.lookup_by_imdb(imdb_override)
        else:
            set_phase(f"Looking up series '{show_hint}' on TVmaze...")
            log(f"Looking up series '{show_hint}' on TVmaze...")
            tvmaze_show = tvmaze_client.lookup_show(show_hint, year=cfg.year_hint)

        if not tvmaze_show:
            raise RuntimeError(
                f"Could not find TV series '{imdb_override or show_hint}' on TVmaze. "
                "Check the spelling or pass the IMDb ID with --imdb ttXXXXXXX."
            )
        if not tvmaze_show.imdb_id and imdb_override:
            tvmaze_show.imdb_id = imdb_override

        episodes = tvmaze_show.to_episode_refs()
        yr = f" ({tvmaze_show.year})" if tvmaze_show.year else ""
        log(f"Found: {tvmaze_show.name}{yr} [IMDb: {tvmaze_show.imdb_id or 'none'}] — {len(episodes)} episodes")

    if cfg.season_filter:
        episodes = [e for e in episodes if e.season in cfg.season_filter]
        log(f"Filtered to season(s) {sorted(cfg.season_filter)}: {len(episodes)} episodes")

    # Separate files that can be identified directly from filename SxxExx vs ones needing subtitle matching
    parsed_map: Dict[Path, ParsedFilename] = {f: parse_media_filename(f) for f in files}
    need_subtitle_files = [
        f
        for f in files
        if cfg.strategy == "subtitles"
        or parsed_map[f].media_type != "episode"
        or parsed_map[f].season is None
        or parsed_map[f].episode is None
    ]

    docs: List[TranscriptDoc] = []
    stop_reason: Optional[str] = None
    index: Optional[TranscriptIndex] = None

    if need_subtitle_files and cfg.strategy != "filename":
        if use_osv3 and tvmaze_show and not tvmaze_show.imdb_id:
            raise RuntimeError(
                f"TVmaze found '{tvmaze_show.name}' but has no IMDb ID linked for subtitle download. "
                "Pass the IMDb ID with --imdb ttXXXXXXX, or use --strategy filename."
            )

        set_phase("Loading / fetching episode subtitles...")
        log("Loading / fetching episode subtitles into local cache...")

        def _progress(done: int, total: int, ep: EpisodeRef, _cached: bool) -> None:
            check_cancel()
            set_phase(f"Fetching subtitles {done}/{total}: S{ep.season:02d}E{ep.episode:02d}")
            log(
                f"Fetching [{done}/{total}] S{ep.season:02d}E{ep.episode:02d} - {ep.episode_title} "
                f"(run reqs: {http.requests_made_this_run}/{http.config.max_requests_per_run or '∞'})"
            )

        if use_osv3:
            docs, stop_reason = osv3.fetch_series_transcripts(
                episodes, preferred_lang=cfg.lang, progress_cb=_progress
            )
        else:
            scraper = SubslikescriptScraper(http, cache)
            docs, stop_reason = scraper.fetch_series_transcripts(episodes, progress_cb=_progress)

        log(f"Episode subtitles ready in local cache: {len(docs)}/{len(episodes)}")
        if stop_reason:
            log(f"Paused fetching: {stop_reason}")
        if docs:
            index = TranscriptIndex(docs)

    actions: List[RenameAction] = []
    failures: List[Tuple[Path, str]] = []

    for i, video in enumerate(files, start=1):
        check_cancel()
        set_phase(f"Matching {i}/{len(files)}: {video.name}")
        parsed = parsed_map[video]

        # Direct filename SxxExx match when strategy allows
        if (
            cfg.strategy != "subtitles"
            and parsed.media_type == "episode"
            and parsed.season is not None
            and parsed.episode is not None
            and tvmaze_show is not None
        ):
            ep_title = tvmaze_show.episodes.get((parsed.season, parsed.episode), parsed.episode_title)
            act = _build_episode_action(
                video=video,
                output_root=output_root,
                cfg=cfg,
                show_name=tvmaze_show.name,
                year=tvmaze_show.year,
                season=parsed.season,
                episode=parsed.episode,
                episode_end=parsed.episode_end,
                episode_title=ep_title,
                imdb_id=tvmaze_show.imdb_id,
                tvdb_id=tvmaze_show.tvdb_id,
                confidence=0.95,
                margin=0.95,
                match_method="filename",
                note="Matched via filename SxxExx + TVmaze canonical metadata",
            )
            actions.append(act)
            log(f"[{i}/{len(files)}] {video.name} -> {act.display_label} (filename+TVmaze)")
            continue

        if index is None:
            failures.append((video, "No episode subtitles cached to match unlabeled file"))
            continue

        sub_res = get_media_extraction_cached(
            video, cache=cache, lang=cfg.lang, max_cues=cfg.max_cues, extractor=cfg.extractor
        )
        if not sub_res.lines:
            failures.append((video, sub_res.error or "No subtitle lines extracted"))
            log(f"Skipped {video.name}: {sub_res.error or 'No subtitle lines extracted'}")
            continue

        match = index.match(
            sub_res.lines,
            min_confidence=cfg.min_confidence,
            min_margin=cfg.min_margin,
        )
        if match is None:
            failures.append((video, "Too few dialogue words in subtitles to match"))
            continue

        bdoc = match.best.doc
        canon_show, yr, ep_title, imdb_id, tvdb_id = _enrich_episode_metadata(bdoc, tvmaze_show)
        ep_code = f"S{bdoc.season:02d}E{bdoc.episode:02d}"

        if not match.is_confident:
            reason = (
                f"Low confidence ({match.best.score:.1%}, margin {match.margin:.1%}); "
                f"best guess {ep_code} - {ep_title}"
            )
            if len(docs) < len(episodes):
                reason += f" ({len(docs)}/{len(episodes)} episodes cached — re-run to fetch more)"
            failures.append((video, reason))
            log(f"Unmatched {video.name}: {reason}")
            continue

        act = _build_episode_action(
            video=video,
            output_root=output_root,
            cfg=cfg,
            show_name=canon_show,
            year=yr,
            season=bdoc.season or 0,
            episode=bdoc.episode or 0,
            episode_end=None,
            episode_title=ep_title,
            imdb_id=imdb_id,
            tvdb_id=tvdb_id,
            confidence=match.best.score,
            margin=match.margin,
            match_method="subtitle",
            matched_phrases=match.best.matched_phrases,
        )
        actions.append(act)
        log(f"[{i}/{len(files)}] {video.name} -> {ep_code} - {ep_title} ({match.best.score:.1%})")

    return IdentifyResult(actions=actions, failures=failures, stop_reason=stop_reason)


def identify_known_movie(
    files: List[Path],
    output_root: Path,
    cache: MediaCache,
    http: PoliteHttpClient,
    cfg: IdentifyConfig,
    log_cb: Optional[Callable[[str], None]] = None,
    phase_cb: Optional[Callable[[str], None]] = None,
    cancel_check: Optional[Callable[[], None]] = None,
) -> IdentifyResult:
    """Identify files for a known movie (canonical metadata + optional subtitle verification)."""
    log = log_cb or (lambda _m: None)
    set_phase = phase_cb or (lambda _p: None)
    check_cancel = cancel_check or (lambda: None)

    movie_client = MovieMetadataClient(http)
    osv3 = OpenSubtitlesV3Client(http, cache)

    extra = (cfg.imdb_or_url or "").strip()
    title_hint = (cfg.title_hint or "").strip()
    imdb_override = extra.lower() if extra.lower().startswith("tt") and extra[2:].isdigit() else ""

    check_cancel()
    movie: Optional[MovieInfo] = None
    if imdb_override:
        set_phase(f"Looking up movie IMDb {imdb_override}...")
        log(f"Looking up movie IMDb {imdb_override}...")
        movie = movie_client.lookup_by_imdb(imdb_override)
    if movie is None and title_hint:
        set_phase(f"Looking up movie '{title_hint}'...")
        log(f"Looking up movie '{title_hint}'...")
        movie = movie_client.lookup_movie(title_hint, year=cfg.year_hint)
        if movie and imdb_override and not movie.imdb_id:
            movie.imdb_id = imdb_override

    if not movie:
        raise RuntimeError(
            f"Could not find movie '{imdb_override or title_hint}' in open metadata catalogs. "
            "Check the spelling or pass the IMDb ID with --imdb ttXXXXXXX."
        )

    yr_str = f" ({movie.year})" if movie.year else ""
    log(f"Resolved movie: {movie.title}{yr_str} [IMDb: {movie.imdb_id or 'unknown'}]")

    # If multiple files exist or subtitle verification requested, fetch the movie's transcript
    verify_with_subs = cfg.strategy == "subtitles" or len(files) > 1
    movie_index: Optional[TranscriptIndex] = None
    stop_reason: Optional[str] = None

    if verify_with_subs and movie.imdb_id and cfg.strategy != "filename":
        set_phase("Fetching reference movie subtitles for verification...")
        try:
            mdoc = osv3.get_movie_transcript(
                movie.imdb_id, movie.title, year=movie.year, preferred_lang=cfg.lang
            )
            if mdoc:
                movie_index = TranscriptIndex([mdoc])
                log("Loaded reference movie subtitle into cache.")
        except (RateLimitBudgetExceeded, RemoteRateLimitedError, CaptchaBlockedError) as exc:
            stop_reason = str(exc)
            log(f"Paused subtitle verification: {stop_reason}")

    actions: List[RenameAction] = []
    failures: List[Tuple[Path, str]] = []

    for i, video in enumerate(files, start=1):
        check_cancel()
        set_phase(f"Processing {i}/{len(files)}: {video.name}")
        parsed = parse_media_filename(video)

        if movie_index is not None:
            sub_res = get_media_extraction_cached(
                video, cache=cache, lang=cfg.lang, max_cues=cfg.max_cues, extractor=cfg.extractor
            )
            if sub_res.lines:
                match = movie_index.match(sub_res.lines, min_confidence=cfg.min_confidence, min_margin=0.0)
                if match and match.is_confident:
                    act = _build_movie_action(
                        video=video,
                        output_root=output_root,
                        cfg=cfg,
                        title=movie.title,
                        year=movie.year,
                        imdb_id=movie.imdb_id,
                        edition=parsed.edition,
                        confidence=match.best.score,
                        margin=match.best.score,
                        match_method="subtitle",
                        matched_phrases=match.best.matched_phrases,
                    )
                    actions.append(act)
                    log(f"[{i}/{len(files)}] {video.name} -> {act.display_label} ({match.best.score:.1%} subtitle match)")
                    continue
                elif len(files) > 1 or cfg.strategy == "subtitles":
                    score_str = f"{match.best.score:.1%}" if match else "0%"
                    failures.append(
                        (video, f"Subtitle dialogue did not match '{movie.title}' ({score_str}) — possibly an extra/featurette")
                    )
                    continue
            elif cfg.strategy == "subtitles":
                failures.append((video, sub_res.error or "No subtitles extracted for verification"))
                continue

        # Single movie file (or filename strategy)
        act = _build_movie_action(
            video=video,
            output_root=output_root,
            cfg=cfg,
            title=movie.title,
            year=movie.year,
            imdb_id=movie.imdb_id,
            edition=parsed.edition,
            confidence=movie.score,
            margin=movie.score,
            match_method="filename",
            note="Matched via canonical movie metadata",
        )
        actions.append(act)
        log(f"[{i}/{len(files)}] {video.name} -> {act.display_label}")

    return IdentifyResult(actions=actions, failures=failures, stop_reason=stop_reason)


def identify_auto(
    files: List[Path],
    output_root: Path,
    cache: MediaCache,
    http: PoliteHttpClient,
    cfg: IdentifyConfig,
    log_cb: Optional[Callable[[str], None]] = None,
    phase_cb: Optional[Callable[[str], None]] = None,
    cancel_check: Optional[Callable[[], None]] = None,
) -> IdentifyResult:
    """Unbiased auto-identification for mixed movies & TV episodes across all video formats.

    For each file:
      1. Parses filename/folder hints (and container metadata for MP4/MKV).
      2. If strategy allows and a clear movie or TV hint exists, resolves canonical
         metadata via Cinemeta/IMDb (movies) or TVmaze (TV episodes) — works even
         with zero subtitles on AVI/MP4/MKV/MOV/TS/WMV!
      3. If the filename is unlabeled/generic (e.g. title_t01.mkv, disc2_03.mp4)
         or strategy is 'subtitles', extracts subtitles and identifies via
         QuoDB dialogue quote search + OpenSubtitles v3 + TVmaze/Cinemeta verification.
    """
    log = log_cb or (lambda _m: None)
    set_phase = phase_cb or (lambda _p: None)
    check_cancel = cancel_check or (lambda: None)

    movie_client = MovieMetadataClient(http)
    tvmaze_client = TVMazeClient(http)
    quodb = QuoDBClient(http)
    osv3 = OpenSubtitlesV3Client(http, cache)

    actions: List[RenameAction] = []
    failures: List[Tuple[Path, str]] = []
    stop_reason: Optional[str] = None

    # In-run memoization so folders with 20 episodes of the same show only look up the show once
    tvmaze_by_key: Dict[Tuple[str, Optional[int]], Optional[TVMazeShow]] = {}
    series_indexes: Dict[str, Tuple[TranscriptIndex, TVMazeShow]] = {}

    for i, video in enumerate(files, start=1):
        check_cancel()
        set_phase(f"Identifying {i}/{len(files)}: {video.name}")
        parsed = parse_media_filename(video)

        sub_res: Optional[MediaExtractionResult] = None
        if not parsed.has_usable_hint or cfg.strategy == "subtitles":
            sub_res = get_media_extraction_cached(
                video, cache=cache, lang=cfg.lang, max_cues=cfg.max_cues, extractor=cfg.extractor
            )
            if not parsed.has_usable_hint:
                parsed = _merge_container_hint(parsed, sub_res.container_metadata)

        # --- Path A: Filename / Container Metadata Identification ---
        if cfg.strategy != "subtitles" and parsed.has_usable_hint:
            # A1: TV Episode hint (has show name + SxxExx)
            if parsed.media_type == "episode" and parsed.season is not None and parsed.episode is not None:
                try:
                    show_obj: Optional[TVMazeShow] = None
                    if parsed.imdb_id:
                        show_obj = tvmaze_client.lookup_by_imdb(parsed.imdb_id)
                    if show_obj is None and parsed.title:
                        mkey = (parsed.title.lower(), parsed.year)
                        if mkey not in tvmaze_by_key:
                            tvmaze_by_key[mkey] = tvmaze_client.lookup_show(parsed.title, year=parsed.year)
                        show_obj = tvmaze_by_key[mkey]
                except (RateLimitBudgetExceeded, RemoteRateLimitedError) as exc:
                    stop_reason = str(exc)
                    failures.append((video, f"Deferred (request limit): {stop_reason}"))
                    break

                if show_obj is not None:
                    ep_title = show_obj.episodes.get((parsed.season, parsed.episode), parsed.episode_title)
                    act = _build_episode_action(
                        video=video,
                        output_root=output_root,
                        cfg=cfg,
                        show_name=show_obj.name,
                        year=show_obj.year,
                        season=parsed.season,
                        episode=parsed.episode,
                        episode_end=parsed.episode_end,
                        episode_title=ep_title,
                        imdb_id=show_obj.imdb_id or parsed.imdb_id,
                        tvdb_id=show_obj.tvdb_id or parsed.tvdb_id,
                        confidence=0.95,
                        margin=0.95,
                        match_method="filename",
                        note="Identified via filename + TVmaze metadata",
                    )
                    actions.append(act)
                    log(f"[{i}/{len(files)}] {video.name} -> {act.display_label} (filename+TVmaze)")
                    continue

            # A2: Movie hint (or direct IMDb ID without SxxExx)
            elif parsed.media_type == "movie" or (parsed.imdb_id and parsed.season is None):
                try:
                    movie_obj: Optional[MovieInfo] = None
                    if parsed.imdb_id:
                        movie_obj = movie_client.lookup_by_imdb(parsed.imdb_id)
                    if movie_obj is None and parsed.title:
                        movie_obj = movie_client.lookup_movie(parsed.title, year=parsed.year)
                except (RateLimitBudgetExceeded, RemoteRateLimitedError) as exc:
                    stop_reason = str(exc)
                    failures.append((video, f"Deferred (request limit): {stop_reason}"))
                    break

                if movie_obj is not None:
                    act = _build_movie_action(
                        video=video,
                        output_root=output_root,
                        cfg=cfg,
                        title=movie_obj.title,
                        year=movie_obj.year,
                        imdb_id=movie_obj.imdb_id or parsed.imdb_id,
                        edition=parsed.edition,
                        confidence=movie_obj.score,
                        margin=movie_obj.score,
                        match_method="filename",
                        note="Identified via filename + open movie catalog",
                    )
                    actions.append(act)
                    log(f"[{i}/{len(files)}] {video.name} -> {act.display_label} (filename+catalog)")
                    continue

            if cfg.strategy == "filename":
                failures.append(
                    (video, f"Could not resolve '{parsed.title or video.name}' in online metadata catalogs")
                )
                continue

        # --- Path B: Subtitle Dialogue Identification (unlabeled rips or subtitles strategy) ---
        if cfg.strategy == "filename":
            failures.append(
                (video, "Filename is generic/unlabeled (switch strategy to Auto or Subtitles to identify by dialogue)")
            )
            continue

        if sub_res is None:
            sub_res = get_media_extraction_cached(
                video, cache=cache, lang=cfg.lang, max_cues=cfg.max_cues, extractor=cfg.extractor
            )

        if not sub_res.lines:
            failures.append((video, sub_res.error or "No subtitle lines extracted and filename was unlabeled"))
            log(f"Skipped {video.name}: {sub_res.error or 'No subtitles found'}")
            continue

        quotes = select_distinctive_quotes(sub_res.lines, count=cfg.quotes_per_file)
        if not quotes:
            failures.append((video, "Could not select distinctive dialogue quotes from subtitles"))
            continue

        try:
            hits = quodb.identify_by_quotes(quotes, max_queries=cfg.quotes_per_file)
        except (RateLimitBudgetExceeded, RemoteRateLimitedError) as exc:
            stop_reason = str(exc)
            failures.append((video, f"Deferred (request limit): {stop_reason}"))
            break

        if not hits:
            failures.append(
                (video, "No matches returned by dialogue quote search (try --movie or --show if you know the title)")
            )
            continue

        top = hits[0]
        log(
            f"{video.name}: top dialogue candidate '{top.title}' ({top.year or '?'}) "
            f"[IMDb: {top.imdb_id or '?'}, votes: {top.votes}/{len(quotes)}]"
        )

        matched_act: Optional[RenameAction] = None
        tvm_show: Optional[TVMazeShow] = None

        # Check whether candidate is a TV series (TVmaze) or Movie (Cinemeta/OpenSubtitles)
        if top.imdb_id:
            try:
                tvm_show = tvmaze_client.lookup_by_imdb(top.imdb_id)
            except (RateLimitBudgetExceeded, RemoteRateLimitedError) as exc:
                stop_reason = str(exc)

        if tvm_show and tvm_show.imdb_id:
            if tvm_show.imdb_id not in series_indexes:
                try:
                    eps = tvm_show.to_episode_refs()
                    docs, sr = osv3.fetch_series_transcripts(eps, preferred_lang=cfg.lang)
                    if sr:
                        stop_reason = sr
                    if docs:
                        series_indexes[tvm_show.imdb_id] = (TranscriptIndex(docs), tvm_show)
                except (RateLimitBudgetExceeded, RemoteRateLimitedError) as exc:
                    stop_reason = str(exc)

            if tvm_show.imdb_id in series_indexes:
                s_idx, tvm = series_indexes[tvm_show.imdb_id]
                sres = s_idx.match(
                    sub_res.lines,
                    min_confidence=cfg.min_confidence,
                    min_margin=cfg.min_margin,
                )
                if sres and sres.is_confident:
                    bdoc = sres.best.doc
                    canon_show, yr, ep_title, imdb_id, tvdb_id = _enrich_episode_metadata(bdoc, tvm)
                    matched_act = _build_episode_action(
                        video=video,
                        output_root=output_root,
                        cfg=cfg,
                        show_name=canon_show,
                        year=yr,
                        season=bdoc.season or 0,
                        episode=bdoc.episode or 0,
                        episode_end=None,
                        episode_title=ep_title,
                        imdb_id=imdb_id,
                        tvdb_id=tvdb_id,
                        confidence=sres.best.score,
                        margin=sres.margin,
                        match_method="subtitle",
                        matched_phrases=sres.best.matched_phrases,
                    )

        # Movie subtitle verification via OpenSubtitles v3
        if matched_act is None and top.imdb_id and not tvm_show:
            try:
                mdoc = osv3.get_movie_transcript(
                    top.imdb_id, top.title, year=top.year, preferred_lang=cfg.lang
                )
            except (RateLimitBudgetExceeded, RemoteRateLimitedError) as exc:
                stop_reason = str(exc)
                failures.append((video, f"Deferred (request limit): {stop_reason}"))
                break

            canon_title = top.title
            canon_year = top.year
            try:
                meta_movie = movie_client.lookup_by_imdb(top.imdb_id)
                if meta_movie:
                    canon_title = meta_movie.title or canon_title
                    canon_year = meta_movie.year or canon_year
            except (RateLimitBudgetExceeded, RemoteRateLimitedError):
                pass

            if mdoc:
                idx_m = TranscriptIndex([mdoc])
                mres = idx_m.match(sub_res.lines, min_confidence=cfg.min_confidence, min_margin=0.0)
                if mres and mres.is_confident:
                    matched_act = _build_movie_action(
                        video=video,
                        output_root=output_root,
                        cfg=cfg,
                        title=canon_title,
                        year=canon_year,
                        imdb_id=top.imdb_id,
                        edition=parsed.edition,
                        confidence=mres.best.score,
                        margin=mres.margin,
                        match_method="subtitle",
                        matched_phrases=mres.best.matched_phrases,
                    )

        # Fallback: multi-quote consensus for movies
        if matched_act is None and top.votes >= 2 and not tvm_show:
            conf = top.votes / max(1, len(quotes))
            matched_act = _build_movie_action(
                video=video,
                output_root=output_root,
                cfg=cfg,
                title=top.title,
                year=top.year,
                imdb_id=top.imdb_id or None,
                edition=parsed.edition,
                confidence=conf,
                margin=conf,
                match_method="quote",
                matched_phrases=top.matched_quotes[:3],
                note="Matched by multi-quote dialogue consensus",
            )

        if matched_act:
            actions.append(matched_act)
            log(f"[{i}/{len(files)}] {video.name} -> {matched_act.display_label} ({matched_act.confidence:.1%})")
        else:
            failures.append(
                (video, f"Could not verify match with sufficient confidence (best guess: {top.title})")
            )

        if stop_reason:
            break

    return IdentifyResult(actions=actions, failures=failures, stop_reason=stop_reason)


def identify_media_batch(
    files: List[Path],
    output_root: Path,
    cache: MediaCache,
    http: PoliteHttpClient,
    cfg: IdentifyConfig,
    log_cb: Optional[Callable[[str], None]] = None,
    phase_cb: Optional[Callable[[str], None]] = None,
    cancel_check: Optional[Callable[[], None]] = None,
) -> IdentifyResult:
    """Dispatch identification based on cfg.mode ('auto', 'movie', or 'series')."""
    if cfg.mode == "series":
        return identify_known_series(
            files, output_root, cache, http, cfg, log_cb=log_cb, phase_cb=phase_cb, cancel_check=cancel_check
        )
    if cfg.mode == "movie":
        return identify_known_movie(
            files, output_root, cache, http, cfg, log_cb=log_cb, phase_cb=phase_cb, cancel_check=cancel_check
        )
    return identify_auto(
        files, output_root, cache, http, cfg, log_cb=log_cb, phase_cb=phase_cb, cancel_check=cancel_check
    )
