"""Tests for Plex/Jellyfin naming styles, library splitting, sidecars, undo, and end-to-end CLI."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from media_rename import cli
from media_rename.ebml_mkv import TRACK_TYPE_SUBTITLE
from media_rename.renamer import (
    RenameAction,
    execute_renames,
    format_plex_jellyfin_target,
    plan_renames,
    undo_from_manifest,
)
from tests.test_metadata_matcher import (
    EPISODE_1_TEXT,
    EPISODE_2_TEXT,
    MOVIE_1_TEXT,
    FakeResp,
    make_mock_catalog_pages,
)
from tests.test_mp4_and_extract import (
    build_synthetic_mkv,
    build_synthetic_mp4,
    make_simple_block,
    make_track_entry,
)


class TestRenamerAndCli(unittest.TestCase):
    def test_standard_plex_and_jellyfin_naming_styles(self) -> None:
        out = Path("/library")

        # Standard movie (.mp4 preserved)
        m_std = format_plex_jellyfin_target(
            out, Path("raw.mp4"), "movie", "Spider-Man: Into the Spider-Verse", year=2018, imdb_id="tt4633694"
        )
        self.assertEqual(
            m_std,
            out / "Spider-Man - Into the Spider-Verse (2018)" / "Spider-Man - Into the Spider-Verse (2018).mp4",
        )

        # Plex movie with IMDb ID, edition, and separate_libraries
        m_plex = format_plex_jellyfin_target(
            out,
            Path("raw.mkv"),
            "movie",
            "Blade Runner",
            year=1982,
            edition="Final Cut",
            imdb_id="tt0083658",
            naming_style="plex",
            separate_libraries=True,
        )
        self.assertEqual(
            m_plex,
            out
            / "Movies"
            / "Blade Runner (1982) {imdb-tt0083658}"
            / "Blade Runner (1982) {imdb-tt0083658} {edition-Final Cut}.mkv",
        )

        # Jellyfin movie with IMDb ID & edition
        m_jf = format_plex_jellyfin_target(
            out,
            Path("raw.avi"),
            "movie",
            "Blade Runner",
            year=1982,
            edition="Final Cut",
            imdb_id="tt0083658",
            naming_style="jellyfin",
        )
        self.assertEqual(
            m_jf,
            out
            / "Blade Runner (1982) [imdbid-tt0083658]"
            / "Blade Runner (1982) [imdbid-tt0083658] - Final Cut.avi",
        )

        # TV Multi-episode with Plex tag + separate_libraries
        tv_plex = format_plex_jellyfin_target(
            out,
            Path("ep.m4v"),
            "episode",
            "Ocean Frontiers",
            year=2020,
            season=1,
            episode=1,
            episode_end=2,
            episode_title="Northern Harbor",
            imdb_id="tt9900112",
            naming_style="plex",
            separate_libraries=True,
        )
        self.assertEqual(
            tv_plex,
            out
            / "TV Shows"
            / "Ocean Frontiers (2020) {imdb-tt9900112}"
            / "Season 01"
            / "Ocean Frontiers (2020) - S01E01-E02 - Northern Harbor.m4v",
        )

    def test_collisions_sidecars_and_undo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            messy = root / "unsorted" / "sub"
            messy.mkdir(parents=True)
            f1 = messy / "movie_a.mp4"
            f1_srt = messy / "movie_a.en.srt"
            f2 = messy / "movie_dup.mp4"
            f1.write_bytes(b"movie-a")
            f1_srt.write_text("sub", encoding="utf-8")
            f2.write_bytes(b"movie-dup")

            out_root = root / "library"
            dst = format_plex_jellyfin_target(out_root, f1, "movie", "Solar Archive", year=2023)

            actions = [
                RenameAction(f1, dst, "movie", "Solar Archive (2023)", confidence=0.92, margin=0.92),
                RenameAction(f2, dst, "movie", "Solar Archive (2023)", confidence=0.70, margin=0.70),
            ]
            plan_renames(actions)
            self.assertEqual(actions[0].status, "planned")
            self.assertEqual(actions[1].status, "collision")
            self.assertEqual(len(actions[0].sidecars), 1)

            applied, manifest = execute_renames(
                actions, copy_mode=False, undo_dir=root / "undo", cleanup_empty_dirs_under=root / "unsorted"
            )
            self.assertEqual(applied, 1)
            self.assertIsNotNone(manifest)
            self.assertTrue(dst.exists())
            self.assertTrue((dst.parent / "Solar Archive (2023).en.srt").exists())
            self.assertTrue(f2.exists())

            assert manifest is not None
            reverted, errors = undo_from_manifest(manifest)
            self.assertEqual(errors, [])
            self.assertEqual(reverted, 2)
            self.assertTrue(f1.exists())
            self.assertTrue(f1_srt.exists())
            self.assertFalse(dst.exists())

    def test_end_to_end_cli_auto_mode_mixed_movie_and_tv_multi_format(self) -> None:
        """Auto mode organizes a mixed folder of .mp4 movie + .avi TV episode into Movies/ & TV Shows/."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            incoming = root / "incoming"
            incoming.mkdir()
            library = root / "library"
            cache_db = root / "cache.db"
            undo_dir = root / "undo"

            # 1) Messy .mp4 movie with edition tag (no subtitles needed!)
            movie_mp4 = incoming / "Solar.Archive.2023.Director's.Cut.1080p.BluRay.mp4"
            build_synthetic_mp4(movie_mp4, subtitle_cues=[], title="Solar Archive", year=2023)

            # 2) Messy .avi TV episode (no subtitles needed!)
            tv_avi = incoming / "Ocean.Frontiers.2020.S01E02.720p.WEB-DL.avi"
            tv_avi.write_bytes(b"RIFF\x00\x00\x00\x00AVI ")

            pages = make_mock_catalog_pages()
            with mock.patch(
                "urllib.request.urlopen", side_effect=lambda req, timeout=20: FakeResp(pages[req.full_url])
            ):
                # Dry run first
                rc_dry = cli.main(
                    [
                        str(incoming),
                        "--output",
                        str(library),
                        "--naming-style",
                        "plex",
                        "--separate-libraries",
                        "--cache-db",
                        str(cache_db),
                        "--undo-dir",
                        str(undo_dir),
                        "--delay",
                        "0",
                    ]
                )
                self.assertEqual(rc_dry, 0)
                self.assertTrue(movie_mp4.exists())
                self.assertTrue(tv_avi.exists())

                # Apply offline (cached!)
                rc_apply = cli.main(
                    [
                        str(incoming),
                        "--output",
                        str(library),
                        "--naming-style",
                        "plex",
                        "--separate-libraries",
                        "--cache-db",
                        str(cache_db),
                        "--undo-dir",
                        str(undo_dir),
                        "--offline",
                        "--apply",
                    ]
                )
                self.assertEqual(rc_apply, 0)

                expected_movie = (
                    library
                    / "Movies"
                    / "Solar Archive (2023) {imdb-tt1234567}"
                    / "Solar Archive (2023) {imdb-tt1234567} {edition-Director's Cut}.mp4"
                )
                expected_tv = (
                    library
                    / "TV Shows"
                    / "Ocean Frontiers (2020) {imdb-tt9900112}"
                    / "Season 01"
                    / "Ocean Frontiers (2020) - S01E02 - Abyssal Trench.avi"
                )
                self.assertTrue(expected_movie.exists(), f"Missing {expected_movie}")
                self.assertTrue(expected_tv.exists(), f"Missing {expected_tv}")

    def test_end_to_end_cli_known_movie_and_known_series_subtitle_matching(self) -> None:
        """Subtitle matching works on unlabeled rips for both --movie (mp4) and --show (mkv)."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache_db = root / "cache.db"
            undo_dir = root / "undo"
            pages = make_mock_catalog_pages()

            # Unlabeled movie rip (.mp4 with embedded tx3g) + an extra clip that should NOT match
            movie_dir = root / "movie_rip"
            movie_dir.mkdir()
            main_mp4 = movie_dir / "title_t00.mp4"
            extra_mp4 = movie_dir / "title_t01.mp4"
            build_synthetic_mp4(
                main_mp4,
                subtitle_cues=[ln.strip() for ln in MOVIE_1_TEXT.strip().splitlines() if ln.strip()],
            )
            build_synthetic_mp4(
                extra_mp4,
                subtitle_cues=["Behind the scenes interview with the lighting crew on set."],
            )

            # Unlabeled TV series rips (.mkv)
            tv_dir = root / "tv_rips"
            tv_dir.mkdir()
            ep1_mkv = tv_dir / "disc1_t04.mkv"
            ep2_mkv = tv_dir / "disc1_t05.mkv"
            build_synthetic_mkv(
                ep1_mkv,
                [make_track_entry(1, TRACK_TYPE_SUBTITLE, "S_TEXT/UTF8", lang="eng")],
                [make_simple_block(1, EPISODE_1_TEXT.encode("utf-8"))],
            )
            build_synthetic_mkv(
                ep2_mkv,
                [make_track_entry(1, TRACK_TYPE_SUBTITLE, "S_TEXT/UTF8", lang="eng")],
                [make_simple_block(1, EPISODE_2_TEXT.encode("utf-8"))],
            )

            with mock.patch(
                "urllib.request.urlopen", side_effect=lambda req, timeout=20: FakeResp(pages[req.full_url])
            ):
                rc_m = cli.main(
                    [
                        str(movie_dir),
                        "--movie",
                        "Solar Archive",
                        "--year",
                        "2023",
                        "--cache-db",
                        str(cache_db),
                        "--undo-dir",
                        str(undo_dir),
                        "--delay",
                        "0",
                        "--apply",
                    ]
                )
                self.assertEqual(rc_m, 0)
                self.assertTrue((movie_dir / "Solar Archive (2023)" / "Solar Archive (2023).mp4").exists())
                # Extra featurette did not match movie dialogue and remained untouched
                self.assertTrue(extra_mp4.exists())

                rc_s = cli.main(
                    [
                        str(tv_dir),
                        "--show",
                        "Ocean Frontiers",
                        "--cache-db",
                        str(cache_db),
                        "--undo-dir",
                        str(undo_dir),
                        "--delay",
                        "0",
                        "--apply",
                    ]
                )
                self.assertEqual(rc_s, 0)
                self.assertTrue(
                    (
                        tv_dir
                        / "Ocean Frontiers (2020)"
                        / "Season 01"
                        / "Ocean Frontiers (2020) - S01E01 - Northern Harbor.mkv"
                    ).exists()
                )
                self.assertTrue(
                    (
                        tv_dir
                        / "Ocean Frontiers (2020)"
                        / "Season 01"
                        / "Ocean Frontiers (2020) - S01E02 - Abyssal Trench.mkv"
                    ).exists()
                )


if __name__ == "__main__":
    unittest.main()
