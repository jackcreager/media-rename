"""SQLite-backed persistent cache for metadata, transcripts, extractions, and scrape quotas."""

from __future__ import annotations

import datetime
import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


class MediaCache:
    """Persistent SQLite cache and daily rate-limit ledger."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS http_cache (
                    url TEXT PRIMARY KEY,
                    status_code INTEGER NOT NULL,
                    body TEXT NOT NULL,
                    fetched_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS transcripts (
                    url TEXT PRIMARY KEY,
                    media_type TEXT NOT NULL,
                    show_name TEXT NOT NULL,
                    year INTEGER,
                    season INTEGER,
                    episode INTEGER,
                    episode_title TEXT NOT NULL,
                    transcript_text TEXT NOT NULL,
                    fetched_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS series_episodes (
                    series_url TEXT NOT NULL,
                    episode_url TEXT NOT NULL,
                    show_name TEXT NOT NULL,
                    year INTEGER,
                    season INTEGER NOT NULL,
                    episode INTEGER NOT NULL,
                    episode_title TEXT NOT NULL,
                    fetched_at REAL NOT NULL,
                    PRIMARY KEY (series_url, episode_url)
                );

                CREATE TABLE IF NOT EXISTS media_extractions (
                    file_key TEXT PRIMARY KEY,
                    lines_json TEXT NOT NULL,
                    source TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    extracted_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_requests (
                    day TEXT NOT NULL,
                    domain TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (day, domain)
                );
                """
            )

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "MediaCache":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    # --- Daily quota tracking ---

    @staticmethod
    def _today() -> str:
        return datetime.date.today().isoformat()

    def get_today_request_count(self, domain: Optional[str] = None) -> int:
        today = self._today()
        cur = self._conn.cursor()
        if domain:
            row = cur.execute(
                "SELECT count FROM daily_requests WHERE day = ? AND domain = ?",
                (today, domain),
            ).fetchone()
            return int(row["count"]) if row else 0
        row = cur.execute(
            "SELECT COALESCE(SUM(count), 0) AS total FROM daily_requests WHERE day = ?",
            (today,),
        ).fetchone()
        return int(row["total"]) if row else 0

    def record_request(self, domain: str) -> int:
        today = self._today()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO daily_requests (day, domain, count)
                VALUES (?, ?, 1)
                ON CONFLICT(day, domain) DO UPDATE SET count = count + 1
                """,
                (today, domain),
            )
        return self.get_today_request_count()

    # --- HTTP cache ---

    def get_http(self, url: str, max_age_seconds: Optional[float] = None) -> Optional[str]:
        row = self._conn.execute(
            "SELECT body, fetched_at FROM http_cache WHERE url = ?",
            (url,),
        ).fetchone()
        if not row:
            return None
        if max_age_seconds is not None and (time.time() - float(row["fetched_at"])) > max_age_seconds:
            return None
        return str(row["body"])

    def set_http(self, url: str, status_code: int, body: str) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO http_cache (url, status_code, body, fetched_at)
                VALUES (?, ?, ?, ?)
                """,
                (url, status_code, body, time.time()),
            )

    # --- Series index cache ---

    def get_series_episodes(self, series_url: str) -> List[Dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT series_url, episode_url, show_name, year, season, episode, episode_title
            FROM series_episodes
            WHERE series_url = ?
            ORDER BY season ASC, episode ASC
            """,
            (series_url,),
        ).fetchall()
        return [dict(r) for r in rows]

    def set_series_episodes(self, series_url: str, episodes: List[Dict[str, Any]]) -> None:
        now = time.time()
        with self._conn:
            for ep in episodes:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO series_episodes
                        (series_url, episode_url, show_name, year, season, episode, episode_title, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        series_url,
                        ep["episode_url"],
                        ep["show_name"],
                        ep.get("year"),
                        int(ep["season"]),
                        int(ep["episode"]),
                        ep["episode_title"],
                        now,
                    ),
                )

    # --- Transcript cache ---

    def get_transcript(self, url: str) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            "SELECT * FROM transcripts WHERE url = ?",
            (url,),
        ).fetchone()
        return dict(row) if row else None

    def set_transcript(
        self,
        url: str,
        media_type: str,
        show_name: str,
        year: Optional[int],
        season: Optional[int],
        episode: Optional[int],
        episode_title: str,
        transcript_text: str,
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO transcripts
                    (url, media_type, show_name, year, season, episode, episode_title, transcript_text, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    url,
                    media_type,
                    show_name,
                    year,
                    season,
                    episode,
                    episode_title,
                    transcript_text,
                    time.time(),
                ),
            )

    def list_cached_transcripts_for_urls(self, urls: List[str]) -> Dict[str, Dict[str, Any]]:
        if not urls:
            return {}
        placeholders = ",".join("?" for _ in urls)
        rows = self._conn.execute(
            f"SELECT * FROM transcripts WHERE url IN ({placeholders})",
            urls,
        ).fetchall()
        return {str(r["url"]): dict(r) for r in rows}

    # --- Local media extraction cache ---

    @staticmethod
    def make_file_key(path: Path, max_cues: int, lang: str) -> str:
        st = path.stat()
        return f"{path.resolve()}|{st.st_size}|{st.st_mtime_ns}|{max_cues}|{lang}"

    def get_media_extraction(self, file_key: str) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            "SELECT lines_json, source, metadata_json FROM media_extractions WHERE file_key = ?",
            (file_key,),
        ).fetchone()
        if not row:
            return None
        return {
            "lines": json.loads(row["lines_json"]),
            "source": row["source"],
            "metadata": json.loads(row["metadata_json"] or "{}"),
        }

    def set_media_extraction(
        self,
        file_key: str,
        lines: List[str],
        source: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO media_extractions (file_key, lines_json, source, metadata_json, extracted_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (file_key, json.dumps(lines), source, json.dumps(metadata or {}), time.time()),
            )

    def get_stats(self) -> Dict[str, Any]:
        cur = self._conn.cursor()
        return {
            "db_path": str(self.db_path),
            "cached_http_pages": cur.execute("SELECT COUNT(*) FROM http_cache").fetchone()[0],
            "cached_transcripts": cur.execute("SELECT COUNT(*) FROM transcripts").fetchone()[0],
            "cached_series_episodes": cur.execute("SELECT COUNT(*) FROM series_episodes").fetchone()[0],
            "cached_media_extractions": cur.execute("SELECT COUNT(*) FROM media_extractions").fetchone()[0],
            "requests_today": self.get_today_request_count(),
        }
