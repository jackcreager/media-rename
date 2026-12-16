"""Pure-Python media filename & folder parser for movies and TV episodes.

Extracts structured hints (media type, title, year, season/episode/multi-episode,
edition tags, provider IDs) from messy scene/download/library filenames while
recognizing generic or obfuscated rip names (e.g. title_t01.mkv, VTS_01_1.mp4)
so content-based subtitle identification can take over automatically.
"""

from __future__ import annotations

import datetime
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

_CURRENT_MAX_YEAR = max(2030, datetime.date.today().year + 2)

# Provider IDs embedded in filenames or folders (Plex/Jellyfin tags)
_IMDB_TAG_RE = re.compile(r"[\{\[\(\s\-]?(?:imdb(?:id)?[\-_:\s]*)?(tt\d{6,9})[\}\]\)]?", re.IGNORECASE)
_TVDB_TAG_RE = re.compile(r"[\{\[]tvdb(?:id)?[\-_: ](\d+)[\}\]]", re.IGNORECASE)
_TMDB_TAG_RE = re.compile(r"[\{\[]tmdb(?:id)?[\-_: ](\d+)[\}\]]", re.IGNORECASE)

# Explicit Plex {edition-...} tag
_EXPLICIT_EDITION_RE = re.compile(r"\{edition-([^}]+)\}", re.IGNORECASE)

# Common release editions
_EDITION_PATTERNS = [
    (re.compile(r"\bdirector'?s[\s._-]+cut\b", re.IGNORECASE), "Director's Cut"),
    (re.compile(r"\bextended[\s._-]+(?:edition|cut)\b", re.IGNORECASE), "Extended Edition"),
    (re.compile(r"\bextended\b", re.IGNORECASE), "Extended"),
    (re.compile(r"\bunrated[\s._-]+(?:edition|cut)?\b", re.IGNORECASE), "Unrated"),
    (re.compile(r"\btheatrical[\s._-]+(?:cut|edition)\b", re.IGNORECASE), "Theatrical Cut"),
    (re.compile(r"\bfinal[\s._-]+cut\b", re.IGNORECASE), "Final Cut"),
    (re.compile(r"\bspecial[\s._-]+edition\b", re.IGNORECASE), "Special Edition"),
    (re.compile(r"\bultimate[\s._-]+(?:edition|cut)\b", re.IGNORECASE), "Ultimate Edition"),
    (re.compile(r"\bcollector'?s[\s._-]+edition\b", re.IGNORECASE), "Collector's Edition"),
    (re.compile(r"\bimax[\s._-]+(?:edition|enhanced)?\b", re.IGNORECASE), "IMAX"),
    (re.compile(r"\bremastered\b", re.IGNORECASE), "Remastered"),
    (re.compile(r"\b3d\b", re.IGNORECASE), "3D"),
]

# TV Episode patterns (ordered most-specific first)
_TV_PATTERNS = [
    # S01E02E03, S01E02-E03, S01E02-03, S01.E02
    re.compile(
        r"(?P<prefix>.*?)(?:^|[\s._\-\(\[])"
        r"S(?P<season>\d{1,3})[\s._-]*E(?P<ep>\d{1,3})"
        r"(?:(?:\s*-\s*E?|\s*E)(?P<ep_end>\d{1,3}))?"
        r"(?=$|[\s._\-\)\]])(?P<suffix>.*)",
        re.IGNORECASE,
    ),
    # 1x02, 01x02-03
    re.compile(
        r"(?P<prefix>.*?)(?:^|[\s._\-\(\[])"
        r"(?P<season>\d{1,2})x(?P<ep>\d{2,3})"
        r"(?:-(?P<ep_end>\d{2,3}))?"
        r"(?=$|[\s._\-\)\]])(?P<suffix>.*)",
        re.IGNORECASE,
    ),
    # Season 1 Episode 2
    re.compile(
        r"(?P<prefix>.*?)(?:^|[\s._\-])"
        r"Season[\s._-]*(?P<season>\d{1,2})[\s._-]+Episode[\s._-]*(?P<ep>\d{1,3})"
        r"(?=$|[\s._\-])(?P<suffix>.*)",
        re.IGNORECASE,
    ),
]

# Episode-only pattern when parent folder provides show + season (e.g. "Season 01/E04 - Title.mkv")
_EP_ONLY_RE = re.compile(
    r"^(?:Episode|Ep|E)[\s._-]*(?P<ep>\d{1,3})(?:-(?:E)?(?P<ep_end>\d{1,3}))?(?:[\s._\-]+(?P<rest>.*))?$",
    re.IGNORECASE,
)
_SEASON_FOLDER_RE = re.compile(r"^(?:Season|Series|S)[\s._-]*(?P<season>\d{1,2})$", re.IGNORECASE)
_SPECIALS_FOLDER_RE = re.compile(r"^Specials?$", re.IGNORECASE)

# Release / technical junk markers that indicate where a movie/show title ends
_TECH_TAG_RE = re.compile(
    r"(?:^|[\s._\-\[\(])("
    r"2160p|1080p|1080i|720p|576p|480p|4k|uhd|fhd|hd|"
    r"bluray|blu[\s._-]?ray|bdrip|brrip|remux|web[\s._-]?dl|webrip|web|hdtv|pdtv|"
    r"dvdrip|dvd|hdcam|cam|ts|telesync|screener|dvdscr|amzn|nf|dsnp|hmax|atvp|pcok|"
    r"x264|x265|h[\s._-]?264|h[\s._-]?265|hevc|avc|av1|xvid|divx|mpeg2|vc[\s._-]?1|"
    r"10bit|8bit|hdr10\+?|hdr|dv|dovi|dolby[\s._-]?vision|sdr|"
    r"aac\d?(?:\.\d)?|ac3|eac3|ddp?\d(?:\.\d)?|dd\+?|dts(?:[\s._-]?hd)?(?:[\s._-]?ma)?|truehd|atmos|flac|mp3|opus|lpcm|"
    r"5\.1|7\.1|2\.0|multi|dual[\s._-]?audio|proper|repack|internal|limited|uncut|"
    r"yify|yts|rarbg|eztv|ettv|sparks|geckos|ntb|ntg|flux|framestor|cinefile"
    r")(?=$|[\s._\-\]\)])",
    re.IGNORECASE,
)

# Generic / obfuscated disc rip or camera filenames that carry no real media title
_GENERIC_STEM_PATTERNS = [
    re.compile(r"^(?:title|track|chapter|disc|disk|clip|video|movie|vid|mov|file|rip|part|ep|episode|feature)[_\-\s]*[a-z]?\d+(?:[_\-\s]*[a-z]?\d+)*$", re.IGNORECASE),
    re.compile(r"^[a-z]\d+[_\-]t\d+$", re.IGNORECASE),  # MakeMKV B1_t00, A1_t04
    re.compile(r"^vts[_\s]*\d+[_\s]*\d+$", re.IGNORECASE),  # DVD VTS_01_1
    re.compile(r"^(?:img|mvi|dji|gop|gopr|pxl|dsc|rec)[_\-\s]*\d+$", re.IGNORECASE),
    re.compile(r"^(?:disc|disk)\s*\d+[\s._\-]*(?:title|t|track|ep)?\s*\d*$", re.IGNORECASE),
    re.compile(r"^\d{1,6}$"),
    re.compile(r"^[0-9a-f]{8,}$", re.IGNORECASE),  # hex hash
    re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE),
    re.compile(r"^(?:unknown|untitled|sample|test|temp|new|output|encode|merged|muxed)[_\-\s\d]*$", re.IGNORECASE),
]

_GENERIC_FOLDER_NAMES = {
    "downloads", "download", "movies", "movie", "films", "film", "tv", "tv shows",
    "shows", "series", "media", "video", "videos", "unsorted", "incoming", "inbox",
    "rips", "bluray", "dvd", "plex", "jellyfin", "temp", "tmp", "desktop", "documents",
    "new folder", "output", "library",
}


@dataclass
class ParsedFilename:
    media_type: str = "unknown"  # "movie", "episode", "unknown"
    title: str = ""
    year: Optional[int] = None
    season: Optional[int] = None
    episode: Optional[int] = None
    episode_end: Optional[int] = None
    episode_title: str = ""
    edition: str = ""
    imdb_id: Optional[str] = None
    tvdb_id: Optional[str] = None
    tmdb_id: Optional[str] = None
    is_generic: bool = False

    @property
    def has_usable_hint(self) -> bool:
        if self.imdb_id:
            return True
        if self.is_generic or not self.title or len(self.title) < 2:
            return False
        if self.media_type == "episode":
            return self.season is not None and self.episode is not None
        return self.media_type == "movie"


def is_generic_stem(stem: str) -> bool:
    """Return True if a filename stem looks like an unlabeled rip/camera/generic ID."""
    cleaned = stem.strip()
    if not cleaned:
        return True
    # Strip trailing copy markers like "_dup", " (1)" (never strip 4-digit release years like "(2019)")
    base = re.sub(r"[\s._\-]*(?:dup|copy|\(\d{1,2}\))$", "", cleaned, flags=re.IGNORECASE).strip()
    if not base:
        return True
    for pat in _GENERIC_STEM_PATTERNS:
        if pat.fullmatch(base):
            return True
    # Catch MakeMKV-style names like "ShowDisc1_t04" or "disc2_t01"
    if re.search(r"(?:^|[\s._\-])(?:disc|disk)\d*[\s._\-]*t\d+$", base, re.IGNORECASE):
        return True
    if re.search(r"(?:^|[\s._\-])t\d{2}$", base, re.IGNORECASE) and re.search(r"(?:title|disc|disk|bluray|dvd|rip)", base, re.IGNORECASE):
        return True
    return False


def _clean_title_segment(raw: str) -> str:
    """Convert dot/underscore-separated release text into a readable title."""
    s = raw
    # Remove explicit ID/edition tags
    s = _EXPLICIT_EDITION_RE.sub(" ", s)
    s = _IMDB_TAG_RE.sub(" ", s)
    s = _TVDB_TAG_RE.sub(" ", s)
    s = _TMDB_TAG_RE.sub(" ", s)
    # Remove bracketed release groups like [YTS.MX] or [1080p]
    s = re.sub(r"\[[^\]]*\]", " ", s)
    s = re.sub(r"\{[^}]*\}", " ", s)
    # Remove trailing release group after hyphen if preceded by tech tags or whitespace
    s = re.sub(r"[\._]+", " ", s)
    s = re.sub(r"\(\s*\)", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" -–—._")
    return s


def _strip_tech_and_edition(raw: str) -> Tuple[str, str]:
    """Strip technical tags and extract any recognized edition label."""
    edition = ""
    m_exp = _EXPLICIT_EDITION_RE.search(raw)
    if m_exp:
        edition = m_exp.group(1).strip()
        raw = raw[: m_exp.start()] + " " + raw[m_exp.end() :]

    if not edition:
        for pat, label in _EDITION_PATTERNS:
            m = pat.search(raw)
            if m:
                edition = label
                raw = raw[: m.start()] + " " + raw[m.end() :]
                break

    m_tech = _TECH_TAG_RE.search(raw)
    if m_tech:
        raw = raw[: m_tech.start()]

    return raw, edition


def _extract_year_from_title(text: str) -> Tuple[str, Optional[int]]:
    """Extract the release year from a cleaned title string without eating numeric titles.

    Handles edge cases like:
      - "2001 A Space Odyssey (1968)" -> ("2001 A Space Odyssey", 1968)
      - "Blade Runner 2049 2017" -> ("Blade Runner 2049", 2017)
      - "1917 2019" -> ("1917", 2019)
      - "1917" -> ("1917", None)
    """
    # Prefer parenthesized year first: "Title (2010)"
    paren_matches = list(re.finditer(r"\(\s*((?:19|20)\d{2})\s*\)", text))
    for m in reversed(paren_matches):
        yr = int(m.group(1))
        if 1900 <= yr <= _CURRENT_MAX_YEAR:
            before = text[: m.start()].strip(" -–—._")
            if before:
                return before, yr

    # Bare 4-digit year token after at least one leading word
    tokens = list(re.finditer(r"(?:^|[\s._\-])((?:19|20)\d{2})(?=$|[\s._\-])", text))
    for m in reversed(tokens):
        yr = int(m.group(1))
        if 1900 <= yr <= _CURRENT_MAX_YEAR:
            before = text[: m.start()].strip(" -–—._")
            if before:
                return before, yr

    return text.strip(" -–—._"), None


def _extract_provider_ids(text: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    imdb_id = None
    tvdb_id = None
    tmdb_id = None
    m_imdb = _IMDB_TAG_RE.search(text)
    if m_imdb:
        imdb_id = m_imdb.group(1).lower()
    m_tvdb = _TVDB_TAG_RE.search(text)
    if m_tvdb:
        tvdb_id = m_tvdb.group(1)
    m_tmdb = _TMDB_TAG_RE.search(text)
    if m_tmdb:
        tmdb_id = m_tmdb.group(1)
    return imdb_id, tvdb_id, tmdb_id


def _infer_show_from_parents(path: Path) -> Tuple[str, Optional[int], Optional[int]]:
    """Inspect parent folders for 'Show Name (Year)/Season XX/' structure."""
    parent = path.parent
    season_from_dir: Optional[int] = None
    show_dir = parent

    m_s = _SEASON_FOLDER_RE.match(parent.name.strip())
    if m_s:
        season_from_dir = int(m_s.group("season"))
        show_dir = parent.parent
    elif _SPECIALS_FOLDER_RE.match(parent.name.strip()):
        season_from_dir = 0
        show_dir = parent.parent

    dir_name = show_dir.name.strip()
    if not dir_name or dir_name.lower() in _GENERIC_FOLDER_NAMES or is_generic_stem(dir_name):
        return "", None, season_from_dir

    raw_dir, _ = _strip_tech_and_edition(dir_name)
    cleaned = _clean_title_segment(raw_dir)
    show_title, show_year = _extract_year_from_title(cleaned)
    return show_title, show_year, season_from_dir


def parse_media_filename(path: Path) -> ParsedFilename:
    """Parse a video file path into structured movie or TV episode hints."""
    stem = unicodedata.normalize("NFC", path.stem.strip())
    parent_name = unicodedata.normalize("NFC", path.parent.name)
    grandparent_name = unicodedata.normalize("NFC", path.parent.parent.name)
    full_hint = f"{grandparent_name} {parent_name} {stem}"
    imdb_id, tvdb_id, tmdb_id = _extract_provider_ids(full_hint)

    # Check if filename is explicitly an episode-only name inside a Season folder
    parent_show, parent_year, parent_season = _infer_show_from_parents(path)

    # 1. Try explicit TV episode patterns in filename
    for pat in _TV_PATTERNS:
        m = pat.match(stem)
        if not m:
            continue
        season = int(m.group("season"))
        ep = int(m.group("ep"))
        ep_end_raw = m.groupdict().get("ep_end")
        ep_end = int(ep_end_raw) if ep_end_raw and int(ep_end_raw) > ep else None

        prefix_raw, edition = _strip_tech_and_edition(m.group("prefix") or "")
        show_clean = _clean_title_segment(prefix_raw)
        show_title, show_year = _extract_year_from_title(show_clean)

        if (not show_title or is_generic_stem(show_title)) and parent_show:
            show_title = parent_show
            if show_year is None:
                show_year = parent_year

        suffix_raw, suffix_edition = _strip_tech_and_edition(m.group("suffix") or "")
        ep_title = _clean_title_segment(suffix_raw)
        # Drop trailing release group like "-GROUP" if it's a single uppercase/short token after dash
        ep_title = re.sub(r"\s*-\s*[A-Za-z0-9]+$", "", ep_title).strip()

        return ParsedFilename(
            media_type="episode",
            title=show_title,
            year=show_year,
            season=season,
            episode=ep,
            episode_end=ep_end,
            episode_title=ep_title,
            edition=edition or suffix_edition,
            imdb_id=imdb_id,
            tvdb_id=tvdb_id,
            tmdb_id=tmdb_id,
            is_generic=not bool(show_title),
        )

    # 2. Check episode-only filename inside a Season folder (e.g. "Show/Season 01/E03 - Title.mkv")
    if parent_season is not None and parent_show:
        m_ep = _EP_ONLY_RE.match(stem)
        if m_ep:
            ep = int(m_ep.group("ep"))
            ep_end_raw = m_ep.group("ep_end")
            ep_end = int(ep_end_raw) if ep_end_raw and int(ep_end_raw) > ep else None
            rest_raw, edition = _strip_tech_and_edition(m_ep.group("rest") or "")
            return ParsedFilename(
                media_type="episode",
                title=parent_show,
                year=parent_year,
                season=parent_season,
                episode=ep,
                episode_end=ep_end,
                episode_title=_clean_title_segment(rest_raw),
                edition=edition,
                imdb_id=imdb_id,
                tvdb_id=tvdb_id,
                tmdb_id=tmdb_id,
                is_generic=False,
            )

    # 3. Check if filename is generic / unlabeled rip (e.g. title_t01.mkv, disc2_03.mp4)
    if is_generic_stem(stem):
        # Check if parent folder is a specific movie folder like "Inception (2010)/title_t00.mkv"
        # Be conservative: if inside a folder with multiple video files, don't assume folder == single movie;
        # leave is_generic=True so subtitle identification handles it accurately!
        return ParsedFilename(
            media_type="unknown",
            title="",
            imdb_id=imdb_id,
            tvdb_id=tvdb_id,
            tmdb_id=tmdb_id,
            is_generic=True,
        )

    # 4. Parse as Movie candidate (Title + optional Year + optional Edition)
    work_stem, edition = _strip_tech_and_edition(stem)
    cleaned = _clean_title_segment(work_stem)
    title, year = _extract_year_from_title(cleaned)

    # Strip trailing release group suffix if still attached (e.g. "Inception-GROUP")
    if not year and "-" in title:
        left, right = title.rsplit("-", 1)
        if len(left.strip()) >= 3 and re.fullmatch(r"[A-Za-z0-9]{2,12}", right.strip()) and right.strip().isupper():
            title = left.strip()

    if not title or (year is None and is_generic_stem(title)):
        return ParsedFilename(
            media_type="unknown",
            title="",
            imdb_id=imdb_id,
            tvdb_id=tvdb_id,
            tmdb_id=tmdb_id,
            is_generic=True,
        )

    # If no year in filename, check if immediate parent folder has matching title + year
    if year is None and path.parent.name:
        p_raw, _ = _strip_tech_and_edition(path.parent.name)
        p_title, p_year = _extract_year_from_title(_clean_title_segment(p_raw))
        if p_year and p_title and p_title.lower() == title.lower():
            year = p_year

    return ParsedFilename(
        media_type="movie",
        title=title,
        year=year,
        edition=edition,
        imdb_id=imdb_id,
        tvdb_id=tvdb_id,
        tmdb_id=tmdb_id,
        is_generic=False,
    )
