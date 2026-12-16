"""Open metadata & subtitle clients for movies and TV shows (zero external deps, no API keys).

Primary open sources (CAPTCHA-free, no API keys required):
  - Cinemeta (v3-cinemeta.strem.io): Canonical movie & series titles, years, and IMDb IDs.
  - IMDb Public Suggestions (v3.sg.media-imdb.com): Fallback movie & series title/year/IMDb lookup.
  - TVmaze (api.tvmaze.com): Canonical TV show names, premiere years, IMDb/TVDB IDs,
    and full season/episode lists with official episode titles.
  - OpenSubtitles v3 (opensubtitles-v3.strem.io): Direct UTF-8 .srt downloads for
    any movie or TV episode by IMDb ID.
  - QuoDB (api.quodb.com): Dialogue quote search across movies & TV shows for
    identifying unlabeled rips.
"""

from __future__ import annotations

import difflib
import html
import json
import re
import unicodedata
import urllib.parse
from collections import Counter
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Callable, Dict, List, Optional, Tuple

from .cache import MediaCache
from .ebml_mkv import clean_subtitle_cue
from .http_client import PoliteHttpClient, RateLimitBudgetExceeded, RemoteRateLimitedError

CINEMETA_BASE = "https://v3-cinemeta.strem.io"
IMDB_SUGGEST_BASE = "https://v3.sg.media-imdb.com/suggestion"
TVMAZE_BASE = "https://api.tvmaze.com"
OSV3_BASE = "https://opensubtitles-v3.strem.io"
SUBSLIKESCRIPT_BASE = "https://subslikescript.com"
QUODB_BASE_HTTPS = "https://api.quodb.com"
QUODB_BASE_HTTP = "http://api.quodb.com"

_CAPTCHA_MARKERS = (
    "captcha-protect",
    "poj-captcha",
    "cf-browser-verification",
    "challenges.cloudflare.com",
    "verify you are human",
)


class CaptchaBlockedError(Exception):
    """Raised when a remote website returns an anti-bot or CAPTCHA challenge page."""


def _check_not_captcha(body: str, source_name: str) -> None:
    low = body[:4000].lower()
    if any(marker in low for marker in _CAPTCHA_MARKERS):
        raise CaptchaBlockedError(
            f"{source_name} returned a CAPTCHA/anti-bot challenge page and cannot be queried automatically."
        )


_LIGATURE_MAP = str.maketrans(
    {
        "æ": "ae",
        "Æ": "AE",
        "œ": "oe",
        "Œ": "OE",
        "ß": "ss",
        "ø": "o",
        "Ø": "O",
        "ł": "l",
        "Ł": "L",
        "đ": "d",
        "Đ": "D",
    }
)


def fold_diacritics(text: str) -> str:
    """Fold accented/decomposed Unicode characters to plain ASCII equivalents (e.g. Pokémon -> Pokemon, Nausicaä -> Nausicaa)."""
    translated = text.translate(_LIGATURE_MAP)
    decomposed = unicodedata.normalize("NFKD", translated)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def _clean_search_query(title: str) -> str:
    """Normalize a title into an API-friendly ASCII search string without stray dashes/accents."""
    folded = fold_diacritics(title)
    cleaned = re.sub(r"\s*[-–—:]\s*", " ", folded)
    return re.sub(r"\s+", " ", cleaned).strip()


def _norm_title(title: str) -> str:
    folded = fold_diacritics(title).lower()
    return re.sub(r"[^a-z0-9]+", " ", folded).strip()


def _title_similarity(a: str, b: str, allow_partial: bool = False) -> float:
    na = _norm_title(a)
    nb = _norm_title(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    # Strip leading articles for fairer comparison ("The Matrix" vs "Matrix")
    na_no_art = re.sub(r"^(?:the|a|an)\s+", "", na)
    nb_no_art = re.sub(r"^(?:the|a|an)\s+", "", nb)
    if na_no_art == nb_no_art:
        return 0.96
    ratio = difflib.SequenceMatcher(None, na, nb).ratio()
    if allow_partial and len(na) >= 3 and (na in nb or nb in na):
        return max(ratio, 0.85)
    return ratio


def _parse_year(raw: Any) -> Optional[int]:
    if isinstance(raw, int) and 1880 <= raw <= 2100:
        return raw
    if isinstance(raw, str):
        m = re.search(r"((?:18|19|20)\d{2})", raw)
        if m:
            return int(m.group(1))
    return None


def srt_text_to_plain_dialogue(raw_srt: str) -> str:
    """Convert raw SRT/VTT subtitle text into clean dialogue lines for matching."""
    text = raw_srt.replace("\r\n", "\n").replace("\r", "\n")
    lines: List[str] = []
    for raw_line in text.splitlines():
        s = raw_line.strip()
        if not s:
            continue
        if s.upper() == "WEBVTT" or s.isdigit():
            continue
        if "-->" in s:
            continue
        cleaned = clean_subtitle_cue(s, "S_TEXT/UTF8")
        if cleaned:
            lines.extend(cleaned)
    return "\n".join(lines)


@dataclass
class MovieInfo:
    title: str
    year: Optional[int] = None
    imdb_id: Optional[str] = None
    tmdb_id: Optional[str] = None
    score: float = 1.0


@dataclass
class SearchCandidate:
    media_type: str  # "series" or "movie"
    title: str
    url: str
    year: Optional[int] = None


@dataclass
class EpisodeRef:
    series_url: str
    episode_url: str
    show_name: str
    season: int
    episode: int
    episode_title: str
    year: Optional[int] = None
    imdb_id: Optional[str] = None


@dataclass
class TranscriptDoc:
    url: str
    media_type: str  # "episode" or "movie"
    show_name: str
    year: Optional[int]
    season: Optional[int]
    episode: Optional[int]
    episode_title: str
    transcript_text: str


@dataclass
class TVMazeShow:
    name: str
    year: Optional[int]
    imdb_id: Optional[str] = None
    tvdb_id: Optional[str] = None
    episodes: Dict[Tuple[int, int], str] = field(default_factory=dict)  # (S, E) -> title

    def to_episode_refs(self) -> List[EpisodeRef]:
        series_key = f"tvmaze://{self.imdb_id or self.name}"
        refs: List[EpisodeRef] = []
        for (season, episode), title in sorted(self.episodes.items()):
            ep_key = f"osv3://{self.imdb_id or self.name}/S{season:02d}E{episode:02d}"
            refs.append(
                EpisodeRef(
                    series_url=series_key,
                    episode_url=ep_key,
                    show_name=self.name,
                    season=season,
                    episode=episode,
                    episode_title=title,
                    year=self.year,
                    imdb_id=self.imdb_id,
                )
            )
        return refs


@dataclass
class QuoteSearchHit:
    title: str
    year: Optional[int]
    imdb_id: str
    votes: int
    matched_quotes: List[str] = field(default_factory=list)


# --- Movie Metadata Client (Cinemeta + IMDb Public Suggestions) ---


class MovieMetadataClient:
    """Resolve canonical movie titles, years, and IMDb IDs with no API keys."""

    def __init__(self, http: PoliteHttpClient):
        self.http = http

    def lookup_by_imdb(self, imdb_id: str) -> Optional[MovieInfo]:
        clean = imdb_id.strip().lower()
        if not re.fullmatch(r"tt\d{6,9}", clean):
            return None
        url = f"{CINEMETA_BASE}/meta/movie/{clean}.json"
        try:
            body = self.http.get_text(url, headers={"Accept": "application/json"})
            data = json.loads(body)
            meta = data.get("meta") if isinstance(data, dict) else None
            if isinstance(meta, dict) and meta.get("name"):
                return MovieInfo(
                    title=str(meta["name"]).strip(),
                    year=_parse_year(meta.get("releaseInfo") or meta.get("year")),
                    imdb_id=str(meta.get("imdb_id") or meta.get("id") or clean).strip(),
                    score=1.0,
                )
        except (RateLimitBudgetExceeded, RemoteRateLimitedError):
            raise
        except Exception:
            pass
        return None

    def _search_cinemeta(
        self, title: str, year: Optional[int] = None, allow_partial: bool = False
    ) -> List[MovieInfo]:
        clean_q = _clean_search_query(title)
        if not clean_q:
            return []
        encoded = urllib.parse.quote(clean_q)
        url = f"{CINEMETA_BASE}/catalog/movie/top/search={encoded}.json"
        try:
            body = self.http.get_text(url, headers={"Accept": "application/json"})
            data = json.loads(body)
        except (RateLimitBudgetExceeded, RemoteRateLimitedError):
            raise
        except Exception:
            return []

        metas = data.get("metas") if isinstance(data, dict) else None
        if not isinstance(metas, list):
            return []

        results: List[MovieInfo] = []
        for item in metas[:12]:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            cand_title = str(item["name"]).strip()
            cand_year = _parse_year(item.get("releaseInfo") or item.get("year"))
            cand_imdb = str(item.get("imdb_id") or item.get("id") or "").strip()
            if cand_imdb and not cand_imdb.startswith("tt"):
                cand_imdb = ""
            score = self._score_candidate(title, year, cand_title, cand_year, allow_partial=allow_partial)
            results.append(
                MovieInfo(title=cand_title, year=cand_year, imdb_id=cand_imdb or None, score=score)
            )
        results.sort(key=lambda m: m.score, reverse=True)
        return results

    def _search_imdb_suggest(
        self, title: str, year: Optional[int] = None, allow_partial: bool = False
    ) -> List[MovieInfo]:
        folded = fold_diacritics(title).lower()
        clean = re.sub(r"[^a-z0-9]+", "_", folded).strip("_")
        if not clean:
            return []
        first = clean[0]
        q_slug = urllib.parse.quote(f"{clean}_{year}" if year else clean)
        url = f"{IMDB_SUGGEST_BASE}/{first}/{q_slug}.json"
        try:
            body = self.http.get_text(url, headers={"Accept": "application/json"})
            data = json.loads(body)
        except (RateLimitBudgetExceeded, RemoteRateLimitedError):
            raise
        except Exception:
            return []

        entries = data.get("d") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            return []

        results: List[MovieInfo] = []
        for item in entries:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "").strip()
            if not item_id.startswith("tt"):
                continue
            qid = str(item.get("qid") or "").lower()
            if qid and qid not in {"movie", "tvmovie", "short", "video"}:
                continue
            cand_title = str(item.get("l") or "").strip()
            if not cand_title:
                continue
            cand_year = _parse_year(item.get("y"))
            score = self._score_candidate(title, year, cand_title, cand_year, allow_partial=allow_partial)
            results.append(MovieInfo(title=cand_title, year=cand_year, imdb_id=item_id, score=score))
        results.sort(key=lambda m: m.score, reverse=True)
        return results

    @staticmethod
    def _score_candidate(
        query_title: str,
        query_year: Optional[int],
        cand_title: str,
        cand_year: Optional[int],
        allow_partial: bool = False,
    ) -> float:
        sim = _title_similarity(query_title, cand_title, allow_partial=allow_partial)
        if query_year is not None and cand_year is not None:
            diff = abs(query_year - cand_year)
            if diff == 0:
                return min(1.0, sim * 0.85 + 0.15)
            if diff == 1:
                return sim * 0.82 + 0.08
            return sim * 0.45
        return sim * 0.90

    def search_movies(self, query: str, year: Optional[int] = None, limit: int = 8) -> List[MovieInfo]:
        """Interactive partial-title movie search across Cinemeta and IMDb suggestions."""
        cands = self._search_cinemeta(query, year=year, allow_partial=True)
        fallback = self._search_imdb_suggest(query, year=year, allow_partial=True)
        merged: List[MovieInfo] = []
        seen_keys: set = set()
        for item in sorted(cands + fallback, key=lambda m: m.score, reverse=True):
            key = item.imdb_id or (_norm_title(item.title), item.year)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            merged.append(item)
            if len(merged) >= limit:
                break
        return merged

    def lookup_movie(self, title: str, year: Optional[int] = None, min_score: float = 0.65) -> Optional[MovieInfo]:
        cands = self._search_cinemeta(title, year=year)
        if cands and cands[0].score >= min_score:
            return cands[0]
        fallback = self._search_imdb_suggest(title, year=year)
        combined = cands + fallback
        combined.sort(key=lambda m: m.score, reverse=True)
        if combined and combined[0].score >= min_score:
            return combined[0]
        return None


# --- TVmaze Metadata Client ---


class TVMazeClient:
    """Open TVmaze metadata lookup (no API key required)."""

    def __init__(self, http: PoliteHttpClient):
        self.http = http

    @staticmethod
    def _parse_show_payload(data: Any) -> Optional[TVMazeShow]:
        if not isinstance(data, dict) or not data.get("name"):
            return None
        name = str(data["name"]).strip()
        year = _parse_year(data.get("premiered"))

        externals = data.get("externals") or {}
        raw_imdb = externals.get("imdb")
        imdb_id = str(raw_imdb).strip() if raw_imdb else None
        raw_tvdb = externals.get("thetvdb")
        tvdb_id = str(raw_tvdb).strip() if raw_tvdb else None

        episodes: Dict[Tuple[int, int], str] = {}
        embedded = data.get("_embedded") or {}
        for ep in embedded.get("episodes") or []:
            s = ep.get("season")
            e = ep.get("number")
            t = ep.get("name")
            if isinstance(s, int) and isinstance(e, int) and isinstance(t, str):
                episodes[(s, e)] = t.strip()

        return TVMazeShow(
            name=name,
            year=year,
            imdb_id=imdb_id,
            tvdb_id=tvdb_id,
            episodes=episodes,
        )

    def _fetch_episodes_for_show_id(self, show_id: int) -> List[Dict[str, Any]]:
        ep_url = f"{TVMAZE_BASE}/shows/{show_id}/episodes?specials=1"
        body = self.http.get_text(ep_url, headers={"Accept": "application/json"})
        ep_list = json.loads(body)
        return ep_list if isinstance(ep_list, list) else []

    def search_shows(self, query: str, limit: int = 8) -> List[TVMazeShow]:
        """Interactive partial-title TV series search via TVmaze."""
        clean_q = _clean_search_query(query)
        if not clean_q:
            return []
        encoded = urllib.parse.quote_plus(clean_q)
        search_url = f"{TVMAZE_BASE}/search/shows?q={encoded}"
        try:
            body = self.http.get_text(search_url, headers={"Accept": "application/json"})
            items = json.loads(body)
        except (RateLimitBudgetExceeded, RemoteRateLimitedError):
            raise
        except Exception:
            return []
        if not isinstance(items, list):
            return []

        results: List[TVMazeShow] = []
        seen: set = set()
        for entry in items:
            raw_show = entry.get("show") if isinstance(entry, dict) else None
            parsed = self._parse_show_payload(raw_show)
            if not parsed:
                continue
            key = parsed.imdb_id or (_norm_title(parsed.name), parsed.year)
            if key in seen:
                continue
            seen.add(key)
            results.append(parsed)
            if len(results) >= limit:
                break
        return results

    def lookup_show(self, show_name: str, year: Optional[int] = None) -> Optional[TVMazeShow]:
        clean_q = _clean_search_query(show_name) or show_name.strip()
        encoded = urllib.parse.quote_plus(clean_q)
        if year is not None:
            # Disambiguate shows sharing a title (e.g. remakes / regional versions) using year
            search_url = f"{TVMAZE_BASE}/search/shows?q={encoded}"
            try:
                body = self.http.get_text(search_url, headers={"Accept": "application/json"})
                items = json.loads(body)
                if isinstance(items, list) and items:
                    best_show_dict = None
                    best_score = -1.0
                    for entry in items:
                        show = entry.get("show") if isinstance(entry, dict) else None
                        if not isinstance(show, dict) or not show.get("name"):
                            continue
                        sim = _title_similarity(show_name, str(show["name"]))
                        s_year = _parse_year(show.get("premiered"))
                        if s_year == year:
                            sc = sim + 0.35
                        elif s_year is not None and abs(s_year - year) == 1:
                            sc = sim + 0.15
                        else:
                            sc = sim
                        if sc > best_score:
                            best_score = sc
                            best_show_dict = show
                    if best_show_dict and best_show_dict.get("id"):
                        eps = self._fetch_episodes_for_show_id(int(best_show_dict["id"]))
                        best_show_dict["_embedded"] = {"episodes": eps}
                        return self._parse_show_payload(best_show_dict)
            except (RateLimitBudgetExceeded, RemoteRateLimitedError):
                raise
            except Exception:
                pass

        url = f"{TVMAZE_BASE}/singlesearch/shows?q={encoded}&embed=episodes"
        try:
            body = self.http.get_text(url, headers={"Accept": "application/json"})
            data = json.loads(body)
        except (RateLimitBudgetExceeded, RemoteRateLimitedError):
            raise
        except Exception:
            return None
        return self._parse_show_payload(data)

    def lookup_by_imdb(self, imdb_id: str) -> Optional[TVMazeShow]:
        clean_id = imdb_id.strip().lower()
        if not clean_id.startswith("tt"):
            return None
        url = f"{TVMAZE_BASE}/lookup/shows?imdb={urllib.parse.quote(clean_id)}"
        try:
            body = self.http.get_text(url, headers={"Accept": "application/json"})
            data = json.loads(body)
            if not isinstance(data, dict) or not data.get("id"):
                return None
            ep_list = self._fetch_episodes_for_show_id(int(data["id"]))
            data["_embedded"] = {"episodes": ep_list}
            return self._parse_show_payload(data)
        except (RateLimitBudgetExceeded, RemoteRateLimitedError):
            raise
        except Exception:
            return None


# --- OpenSubtitles v3 (Open Stremio Addon) Client ---


class OpenSubtitlesV3Client:
    """Fetches UTF-8 .srt subtitles via opensubtitles-v3.strem.io (no API key, no CAPTCHA)."""

    def __init__(self, http: PoliteHttpClient, cache: MediaCache):
        self.http = http
        self.cache = cache

    @staticmethod
    def _select_best_subtitle(subtitles: List[Dict[str, Any]], preferred_lang: str = "eng") -> Optional[Dict[str, Any]]:
        if not subtitles:
            return None
        pref = preferred_lang.lower().strip()
        pref2 = pref[:2]

        def score(item: Dict[str, Any]) -> Tuple[int, int, int, int]:
            lang = str(item.get("lang") or "").lower()
            fname = str(item.get("subtitleFileName") or item.get("url") or "").lower()
            enc = str(item.get("SubEncoding") or "").lower()

            if lang == pref or lang == pref2 or (pref in {"eng", "en"} and lang in {"eng", "en"}):
                lang_score = 3
            elif lang in {"eng", "en"}:
                lang_score = 1
            else:
                lang_score = 0

            not_forced = 0 if any(w in fname for w in ("forced", "foreign")) else 1
            utf8_bonus = 1 if "utf" in enc else 0
            non_hi = 0 if (".hi." in fname or "_hi." in fname or "sdh" in fname) else 1
            return (lang_score, not_forced, utf8_bonus, non_hi)

        best = max(subtitles, key=score)
        if score(best)[0] == 0:
            return None
        return best

    def _download_best_srt(self, index_url: str, preferred_lang: str = "eng") -> Optional[str]:
        body = self.http.get_text(index_url, headers={"Accept": "application/json"})
        data = json.loads(body)
        subtitles = data.get("subtitles") if isinstance(data, dict) else None
        if not isinstance(subtitles, list) or not subtitles:
            return None

        chosen = self._select_best_subtitle(subtitles, preferred_lang=preferred_lang)
        if not chosen or not chosen.get("url"):
            return None

        srt_raw = self.http.get_text(str(chosen["url"]), headers={"Accept": "text/plain,*/*"})
        _check_not_captcha(srt_raw, "OpenSubtitles v3")
        plain = srt_text_to_plain_dialogue(srt_raw)
        return plain if len(plain) >= 30 else None

    def get_episode_transcript(self, ep: EpisodeRef, preferred_lang: str = "eng") -> Optional[TranscriptDoc]:
        cached = self.cache.get_transcript(ep.episode_url)
        if cached:
            return TranscriptDoc(
                url=cached["url"],
                media_type=cached["media_type"],
                show_name=cached["show_name"],
                year=cached["year"],
                season=cached["season"],
                episode=cached["episode"],
                episode_title=cached["episode_title"],
                transcript_text=cached["transcript_text"],
            )

        if not ep.imdb_id:
            return None

        index_url = f"{OSV3_BASE}/subtitles/series/{ep.imdb_id}:{ep.season}:{ep.episode}.json"
        plain = self._download_best_srt(index_url, preferred_lang=preferred_lang)
        if not plain:
            return None

        self.cache.set_transcript(
            url=ep.episode_url,
            media_type="episode",
            show_name=ep.show_name,
            year=ep.year,
            season=ep.season,
            episode=ep.episode,
            episode_title=ep.episode_title,
            transcript_text=plain,
        )
        return TranscriptDoc(
            url=ep.episode_url,
            media_type="episode",
            show_name=ep.show_name,
            year=ep.year,
            season=ep.season,
            episode=ep.episode,
            episode_title=ep.episode_title,
            transcript_text=plain,
        )

    def get_movie_transcript(
        self,
        imdb_id: str,
        title: str,
        year: Optional[int] = None,
        preferred_lang: str = "eng",
    ) -> Optional[TranscriptDoc]:
        cache_key = f"osv3://{imdb_id}/movie"
        cached = self.cache.get_transcript(cache_key)
        if cached:
            return TranscriptDoc(
                url=cached["url"],
                media_type="movie",
                show_name=cached["show_name"],
                year=cached["year"],
                season=None,
                episode=None,
                episode_title="",
                transcript_text=cached["transcript_text"],
            )

        index_url = f"{OSV3_BASE}/subtitles/movie/{imdb_id}.json"
        plain = self._download_best_srt(index_url, preferred_lang=preferred_lang)
        if not plain:
            return None

        self.cache.set_transcript(
            url=cache_key,
            media_type="movie",
            show_name=title,
            year=year,
            season=None,
            episode=None,
            episode_title="",
            transcript_text=plain,
        )
        return TranscriptDoc(
            url=cache_key,
            media_type="movie",
            show_name=title,
            year=year,
            season=None,
            episode=None,
            episode_title="",
            transcript_text=plain,
        )

    def fetch_series_transcripts(
        self,
        episodes: List[EpisodeRef],
        preferred_lang: str = "eng",
        progress_cb: Optional[Callable[[int, int, EpisodeRef, bool], None]] = None,
    ) -> Tuple[List[TranscriptDoc], Optional[str]]:
        urls = [e.episode_url for e in episodes]
        cached_map = self.cache.list_cached_transcripts_for_urls(urls)

        docs: List[TranscriptDoc] = []
        uncached: List[EpisodeRef] = []
        for ep in episodes:
            row = cached_map.get(ep.episode_url)
            if row:
                docs.append(
                    TranscriptDoc(
                        url=row["url"],
                        media_type=row["media_type"],
                        show_name=row["show_name"],
                        year=row["year"],
                        season=row["season"],
                        episode=row["episode"],
                        episode_title=row["episode_title"],
                        transcript_text=row["transcript_text"],
                    )
                )
            else:
                uncached.append(ep)

        total = len(episodes)
        already = len(docs)
        stop_reason: Optional[str] = None

        for idx, ep in enumerate(uncached, start=1):
            if progress_cb:
                progress_cb(already + idx, total, ep, False)
            try:
                doc = self.get_episode_transcript(ep, preferred_lang=preferred_lang)
                if doc:
                    docs.append(doc)
            except (RateLimitBudgetExceeded, RemoteRateLimitedError, CaptchaBlockedError) as exc:
                stop_reason = str(exc)
                break
            except Exception:
                continue

        return docs, stop_reason


# --- QuoDB Dialogue Quote Search Client ---


class QuoDBClient:
    """Dialogue quote search via QuoDB public JSON endpoint (movies & TV shows)."""

    def __init__(self, http: PoliteHttpClient):
        self.http = http

    def search_quote(self, phrase: str, titles_per_page: int = 5) -> List[Dict[str, Any]]:
        encoded = urllib.parse.quote(phrase.strip())
        qs = f"titles_per_page={titles_per_page}&phrases_per_title=2&page=1"
        urls = [
            f"{QUODB_BASE_HTTPS}/search/{encoded}?{qs}",
            f"{QUODB_BASE_HTTP}/search/{encoded}?{qs}",
        ]
        for url in urls:
            try:
                body = self.http.get_text(url, headers={"Accept": "application/json"})
                data = json.loads(body)
                if isinstance(data, dict) and isinstance(data.get("docs"), list):
                    return data["docs"]
            except (RateLimitBudgetExceeded, RemoteRateLimitedError):
                raise
            except Exception:
                continue
        return []

    def identify_by_quotes(self, quotes: List[str], max_queries: int = 3) -> List[QuoteSearchHit]:
        votes: Counter = Counter()
        meta: Dict[Tuple[str, Optional[int]], str] = {}
        matched: Dict[Tuple[str, Optional[int]], List[str]] = {}

        for quote in quotes[:max_queries]:
            docs = self.search_quote(quote)
            seen_in_query: set = set()
            for doc in docs:
                title = str(doc.get("title") or "").strip()
                if not title:
                    continue
                year = _parse_year(doc.get("year"))
                imdb_id = str(doc.get("imdb") or "").strip()
                key = (title, year)
                if key in seen_in_query:
                    continue
                seen_in_query.add(key)
                votes[key] += 1
                if key not in meta or imdb_id:
                    meta[key] = imdb_id
                matched.setdefault(key, []).append(quote)

        return [
            QuoteSearchHit(
                title=title,
                year=year,
                imdb_id=meta.get((title, year), ""),
                votes=count,
                matched_quotes=matched.get((title, year), []),
            )
            for (title, year), count in votes.most_common()
        ]


# --- Optional Subslikescript HTML parser (explicit direct URL fallback) ---


class _LinkAndHeadingParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.h1_texts: List[str] = []
        self.links: List[Tuple[str, str]] = []
        self._in_h1 = False
        self._h1_buf: List[str] = []
        self._in_a = False
        self._a_href: Optional[str] = None
        self._a_buf: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag_l = tag.lower()
        attr_dict = {k.lower(): (v or "") for k, v in attrs}
        if tag_l == "h1":
            self._in_h1 = True
            self._h1_buf = []
        elif tag_l == "a" and "href" in attr_dict:
            self._in_a = True
            self._a_href = attr_dict["href"].strip()
            self._a_buf = []

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l == "h1" and self._in_h1:
            self._in_h1 = False
            text = re.sub(r"\s+", " ", "".join(self._h1_buf)).strip()
            if text:
                self.h1_texts.append(text)
        elif tag_l == "a" and self._in_a:
            self._in_a = False
            if self._a_href is not None:
                text = re.sub(r"\s+", " ", "".join(self._a_buf)).strip()
                self.links.append((self._a_href, text))
            self._a_href = None

    def handle_data(self, data: str) -> None:
        if self._in_h1:
            self._h1_buf.append(data)
        if self._in_a:
            self._a_buf.append(data)


class _TranscriptPageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.h1_text = ""
        self._in_h1 = False
        self._h1_buf: List[str] = []
        self._script_depth = 0
        self._script_buf: List[str] = []
        self._skip_depth = 0

    @property
    def transcript_text(self) -> str:
        raw = "".join(self._script_buf)
        lines = [re.sub(r"\s+", " ", ln).strip() for ln in raw.splitlines()]
        return "\n".join(ln for ln in lines if ln)

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag_l = tag.lower()
        attr_dict = {k.lower(): (v or "") for k, v in attrs}
        classes = set(attr_dict.get("class", "").split())
        if tag_l in ("script", "style"):
            self._skip_depth += 1
            return
        if tag_l == "h1":
            self._in_h1 = True
            self._h1_buf = []
        if self._script_depth > 0:
            self._script_depth += 1
            if tag_l in ("br", "p", "div"):
                self._script_buf.append("\n")
        elif tag_l == "div" and "full-script" in classes:
            self._script_depth = 1

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if tag_l == "h1" and self._in_h1:
            self._in_h1 = False
            if not self.h1_text:
                self.h1_text = re.sub(r"\s+", " ", "".join(self._h1_buf)).strip()
        if self._script_depth > 0:
            if tag_l in ("p", "div"):
                self._script_buf.append("\n")
            self._script_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_h1:
            self._h1_buf.append(data)
        if self._script_depth > 0:
            self._script_buf.append(data)


def _abs_url(base: str, href: str) -> str:
    if href.startswith("http://") or href.startswith("https://"):
        return href
    return urllib.parse.urljoin(base, href)


def _extract_title_and_year(raw: str) -> Tuple[str, Optional[int]]:
    cleaned = html.unescape(raw).strip()
    cleaned = re.sub(
        r"\s*(?:[-–—]\s*)?(?:full\s+)?(?:transcript|script)s?\b.*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    year: Optional[int] = None
    m = re.search(r"\((\d{4})(?:[–\-].*?)?\)", cleaned)
    if m:
        year = int(m.group(1))
        title = re.sub(r"\s*\(\d{4}(?:[–\-][^)]*)?\)", "", cleaned).strip()
    else:
        title = cleaned.strip()
    title = re.sub(r"[:\-–—\s]+$", "", title).strip()
    return title, year


def _clean_episode_title(raw_text: str, slug_fallback: str = "") -> str:
    text = html.unescape(raw_text).strip()
    text = re.sub(r"^(?:Episode\s+\d+\s*[:\-–.]?\s*|\d+\.\s*|S\d+E\d+\s*[:\-–]?\s*)", "", text, flags=re.IGNORECASE)
    text = text.strip()
    if not text and slug_fallback:
        text = urllib.parse.unquote(slug_fallback).replace("_", " ").strip()
    return text or "Untitled"


def parse_subslikescript_search_html(html_text: str) -> List[SearchCandidate]:
    _check_not_captcha(html_text, "Subslikescript")
    parser = _LinkAndHeadingParser()
    parser.feed(html_text)
    seen: set = set()
    candidates: List[SearchCandidate] = []
    for href, label in parser.links:
        if not href or not label:
            continue
        m_series = re.fullmatch(r"/?series/[^/?#]+", href.strip())
        m_movie = re.fullmatch(r"/?movie/[^/?#]+", href.strip())
        if not (m_series or m_movie):
            continue
        full_url = _abs_url(SUBSLIKESCRIPT_BASE, href)
        if full_url in seen:
            continue
        seen.add(full_url)
        title, year = _extract_title_and_year(label)
        media_type = "series" if m_series else "movie"
        candidates.append(SearchCandidate(media_type=media_type, title=title, url=full_url, year=year))
    return candidates


def parse_subslikescript_series_html(
    html_text: str, series_url: str, show_name_hint: str = ""
) -> List[EpisodeRef]:
    _check_not_captcha(html_text, "Subslikescript")
    parser = _LinkAndHeadingParser()
    parser.feed(html_text)
    show_name = show_name_hint
    year: Optional[int] = None
    if parser.h1_texts:
        parsed_name, parsed_year = _extract_title_and_year(parser.h1_texts[0])
        if parsed_name:
            show_name = parsed_name
        year = parsed_year
    if not show_name:
        slug = urllib.parse.urlparse(series_url).path.rstrip("/").split("/")[-1]
        show_name = re.sub(r"-\d+$", "", slug).replace("_", " ").strip()

    seen: set = set()
    episodes: List[EpisodeRef] = []
    ep_pattern = re.compile(
        r"/?series/[^/?#]+/season-(\d+)/episode-(\d+)(?:-(.+?))?(?:[?#].*)?$",
        re.IGNORECASE,
    )
    for href, label in parser.links:
        m = ep_pattern.search(href)
        if not m:
            continue
        season_num = int(m.group(1))
        episode_num = int(m.group(2))
        slug_title = m.group(3) or ""
        full_url = _abs_url(SUBSLIKESCRIPT_BASE, href)
        if full_url in seen:
            continue
        seen.add(full_url)
        ep_title = _clean_episode_title(label, slug_fallback=slug_title)
        episodes.append(
            EpisodeRef(
                series_url=series_url,
                episode_url=full_url,
                show_name=show_name,
                season=season_num,
                episode=episode_num,
                episode_title=ep_title,
                year=year,
            )
        )
    episodes.sort(key=lambda e: (e.season, e.episode))
    return episodes


def parse_subslikescript_transcript_html(html_text: str) -> Tuple[str, str]:
    _check_not_captcha(html_text, "Subslikescript")
    parser = _TranscriptPageParser()
    parser.feed(html_text)
    return parser.h1_text, parser.transcript_text


class SubslikescriptScraper:
    """Optional scraper for explicit subslikescript.com URLs (note: may be CAPTCHA-gated)."""

    def __init__(self, http: PoliteHttpClient, cache: MediaCache):
        self.http = http
        self.cache = cache

    def get_series_episodes(
        self, series_url: str, show_name_hint: str = "", force_refresh: bool = False
    ) -> List[EpisodeRef]:
        if not force_refresh:
            cached = self.cache.get_series_episodes(series_url)
            if cached:
                return [
                    EpisodeRef(
                        series_url=row["series_url"],
                        episode_url=row["episode_url"],
                        show_name=row["show_name"],
                        season=int(row["season"]),
                        episode=int(row["episode"]),
                        episode_title=row["episode_title"],
                        year=row["year"],
                    )
                    for row in cached
                ]
        html_text = self.http.get_text(series_url)
        episodes = parse_subslikescript_series_html(html_text, series_url, show_name_hint=show_name_hint)
        if episodes:
            self.cache.set_series_episodes(
                series_url,
                [
                    {
                        "episode_url": ep.episode_url,
                        "show_name": ep.show_name,
                        "year": ep.year,
                        "season": ep.season,
                        "episode": ep.episode,
                        "episode_title": ep.episode_title,
                    }
                    for ep in episodes
                ],
            )
        return episodes

    def get_episode_transcript(self, ep: EpisodeRef) -> Optional[TranscriptDoc]:
        cached = self.cache.get_transcript(ep.episode_url)
        if cached:
            return TranscriptDoc(
                url=cached["url"],
                media_type=cached["media_type"],
                show_name=cached["show_name"],
                year=cached["year"],
                season=cached["season"],
                episode=cached["episode"],
                episode_title=cached["episode_title"],
                transcript_text=cached["transcript_text"],
            )
        html_text = self.http.get_text(ep.episode_url)
        _, transcript_text = parse_subslikescript_transcript_html(html_text)
        if not transcript_text:
            return None
        self.cache.set_transcript(
            url=ep.episode_url,
            media_type="episode",
            show_name=ep.show_name,
            year=ep.year,
            season=ep.season,
            episode=ep.episode,
            episode_title=ep.episode_title,
            transcript_text=transcript_text,
        )
        return TranscriptDoc(
            url=ep.episode_url,
            media_type="episode",
            show_name=ep.show_name,
            year=ep.year,
            season=ep.season,
            episode=ep.episode,
            episode_title=ep.episode_title,
            transcript_text=transcript_text,
        )

    def fetch_series_transcripts(
        self,
        episodes: List[EpisodeRef],
        progress_cb: Optional[Callable[[int, int, EpisodeRef, bool], None]] = None,
    ) -> Tuple[List[TranscriptDoc], Optional[str]]:
        urls = [e.episode_url for e in episodes]
        cached_map = self.cache.list_cached_transcripts_for_urls(urls)
        docs: List[TranscriptDoc] = []
        uncached: List[EpisodeRef] = []
        for ep in episodes:
            row = cached_map.get(ep.episode_url)
            if row:
                docs.append(
                    TranscriptDoc(
                        url=row["url"],
                        media_type=row["media_type"],
                        show_name=row["show_name"],
                        year=row["year"],
                        season=row["season"],
                        episode=row["episode"],
                        episode_title=row["episode_title"],
                        transcript_text=row["transcript_text"],
                    )
                )
            else:
                uncached.append(ep)
        stop_reason: Optional[str] = None
        total = len(episodes)
        already = len(docs)
        for idx, ep in enumerate(uncached, start=1):
            if progress_cb:
                progress_cb(already + idx, total, ep, False)
            try:
                doc = self.get_episode_transcript(ep)
                if doc:
                    docs.append(doc)
            except (RateLimitBudgetExceeded, RemoteRateLimitedError, CaptchaBlockedError) as exc:
                stop_reason = str(exc)
                break
            except Exception:
                continue
        return docs, stop_reason
