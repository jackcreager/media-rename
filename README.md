# media-rename

A **zero-dependency** Python 3 tool (CLI + local Web UI) that identifies **movies and TV episodes** across all major video formats and organizes them into clean, metadata-ready **Plex & Jellyfin** libraries.

Works on messy downloads (`Movie.Name.2010.1080p.BluRay.x264.mp4`), disorganized TV folders (`Show.S02E05.avi`), **and** completely unlabeled disc rips (`title_t01.mkv`, `disc2_03.mp4`) using container metadata, pure-Python subtitle extraction, Blu-ray PGS OCR, and open metadata databases — **no API keys or `pip` packages required**.

---

## Key Features

- **All Major Video Formats**: Supports `.mkv`, `.mp4`, `.m4v`, `.mov`, `.avi`, `.webm`, `.ts`, `.m2ts`, `.mts`, `.mpg`, `.mpeg`, `.wmv`, `.flv`, `.ogv`, `.vob`, and `.divx`.
- **Unbiased Movie & TV Identification (Auto Mode by Default)**:
  - **Filename & Container Metadata Matching**: Parses release filenames (movies, TV episodes, specials, multi-episode files like `S01E01-E02`, edition tags like *Director's Cut* / *Extended*), plus embedded MP4/M4V iTunes atoms (`©nam`, `tvsh`, `tvsn`, `tves`, `©day`) and MKV segment titles, then resolves canonical titles, years, episode titles, and provider IDs via open APIs (**Cinemeta**, **IMDb suggestions**, and **TVmaze**).
  - **Subtitle Dialogue Matching for Unlabeled Rips**: When filenames are generic (`title_t01.mkv`, `VTS_01_1.mp4`, `disc1_02.avi`), extracts dialogue directly from:
    - **MKV / WebM**: Pure-Python EBML block seeking (text SRT/ASS/VTT + Blu-ray `S_HDMV/PGS` bitmap OCR) without reading gigabytes of video into memory.
    - **MP4 / M4V / MOV**: Pure-Python ISO BMFF `tx3g` / `text` / `wvtt` timed-text extraction seeking directly over `mdat`.
    - **Any Format**: Companion sidecar `.srt`/`.ass`/`.ssa`/`.vtt` files, plus optional `ffmpeg`/`ffprobe` fallback if installed on `PATH`.
  - Matches dialogue against **QuoDB** and **OpenSubtitles v3** using n-gram containment + TF-IDF cosine scoring.
- **Gold-Standard Plex & Jellyfin Naming**:
  - **`standard`** (default — universal Plex & Jellyfin):
    - Movie: `Movie Name (2010)/Movie Name (2010).mp4`
    - TV Episode: `Show Name (2015)/Season 01/Show Name (2015) - S01E01 - Episode Title.mkv`
    - Multi-Episode: `Show Name (2015)/Season 01/Show Name (2015) - S01E01-E02 - Episode Title.mkv`
  - **`plex`** (adds official Plex provider ID & edition tags):
    - `Movie Name (2010) {imdb-tt1375666}/Movie Name (2010) {imdb-tt1375666} {edition-Director's Cut}.mkv`
    - `Show Name (2015) {imdb-tt...}/Season 01/Show Name (2015) - S01E01 - Episode Title.mkv`
  - **`jellyfin`** (adds official Jellyfin provider ID & edition tags):
    - `Movie Name (2010) [imdbid-tt1375666]/Movie Name (2010) [imdbid-tt1375666] - Director's Cut.mkv`
    - `Show Name (2015) [imdbid-tt...]/Season 01/Show Name (2015) - S01E01 - Episode Title.mkv`
  - Optional `--separate-libraries` splits mixed folders automatically into `Movies/` and `TV Shows/`.
- **Safe by Default**:
  - Dry-run preview unless `--apply` is passed (or **Apply Selected** is clicked in the Web UI).
  - Never overwrites existing files or duplicate collisions.
  - Moves/copies matching sidecars (`.srt`, `.ass`, `.ssa`, `.vtt`, `.sub`, `.idx`, `.sup`, `.nfo`) alongside the video.
  - Saves a reversible JSON undo manifest on every apply (`--undo`).
- **Polite Rate Limiting & Persistent SQLite Cache**:
  - Configurable per-run cap (`--max-requests`), persistent daily cap (`--daily-limit`), per-host delay (`--delay`), and `--offline` mode for 0-request repeat runs.
  - Cache and undo state live in standard OS user cache/state directories (never polluting your repo or media folder).
- **Zero Dependencies**: Runs on Python 3.9+ standard library alone.

---

## Installation & Quick Start

### Double-click launchers (zero install)

- **macOS**: Double-click `launch_web.command` to open the browser UI, or `launch_cli.command` for a pre-configured CLI terminal.
- **Windows**: Double-click `launch_web.bat` to open the browser UI.

### Run from terminal (zero install)

```bash
# Launch the local browser UI at http://127.0.0.1:8765
python3 run_web.py
# (or: python3 -m media_rename.web)

# CLI dry-run preview (movies, TV shows, or mixed folders)
python3 run_cli.py "/path/to/unsorted/media"
# (or: python3 -m media_rename "/path/to/unsorted/media")
```

### Or install as CLI commands

```bash
pip install -e .

media-rename "/path/to/unsorted/media"
media-rename-web
```

---

## Common Workflows

### 1. Inspect files locally first (0 web requests)
Check parsed filename hints, embedded MP4/MKV metadata, subtitle tracks, and sample dialogue before making any network requests:

```bash
media-rename --inspect "/path/to/unsorted/media" --max-files 5
```

### 2. Auto-organize a mixed folder of Movies & TV Shows
Preview first (no files modified), using Plex ID tags and splitting into `Movies/` and `TV Shows/`:

```bash
media-rename "/path/to/unsorted" \
  --output "/path/to/library" \
  --naming-style plex \
  --separate-libraries
```

When the preview looks right, add `--apply` (and optionally `--cleanup-empty-dirs`):

```bash
media-rename "/path/to/unsorted" \
  --output "/path/to/library" \
  --naming-style plex \
  --separate-libraries \
  --apply \
  --cleanup-empty-dirs
```

### 3. Organize a Movies folder for Jellyfin

```bash
media-rename "/path/to/movies" --naming-style jellyfin --apply
```

Or target a specific movie rip (even if the folder has extras/featurettes — subtitle verification identifies the main feature):

```bash
media-rename "/path/to/rip-folder" --movie "Inception" --year 2010
```

### 4. Identify unlabeled TV series rips (Blu-ray / DVD)
For a folder of generic rip files (`title_t01.mkv`, `disc2_t03.mp4`, etc.) belonging to a known series:

```bash
# Batch 1..N: politely caches episode subtitles within rate limits
media-rename "/path/to/series-rips" --show "Planet Earth" --max-requests 25 --delay 2.0

# Once cached, preview & apply all files completely offline (0 web requests)
media-rename "/path/to/series-rips" --show "Planet Earth" --offline --max-files 0 --apply
```

### 5. Revert any batch with one command

```bash
media-rename --undo "/path/to/media_rename_undo_YYYYMMDD_HHMMSS_xxxxxx.json"
```

---

## Local Browser UI

```bash
media-rename-web
# or: python3 -m media_rename.web --port 8766
```

The localhost-only web UI shares the exact same SQLite cache, rate limits, and undo history as the CLI:
- Browse local folders, external drives (`/Volumes`, `/mnt`, `/media`), Windows drives, and UNC network shares.
- Switch cleanly between **Auto (Movies & TV)**, **Known Movie**, and **Known TV Series** modes.
- Pick your **Plex / Jellyfin Naming Style** and **Identification Strategy** (`Auto`, `Filename & Metadata`, or `Subtitles Only`).
- Inspect media locally, review dry-run matches with confidence scores and matched quotes, uncheck anything to skip, apply selected items, and roll back any batch from **Undo History**.

---

## Blu-ray PGS Subtitle OCR (Cross-Platform)

For `.mkv` Blu-ray rips with image-only `S_HDMV/PGS` subtitles (and no sidecar `.srt`), `media-rename` decodes the PGS RLE bitmaps in pure Python and runs your OS's native OCR engine automatically:
- **macOS**: Apple Vision framework (`macos_ocr.swift` is compiled on-demand into your user cache directory — no binaries are stored in the repository).
- **Windows 10/11**: Built-in WinRT OCR (`Windows.Media.Ocr`) via PowerShell, with automatic Tesseract fallback.
- **Linux**: `tesseract` on `PATH` (e.g. `sudo apt install tesseract-ocr`).

OCR results are cached in SQLite so each file is only processed once.

---

## CLI Reference

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--movie "Title"` | *(auto)* | Target a known movie (resolves canonical metadata; verifies via subtitles when multiple files exist). |
| `--show "Title"` | *(auto)* | Target a known TV series (matches episodes via filename `SxxExx` or subtitle dialogue). |
| `--year YYYY` | *(none)* | Optional release/premiere year hint to disambiguate titles. |
| `--imdb ttXXXXXXX` | *(none)* | Optional IMDb ID for direct lookup. |
| `--season SPEC` | *(all)* | Season filter in `--show` mode (`1`, `1,2`, or `1-3`). |
| `--strategy MODE` | `auto` | `auto` (filename + subtitles), `filename` (filename/container only), or `subtitles` (dialogue match only). |
| `--naming-style STYLE` | `standard` | `standard` (Plex & Jellyfin), `plex` (`{imdb-tt...}`), or `jellyfin` (`[imdbid-tt...]`). |
| `--separate-libraries` | `False` | Organize movies under `Movies/` and TV shows under `TV Shows/`. |
| `--output DIR` | *(input)* | Destination root directory for organized files. |
| `--apply` | `False` | Execute renames/moves (without this flag, dry-run preview only). |
| `--copy` | `False` | Copy files instead of moving (with `--apply`). |
| `--no-organize-folders` | `False` | Rename files in place without creating Movie/Show/Season folders. |
| `--extensions LIST` | *(all)* | Comma-separated video extensions to scan (e.g. `.mkv,.mp4,.avi`). |
| `--max-files N` | `25` | Max video files per batch (`0` = all). |
| `--offset N` | `0` | Skip the first N discovered files. |
| `--max-requests N` | `30` | Max outbound HTTP requests per run (`0` = unlimited). |
| `--daily-limit N` | `150` | Persistent daily outbound HTTP request cap (`0` = unlimited). |
| `--delay SEC` | `1.5` | Minimum delay in seconds between requests to the same host. |
| `--offline` | `False` | Match using only local cache (0 web requests). |
| `--inspect PATH` | — | Inspect filename hints, container tags & subtitles locally (0 requests). |
| `--cache-stats` | — | Show cache statistics and today's request count. |
| `--undo FILE` | — | Revert a previous `--apply` batch from its JSON manifest. |

---

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
