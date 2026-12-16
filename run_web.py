#!/usr/bin/env python3
"""Top-level launcher for the media-rename local Web UI."""

from __future__ import annotations

import sys

from media_rename.web import main

if __name__ == "__main__":
    sys.exit(main())
