"""Launch the local browser UI for media-rename (`media-rename-web` or `python3 -m media_rename.web`)."""

from __future__ import annotations

import argparse
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Optional, Sequence

from .paths import default_cache_db_path, default_undo_dir
from .web_server import create_server


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="media-rename-web",
        description="Run the local browser UI for media-rename (Plex & Jellyfin Media Organizer).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--host", default="127.0.0.1", help="Local interface to bind to.")
    parser.add_argument("--port", type=int, default=8765, help="Local HTTP port.")
    parser.add_argument(
        "--cache-db",
        default=str(default_cache_db_path()),
        help="Path to the shared SQLite cache & daily quota database.",
    )
    parser.add_argument(
        "--undo-dir",
        default=str(default_undo_dir()),
        help="Directory where reversible undo manifests are saved.",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not automatically open a browser tab on startup.",
    )
    args = parser.parse_args(argv)

    try:
        server, _ = create_server(
            host=args.host,
            port=args.port,
            cache_db_path=Path(args.cache_db),
            undo_dir=Path(args.undo_dir),
        )
    except OSError as exc:
        print(f"Error: could not start server on {args.host}:{args.port} ({exc})", file=sys.stderr)
        print("Try specifying a different port, e.g.: media-rename-web --port 8766", file=sys.stderr)
        return 1

    url = f"http://{args.host}:{args.port}"
    print(f"media-rename Web UI running at: {url}")
    print(f"Cache DB: {Path(args.cache_db).expanduser().resolve()}")
    print(f"Undo dir: {Path(args.undo_dir).expanduser().resolve()}")
    print("Press Ctrl+C to stop.")

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
