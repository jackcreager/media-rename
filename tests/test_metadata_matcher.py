"""Tests for open metadata clients (movies & TV), dialogue matcher, and rate-limited caching."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Dict
from unittest import mock

from media_rename.cache import MediaCache
from media_rename.http_client import PoliteHttpClient, RateLimitBudgetExceeded, RateLimitConfig
from media_rename.matcher import TranscriptIndex, select_distinctive_quotes
from media_rename.metadata import (
    MovieMetadataClient,
    SubslikescriptScraper,
    TVMazeClient,
    TranscriptDoc,
    parse_subslikescript_search_html,
    parse_subslikescript_series_html,
    parse_subslikescript_transcript_html,
)

EPISODE_1_TEXT = """
The coastal lighthouse beam sweeps across the northern harbor before dawn.
Captain Elena Novak checks the barometer readings in the observation tower.
Three merchant ships are waiting outside the rocky breakwater for clearance.
Every maritime chart in the archive marks this reef as treacherous.
"""

EPISODE_2_TEXT = """
Dr. Samuel Ortiz calibrates the deep-sea sonar array aboard the research vessel.
The hydrothermal vents along the abyssal trench glow beneath the floodlights.
Autonomous submersibles collect mineral samples at four thousand meters depth.
Marine biologists catalog bioluminescent organisms near the volcanic ridge.
"""

MOVIE_1_TEXT = """
We have seventy-two hours before the solar flare disrupts global communications.
Archivist Maya Chen unlocks the subterranean vault beneath the Zurich observatory.
The analog backup reels hold the complete orbital telemetry from nineteen seventy-four.
"""


class FakeResp:
    def __init__(self, body: str) -> None:
        self._body = body.encode("utf-8")
        self.status = 200
        self.headers = self

    def get(self, _k: str, default: str = "") -> str:
        return default

    def get_content_charset(self) -> str:
        return "utf-8"

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def make_srt(body: str) -> str:
    blocks = []
    for idx, line in enumerate((ln.strip() for ln in body.strip().splitlines() if ln.strip()), start=1):
        blocks.append(f"{idx}\r\n00:00:{idx:02d},000 --> 00:00:{idx:02d},900\r\n{line}\r\n")
    return "\r\n".join(blocks)


def make_mock_catalog_pages() -> Dict[str, str]:
    return {
        # Movies (Cinemeta)
        "https://v3-cinemeta.strem.io/catalog/movie/top/search=Solar%20Archive.json": json.dumps(
            {
                "metas": [
                    {"id": "tt1234567", "imdb_id": "tt1234567", "name": "Solar Archive", "releaseInfo": "2023"},
                    {"id": "tt7654321", "imdb_id": "tt7654321", "name": "Solar Archive Revisited", "releaseInfo": "2018"},
                ]
            }
        ),
        "https://v3-cinemeta.strem.io/meta/movie/tt1234567.json": json.dumps(
            {"meta": {"id": "tt1234567", "imdb_id": "tt1234567", "name": "Solar Archive", "releaseInfo": "2023"}}
        ),
        "https://opensubtitles-v3.strem.io/subtitles/movie/tt1234567.json": json.dumps(
            {"subtitles": [{"lang": "eng", "url": "https://subs.example/solar_archive.srt", "SubEncoding": "UTF-8"}]}
        ),
        "https://subs.example/solar_archive.srt": make_srt(MOVIE_1_TEXT),
        # TV Series (TVmaze + OpenSubtitles v3)
        "https://api.tvmaze.com/singlesearch/shows?q=Ocean+Frontiers&embed=episodes": json.dumps(
            {
                "id": 9001,
                "name": "Ocean Frontiers",
                "premiered": "2020-03-15",
                "externals": {"imdb": "tt9900112", "thetvdb": 554433},
                "_embedded": {
                    "episodes": [
                        {"season": 1, "number": 1, "name": "Northern Harbor"},
                        {"season": 1, "number": 2, "name": "Abyssal Trench"},
                    ]
                },
            }
        ),
        "https://api.tvmaze.com/search/shows?q=Ocean+Frontiers": json.dumps(
            [
                {
                    "show": {
                        "id": 9001,
                        "name": "Ocean Frontiers",
                        "premiered": "2020-03-15",
                        "externals": {"imdb": "tt9900112", "thetvdb": 554433},
                    }
                }
            ]
        ),
        "https://api.tvmaze.com/shows/9001/episodes?specials=1": json.dumps(
            [
                {"season": 1, "number": 1, "name": "Northern Harbor"},
                {"season": 1, "number": 2, "name": "Abyssal Trench"},
            ]
        ),
        "https://opensubtitles-v3.strem.io/subtitles/series/tt9900112:1:1.json": json.dumps(
            {"subtitles": [{"lang": "eng", "url": "https://subs.example/of_s01e01.srt", "SubEncoding": "UTF-8"}]}
        ),
        "https://opensubtitles-v3.strem.io/subtitles/series/tt9900112:1:2.json": json.dumps(
            {"subtitles": [{"lang": "eng", "url": "https://subs.example/of_s01e02.srt", "SubEncoding": "UTF-8"}]}
        ),
        "https://subs.example/of_s01e01.srt": make_srt(EPISODE_1_TEXT),
        "https://subs.example/of_s01e02.srt": make_srt(EPISODE_2_TEXT),
    }


class TestMetadataAndMatcher(unittest.TestCase):
    def test_movie_and_tv_clients_disambiguate_by_year(self) -> None:
        pages = make_mock_catalog_pages()
        with tempfile.TemporaryDirectory() as td:
            with MediaCache(Path(td) / "cache.db") as cache:
                http = PoliteHttpClient(cache, RateLimitConfig(delay_seconds=0.0, jitter_seconds=0.0))
                with mock.patch("urllib.request.urlopen", side_effect=lambda req, timeout=20: FakeResp(pages[req.full_url])):
                    mc = MovieMetadataClient(http)
                    movie = mc.lookup_movie("Solar Archive", year=2023)
                    self.assertIsNotNone(movie)
                    assert movie is not None
                    self.assertEqual((movie.title, movie.year, movie.imdb_id), ("Solar Archive", 2023, "tt1234567"))

                    tc = TVMazeClient(http)
                    show = tc.lookup_show("Ocean Frontiers", year=2020)
                    self.assertIsNotNone(show)
                    assert show is not None
                    self.assertEqual((show.name, show.year, show.imdb_id, show.tvdb_id), ("Ocean Frontiers", 2020, "tt9900112", "554433"))
                    self.assertEqual(show.episodes[(1, 2)], "Abyssal Trench")

    def test_matcher_identifies_episode_and_movie_from_partial_snippet(self) -> None:
        docs = [
            TranscriptDoc("u1", "episode", "Ocean Frontiers", 2020, 1, 1, "Northern Harbor", EPISODE_1_TEXT),
            TranscriptDoc("u2", "episode", "Ocean Frontiers", 2020, 1, 2, "Abyssal Trench", EPISODE_2_TEXT),
            TranscriptDoc("m1", "movie", "Solar Archive", 2023, None, None, "", MOVIE_1_TEXT),
        ]
        index = TranscriptIndex(docs)

        ep_match = index.match(
            ["The hydrothermal vents along the abyssal trench glow beneath the floodlights."],
            min_confidence=0.20,
            min_margin=0.05,
        )
        self.assertIsNotNone(ep_match)
        assert ep_match is not None
        self.assertTrue(ep_match.is_confident)
        self.assertEqual((ep_match.best.doc.season, ep_match.best.doc.episode), (1, 2))

        mov_match = index.match(
            ["Archivist Maya Chen unlocks the subterranean vault beneath the Zurich observatory."],
            min_confidence=0.20,
            min_margin=0.05,
        )
        self.assertIsNotNone(mov_match)
        assert mov_match is not None
        self.assertTrue(mov_match.is_confident)
        self.assertEqual(mov_match.best.doc.media_type, "movie")
        self.assertEqual(mov_match.best.doc.show_name, "Solar Archive")

    def test_distinctive_quote_selector(self) -> None:
        lines = [
            "Yes.",
            "No, wait!",
            "What is it?",
            "Archivist Maya Chen unlocks the subterranean vault beneath the Zurich observatory.",
            "Come on, let's go.",
            "The hydrothermal vents along the abyssal trench glow beneath the floodlights.",
        ]
        quotes = select_distinctive_quotes(lines, count=2)
        self.assertEqual(len(quotes), 2)
        self.assertTrue(any("subterranean vault" in q for q in quotes))

    def test_subslikescript_parsers_and_rate_limit_budget(self) -> None:
        search_html = """
        <html><body>
          <a href="/series/Ocean_Frontiers-101">Ocean Frontiers (2020)</a>
          <a href="/movie/Solar_Archive-202">Solar Archive (2023)</a>
        </body></html>
        """
        cands = parse_subslikescript_search_html(search_html)
        self.assertEqual(len(cands), 2)
        self.assertEqual(cands[1].media_type, "movie")

        series_html = """
        <html><body>
          <h1>Ocean Frontiers (2020–2022) - Scripts</h1>
          <a href="/series/Ocean_Frontiers-101/season-1/episode-1-Northern_Harbor">1. Northern Harbor</a>
          <a href="/series/Ocean_Frontiers-101/season-1/episode-2-Abyssal_Trench">2. Abyssal Trench</a>
        </body></html>
        """
        eps = parse_subslikescript_series_html(series_html, "https://subslikescript.com/series/Ocean_Frontiers-101")
        self.assertEqual(len(eps), 2)

        tr_html = '<html><body><h1>Northern Harbor</h1><div class="full-script">Line one<br>Line two</div></body></html>'
        h1, text = parse_subslikescript_transcript_html(tr_html)
        self.assertEqual(h1, "Northern Harbor")
        self.assertIn("Line one", text)

        pages = {
            "https://subslikescript.com/series/Ocean_Frontiers-101": series_html,
            "https://subslikescript.com/series/Ocean_Frontiers-101/season-1/episode-1-Northern_Harbor": tr_html,
            "https://subslikescript.com/series/Ocean_Frontiers-101/season-1/episode-2-Abyssal_Trench": tr_html,
        }
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "cache.db"
            with mock.patch("urllib.request.urlopen", side_effect=lambda req, timeout=20: FakeResp(pages[req.full_url])):
                with MediaCache(db) as cache:
                    http1 = PoliteHttpClient(
                        cache,
                        RateLimitConfig(delay_seconds=0.0, jitter_seconds=0.0, max_requests_per_run=2, daily_limit=3),
                    )
                    sc = SubslikescriptScraper(http1, cache)
                    ep_refs = sc.get_series_episodes("https://subslikescript.com/series/Ocean_Frontiers-101")
                    docs1, stop1 = sc.fetch_series_transcripts(ep_refs)
                    self.assertEqual(len(docs1), 1)
                    self.assertIsNotNone(stop1)

                with MediaCache(db) as cache:
                    http2 = PoliteHttpClient(
                        cache,
                        RateLimitConfig(delay_seconds=0.0, jitter_seconds=0.0, max_requests_per_run=5, daily_limit=3),
                    )
                    sc2 = SubslikescriptScraper(http2, cache)
                    ep_refs2 = sc2.get_series_episodes("https://subslikescript.com/series/Ocean_Frontiers-101")
                    docs2, stop2 = sc2.fetch_series_transcripts(ep_refs2)
                    self.assertEqual(len(docs2), 2)
                    self.assertIsNone(stop2)
                    with self.assertRaises(RateLimitBudgetExceeded):
                        http2.get_text("https://example.com/uncached")

    def test_unicode_diacritic_folding_and_partial_movie_search(self) -> None:
        from media_rename.filename_parser import parse_media_filename
        from media_rename.metadata import fold_diacritics

        # macOS NFD decomposed accent (e + combining acute) and precomposed umlaut
        nfd_name = "Poke\u0301mon - Detective Pikachu (2019).mkv"
        parsed = parse_media_filename(Path(nfd_name))
        self.assertEqual(parsed.media_type, "movie")
        self.assertEqual(parsed.year, 2019)
        self.assertEqual(fold_diacritics(parsed.title), "Pokemon - Detective Pikachu")

        pages = {
            "https://v3-cinemeta.strem.io/catalog/movie/top/search=Pokemon%20Detective%20Pikachu.json": json.dumps(
                {
                    "metas": [
                        {
                            "id": "tt5884052",
                            "imdb_id": "tt5884052",
                            "name": "Pokémon Detective Pikachu",
                            "releaseInfo": "2019",
                        }
                    ]
                }
            ),
            "https://v3-cinemeta.strem.io/catalog/movie/top/search=nausicaa.json": json.dumps(
                {
                    "metas": [
                        {
                            "id": "tt0087544",
                            "imdb_id": "tt0087544",
                            "name": "Nausicaä of the Valley of the Wind",
                            "releaseInfo": "1984",
                        }
                    ]
                }
            ),
            "https://v3.sg.media-imdb.com/suggestion/n/nausicaa.json": json.dumps({"d": []}),
        }

        with tempfile.TemporaryDirectory() as td:
            with MediaCache(Path(td) / "cache.db") as cache:
                http = PoliteHttpClient(cache, RateLimitConfig(delay_seconds=0.0, jitter_seconds=0.0))
                with mock.patch("urllib.request.urlopen", side_effect=lambda req, timeout=20: FakeResp(pages[req.full_url])):
                    mc = MovieMetadataClient(http)
                    # Exact lookup succeeds despite NFD accent + extra dash in filename!
                    res = mc.lookup_movie(parsed.title, year=parsed.year)
                    self.assertIsNotNone(res)
                    assert res is not None
                    self.assertEqual(res.title, "Pokémon Detective Pikachu")
                    self.assertEqual(res.imdb_id, "tt5884052")

                    # Partial plain-ASCII search finds accented long title!
                    found = mc.search_movies("nausicaa")
                    self.assertEqual(len(found), 1)
                    self.assertEqual(found[0].title, "Nausicaä of the Valley of the Wind")
                    self.assertEqual(found[0].year, 1984)
                    self.assertEqual(found[0].imdb_id, "tt0087544")


if __name__ == "__main__":
    unittest.main()
