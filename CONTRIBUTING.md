# Contributing to `media-rename`

Contributions, bug reports, and feature ideas are welcome!

## Principles

- **Zero runtime dependencies**: Everything in `media_rename/` must run using only the Python 3.9+ standard library (external tools like `ffmpeg` or `tesseract` may only be used as optional fallbacks).
- **Format- and media-agnostic**: Treat movies and TV shows as equal citizens across all common video formats (`.mkv`, `.mp4`, `.m4v`, `.mov`, `.avi`, `.webm`, `.ts`, etc.).
- **Safe by default**: Never overwrite existing files, always support dry-run previews, and record every applied rename in a reversible undo manifest.
- **No committed binaries or personal artifacts**: Source files only; compiled helpers (such as the macOS Vision OCR helper) are built on-demand into the user's cache directory.

## Development Setup

```bash
git clone <repo-url>
cd media-rename
pip install -e .
```

Or run directly without installing:

```bash
python3 -m media_rename --help
python3 -m media_rename.web
```

## Running Tests

All tests use `unittest` from the Python standard library and run completely offline using synthetic containers and mocked HTTP responses:

```bash
python3 -m unittest discover -s tests -v
```

Please add unit tests for any new filename patterns, container parsers, naming styles, or API endpoints before opening a pull request.
