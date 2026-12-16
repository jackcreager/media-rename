"""Tests for media_rename.filename_parser (movies, TV shows, editions, generic rips)."""

from __future__ import annotations

import unittest
from pathlib import Path

from media_rename.filename_parser import is_generic_stem, parse_media_filename


class TestFilenameParser(unittest.TestCase):
    def test_movie_scene_release_and_editions(self) -> None:
        p = parse_media_filename(Path("/downloads/Inception.2010.1080p.BluRay.x264-GROUP.mp4"))
        self.assertEqual(p.media_type, "movie")
        self.assertEqual(p.title, "Inception")
        self.assertEqual(p.year, 2010)
        self.assertTrue(p.has_usable_hint)

        p_ed = parse_media_filename(
            Path("/downloads/Blade.Runner.1982.Final.Cut.2160p.UHD.REMUX.mkv")
        )
        self.assertEqual(p_ed.media_type, "movie")
        self.assertEqual(p_ed.title, "Blade Runner")
        self.assertEqual(p_ed.year, 1982)
        self.assertEqual(p_ed.edition, "Final Cut")

    def test_numeric_movie_titles_preserve_title_numbers(self) -> None:
        p1 = parse_media_filename(Path("2001.A.Space.Odyssey.1968.1080p.BluRay.mkv"))
        self.assertEqual((p1.title, p1.year), ("2001 A Space Odyssey", 1968))

        p2 = parse_media_filename(Path("Blade.Runner.2049.2017.2160p.mp4"))
        self.assertEqual((p2.title, p2.year), ("Blade Runner 2049", 2017))

        p3 = parse_media_filename(Path("1917 (2019).mov"))
        self.assertEqual((p3.title, p3.year), ("1917", 2019))

    def test_tv_episodes_multi_episode_and_folder_context(self) -> None:
        p1 = parse_media_filename(Path("Planet.Earth.2006.S01E03.Fresh.Water.1080p.mkv"))
        self.assertEqual(p1.media_type, "episode")
        self.assertEqual(p1.title, "Planet Earth")
        self.assertEqual(p1.year, 2006)
        self.assertEqual((p1.season, p1.episode, p1.episode_end), (1, 3, None))
        self.assertEqual(p1.episode_title, "Fresh Water")

        p2 = parse_media_filename(Path("Cosmos.S01E01-E02.720p.WEB-DL.mp4"))
        self.assertEqual(p2.media_type, "episode")
        self.assertEqual(p2.title, "Cosmos")
        self.assertEqual((p2.season, p2.episode, p2.episode_end), (1, 1, 2))

        p3 = parse_media_filename(Path("Nova.2x05.avi"))
        self.assertEqual(p3.media_type, "episode")
        self.assertEqual(p3.title, "Nova")
        self.assertEqual((p3.season, p3.episode), (2, 5))

        p4 = parse_media_filename(Path("/media/Horizon (2020)/Season 02/E04 - Deep Ocean.m4v"))
        self.assertEqual(p4.media_type, "episode")
        self.assertEqual(p4.title, "Horizon")
        self.assertEqual(p4.year, 2020)
        self.assertEqual((p4.season, p4.episode), (2, 4))
        self.assertEqual(p4.episode_title, "Deep Ocean")

    def test_provider_ids_in_filename_or_folder(self) -> None:
        p = parse_media_filename(Path("/movies/The Matrix (1999) {imdb-tt0133093}/movie.mkv"))
        self.assertEqual(p.imdb_id, "tt0133093")
        self.assertTrue(p.has_usable_hint)

    def test_generic_unlabeled_rips_are_detected(self) -> None:
        for name in (
            "title_t01.mkv",
            "B1_t00.mkv",
            "VTS_01_1.vob",
            "disc2_t04.mp4",
            "video_03.avi",
            "01.mkv",
            "IMG_4821.mov",
            "a1b2c3d4e5f6.mp4",
        ):
            self.assertTrue(is_generic_stem(Path(name).stem), msg=f"Expected generic: {name}")
            parsed = parse_media_filename(Path(f"/unsorted/{name}"))
            self.assertTrue(parsed.is_generic, msg=f"Expected generic parsed: {name}")
            self.assertFalse(parsed.has_usable_hint, msg=f"Expected no usable hint: {name}")


if __name__ == "__main__":
    unittest.main()
