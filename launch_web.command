#!/usr/bin/env bash
# Double-click in macOS Finder to launch the media-rename Web UI in your browser.
cd "$(dirname "$0")" || exit 1
exec python3 -m media_rename.web "$@"
