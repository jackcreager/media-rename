"""Integration tests for the local browser front-end HTTP handler and JSON API."""

from __future__ import annotations

import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Dict, Optional, Tuple
from unittest import mock

from media_rename.ebml_mkv import TRACK_TYPE_SUBTITLE
from media_rename.web_server import WebAppState, make_handler
from tests.test_metadata_matcher import (
    EPISODE_1_TEXT,
    FakeResp,
    make_mock_catalog_pages,
)
from tests.test_mp4_and_extract import (
    build_synthetic_mkv,
    build_synthetic_mp4,
    make_simple_block,
    make_track_entry,
)


class _InMemorySocket:
    """Minimal socket shim to drive BaseHTTPRequestHandler cleanly without opening TCP ports."""

    def __init__(self, raw_request: bytes) -> None:
        self._rfile = io.BytesIO(raw_request)
        self._wfile = io.BytesIO()

    def makefile(self, mode: str, *_args, **_kwargs):
        return self._rfile if "r" in mode else self._wfile

    def sendall(self, data: bytes) -> None:
        self._wfile.write(data)

    def close(self) -> None:
        pass

    @property
    def response_bytes(self) -> bytes:
        return self._wfile.getvalue()


def _dispatch(
    handler_cls,
    method: str,
    path: str,
    body: Optional[bytes] = None,
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[int, Dict[str, str], bytes]:
    hdrs = dict(headers or {})
    if body is not None:
        hdrs.setdefault("Content-Length", str(len(body)))
    hdr_lines = "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())
    raw_req = f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n{hdr_lines}\r\n".encode("utf-8")
    if body:
        raw_req += body

    sock = _InMemorySocket(raw_req)
    handler_cls(sock, ("127.0.0.1", 0), None)
    resp_raw = sock.response_bytes
    head_bytes, resp_body = resp_raw.split(b"\r\n\r\n", 1)
    head_lines = head_bytes.decode("iso-8859-1").split("\r\n")
    status_code = int(head_lines[0].split(" ", 2)[1])
    resp_headers: Dict[str, str] = {}
    for ln in head_lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            resp_headers[k.strip().lower()] = v.strip()
    return status_code, resp_headers, resp_body


class TestWebServerApi(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.cache_db = self.root / "web_cache.db"
        self.undo_dir = self.root / "undo"
        self.state = WebAppState(cache_db_path=self.cache_db, undo_dir=self.undo_dir)
        self.handler_cls = make_handler(self.state)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _get(self, path: str) -> Tuple[int, str]:
        st, _, body = _dispatch(self.handler_cls, "GET", path)
        return st, body.decode("utf-8")

    def _post_json(self, path: str, payload: dict, include_csrf: bool = True) -> Tuple[int, dict]:
        headers = {"Content-Type": "application/json"}
        if include_csrf:
            headers["X-CSRF-Token"] = self.state.csrf_token
        raw = json.dumps(payload).encode("utf-8")
        st, _, body = _dispatch(self.handler_cls, "POST", path, body=raw, headers=headers)
        return st, json.loads(body.decode("utf-8"))

    def test_serves_unbiased_html_assets_and_enforces_csrf(self) -> None:
        st, html = self._get("/")
        self.assertEqual(st, 200)
        self.assertIn("Media Rename", html)
        self.assertIn("Auto (Movies &amp; TV)", html)
        self.assertIn("Known Movie", html)
        self.assertIn("Known TV Series", html)
        self.assertIn('id="title-input" type="text" placeholder=', html)
        self.assertIn(self.state.csrf_token, html)

        st_css, css = self._get("/static/styles.css")
        self.assertEqual(st_css, 200)
        self.assertIn("--primary", css)

        st_js, js = self._get("/static/app.js")
        self.assertEqual(st_js, 200)
        self.assertIn("/api/scan", js)

        # Path traversal rejected
        st_bad, _ = self._get("/static/../web_server.py")
        self.assertEqual(st_bad, 400)

        # Missing CSRF token rejected with 403
        st_csrf, err = self._post_json("/api/inspect", {"input_path": str(self.root)}, include_csrf=False)
        self.assertEqual(st_csrf, 403)
        self.assertIn("CSRF", err["error"])

    def test_browse_roots_and_unreachable_path_handling(self) -> None:
        st, raw_roots = self._get("/api/browse?path=__ROOTS__")
        self.assertEqual(st, 200)
        roots = json.loads(raw_roots)
        self.assertTrue(roots["is_roots"])
        self.assertTrue(len(roots["directories"]) >= 1)

        st_missing, raw_missing = self._get("/api/browse?path=/definitely/does/not/exist_999")
        self.assertEqual(st_missing, 200)
        missing = json.loads(raw_missing)
        self.assertIsNotNone(missing["error"])
        self.assertEqual(missing["parent"], "__ROOTS__")

    def test_multi_format_browse_inspect_auto_scan_apply_and_undo(self) -> None:
        media_dir = self.root / "unsorted"
        media_dir.mkdir(parents=True)

        mp4_movie = media_dir / "Solar.Archive.2023.1080p.mp4"
        build_synthetic_mp4(
            mp4_movie,
            subtitle_cues=["We have seventy-two hours before the solar flare disrupts communications."],
            title="Solar Archive",
            year=2023,
        )

        mkv_ep = media_dir / "Ocean.Frontiers.2020.S01E01.mkv"
        build_synthetic_mkv(
            mkv_ep,
            [make_track_entry(1, TRACK_TYPE_SUBTITLE, "S_TEXT/UTF8", lang="eng")],
            [make_simple_block(1, EPISODE_1_TEXT.encode("utf-8"))],
        )

        # 1) Browse reports both .mp4 and .mkv
        st, browse_raw = self._get(f"/api/browse?path={media_dir}")
        self.assertEqual(st, 200)
        browse = json.loads(browse_raw)
        self.assertEqual(browse["video_count_direct"], 2)

        # 2) Inspect reports container formats, filename hints, and tracks
        st, insp = self._post_json("/api/inspect", {"input_path": str(media_dir)})
        self.assertEqual(st, 200)
        self.assertEqual(insp["total_videos_found"], 2)
        containers = {f["container"] for f in insp["files"]}
        self.assertEqual(containers, {"MP4", "MKV"})

        # 3) Auto-mode scan identifies BOTH movie and TV episode with Jellyfin tags + separate libraries
        pages = make_mock_catalog_pages()
        with mock.patch(
            "urllib.request.urlopen", side_effect=lambda req, timeout=20: FakeResp(pages[req.full_url])
        ):
            st, started = self._post_json(
                "/api/scan",
                {
                    "input_path": str(media_dir),
                    "mode": "auto",
                    "naming_style": "jellyfin",
                    "separate_libraries": True,
                    "max_files": 10,
                    "max_requests": 20,
                    "delay": 0.0,
                },
            )
            self.assertEqual(st, 202)
            job_id = started["job_id"]

            job_data = None
            for _ in range(100):
                _, raw_job = self._get(f"/api/jobs/{job_id}")
                job_data = json.loads(raw_job)
                if job_data["status"] != "running":
                    break
                time.sleep(0.05)

            assert job_data is not None
            self.assertEqual(job_data["status"], "done", msg=f"Job failed: {job_data}")
            self.assertEqual(len(job_data["actions"]), 2)
            media_types = {a["media_type"] for a in job_data["actions"]}
            self.assertEqual(media_types, {"movie", "episode"})

            # 4) Apply ONLY index 0
            st, applied = self._post_json(
                "/api/apply",
                {
                    "job_id": job_id,
                    "selected_indices": [0],
                    "copy_mode": False,
                    "cleanup_empty_dirs": False,
                },
            )
            self.assertEqual(st, 200)
            self.assertEqual(applied["applied_count"], 1)
            manifest_path = applied["manifest_path"]
            self.assertIsNotNone(manifest_path)

            src0 = Path(job_data["actions"][0]["source"])
            dst0 = Path(job_data["actions"][0]["destination"])
            self.assertTrue(dst0.exists())
            self.assertFalse(src0.exists())

            # 5) Undo restores original file
            st, undone = self._post_json("/api/undo", {"manifest_path": manifest_path})
            self.assertEqual(st, 200)
            self.assertEqual(undone["reverted_count"], 1)
            self.assertEqual(undone["errors"], [])
            self.assertTrue(src0.exists())
            self.assertFalse(dst0.exists())

    def test_browse_lists_video_files_partial_search_and_manual_assign(self) -> None:
        sub = self.root / "library_inbox" / "nested"
        sub.mkdir(parents=True)
        vid = sub / "Nausica\u00e4 (1984).mkv"
        vid.write_bytes(b"fake-mkv")

        # 1) /api/browse returns video files directly inside a folder
        st, raw = self._get(f"/api/browse?path={sub}")
        self.assertEqual(st, 200)
        bdata = json.loads(raw)
        self.assertEqual(len(bdata["files"]), 1)
        self.assertEqual(bdata["files"][0]["ext"], "MKV")
        self.assertEqual(bdata["files"][0]["path"], str(vid.resolve()))

        # 2) /api/list_files recursively lists video files from parent folder
        st_l, raw_l = self._get(f"/api/list_files?path={self.root / 'library_inbox'}&recursive=1")
        self.assertEqual(st_l, 200)
        ldata = json.loads(raw_l)
        self.assertEqual(ldata["total"], 1)
        self.assertIn("nested", ldata["files"][0]["rel"])

        # 3) /api/search supports plain-ASCII partial search for accented titles
        search_pages = {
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
        with mock.patch(
            "urllib.request.urlopen", side_effect=lambda req, timeout=20: FakeResp(search_pages[req.full_url])
        ):
            st_s, raw_s = self._get("/api/search?type=movie&q=nausicaa")
            self.assertEqual(st_s, 200)
            sdata = json.loads(raw_s)
            self.assertEqual(len(sdata["results"]), 1)
            self.assertEqual(sdata["results"][0]["title"], "Nausicaä of the Valley of the Wind")
            self.assertEqual(sdata["results"][0]["imdb_id"], "tt0087544")

        # 4) Manual assign moves a failed file into planned actions with Plex naming
        st_scan, started = self._post_json(
            "/api/scan",
            {
                "input_path": str(vid),
                "mode": "auto",
                "strategy": "filename",
                "naming_style": "plex",
                "offline": True,
            },
        )
        self.assertEqual(st_scan, 202)
        job_id = started["job_id"]
        job_data = None
        for _ in range(100):
            _, raw_job = self._get(f"/api/jobs/{job_id}")
            job_data = json.loads(raw_job)
            if job_data["status"] != "running":
                break
            time.sleep(0.05)
        assert job_data is not None
        self.assertEqual(len(job_data["failures"]), 1)

        st_a, updated = self._post_json(
            f"/api/jobs/{job_id}/assign",
            {
                "file_path": str(vid),
                "media_type": "movie",
                "title": "Nausicaä of the Valley of the Wind",
                "year": 1984,
                "imdb_id": "tt0087544",
            },
        )
        self.assertEqual(st_a, 200)
        self.assertEqual(len(updated["failures"]), 0)
        self.assertEqual(len(updated["actions"]), 1)
        self.assertEqual(updated["actions"][0]["status"], "planned")
        self.assertEqual(updated["actions"][0]["match_method"], "manual")
        self.assertIn("Nausicaä of the Valley of the Wind (1984) {imdb-tt0087544}.mkv", updated["actions"][0]["destination"])


if __name__ == "__main__":
    unittest.main()
