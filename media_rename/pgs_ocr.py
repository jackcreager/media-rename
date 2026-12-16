"""Pure-Python Blu-ray PGS (S_HDMV/PGS) bitmap decoder, PNG writer, and cross-platform OCR.

Decodes Blu-ray Presentation Graphic Stream (PGS) RLE-compressed subtitle frames
directly from Matroska block payloads, renders crisp anti-aliased black-on-white
grayscale PNG strips using only Python stdlib (zlib + struct), and runs OS-native
OCR: Apple Vision on macOS (compiled on-demand into the user cache directory),
WinRT OCR on Windows 10/11, or Tesseract as a universal fallback.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .paths import default_cache_dir

SEG_PDS = 0x14  # Palette Definition Segment
SEG_ODS = 0x15  # Object Definition Segment
SEG_PCS = 0x16  # Presentation Composition Segment
SEG_WDS = 0x17  # Window Definition Segment
SEG_END = 0x80  # End of Display Set

_MODULE_DIR = Path(__file__).resolve().parent
_OCR_SWIFT = _MODULE_DIR / "macos_ocr.swift"
_WIN_OCR_PS1 = _MODULE_DIR / "win_ocr.ps1"


@dataclass
class GrayscaleBitmap:
    width: int
    height: int
    pixels: bytes  # row-major 8-bit grayscale (0 = black text, 255 = white background)


@dataclass
class _PartialOds:
    width: int = 0
    height: int = 0
    expected_len: int = 0
    rle_data: bytearray = field(default_factory=bytearray)


def decode_pgs_rle(rle: bytes, width: int, height: int) -> bytearray:
    """Decode Blu-ray PGS RLE stream into width*height 8-bit palette indices."""
    total = width * height
    out = bytearray(total)
    n = len(rle)
    pos = 0
    x = 0
    y = 0

    while pos < n and y < height:
        b = rle[pos]
        pos += 1
        if b != 0:
            if x < width:
                out[y * width + x] = b
                x += 1
            continue

        if pos >= n:
            break
        b2 = rle[pos]
        pos += 1

        if b2 == 0:
            x = 0
            y += 1
            continue

        flag = b2 & 0xC0
        if flag == 0x00:
            run_len = b2 & 0x3F
            x = min(width, x + run_len)
        elif flag == 0x40:
            if pos >= n:
                break
            b3 = rle[pos]
            pos += 1
            run_len = ((b2 & 0x3F) << 8) | b3
            x = min(width, x + run_len)
        elif flag == 0x80:
            if pos >= n:
                break
            color = rle[pos]
            pos += 1
            run_len = b2 & 0x3F
            end_x = min(width, x + run_len)
            if end_x > x:
                row_off = y * width
                out[row_off + x : row_off + end_x] = bytes([color]) * (end_x - x)
                x = end_x
        else:
            if pos + 1 >= n:
                break
            b3 = rle[pos]
            color = rle[pos + 1]
            pos += 2
            run_len = ((b2 & 0x3F) << 8) | b3
            end_x = min(width, x + run_len)
            if end_x > x:
                row_off = y * width
                out[row_off + x : row_off + end_x] = bytes([color]) * (end_x - x)
                x = end_x

    return out


def _palette_to_gray_lut(palette: Dict[int, Tuple[int, int]]) -> bytes:
    """Map PGS palette index -> 8-bit grayscale (0=black text, 255=white background).

    Blu-ray subtitles typically render bright text with a dark outline over a
    transparent background. Mapping only high-luminance opaque pixels to dark
    ink strips the outline so OCR reads crisp, separated letters.
    """
    opaque_ys = [y for (y, a) in palette.values() if a >= 80]
    max_y = max(opaque_ys) if opaque_ys else 255
    bright_text = max_y >= 130

    lut = bytearray([255] * 256)
    if not palette:
        for i in range(1, 256):
            lut[i] = 0
        return bytes(lut)

    if bright_text:
        y_floor = max(65, int(max_y * 0.42))
        y_span = max(1, max_y - y_floor)
        for idx, (y_val, alpha) in palette.items():
            if alpha < 35 or y_val <= y_floor:
                lut[idx] = 255
            else:
                ink = ((y_val - y_floor) / y_span) * (alpha / 255.0)
                ink = max(0.0, min(1.0, ink))
                lut[idx] = int(round(255.0 * (1.0 - ink)))
    else:
        for idx, (_y_val, alpha) in palette.items():
            lut[idx] = 255 if alpha < 35 else max(0, 255 - alpha)

    return bytes(lut)


def _render_and_crop(
    indices: bytearray, width: int, height: int, palette: Dict[int, Tuple[int, int]]
) -> Optional[GrayscaleBitmap]:
    """Apply palette LUT and tightly crop to non-white ink pixels."""
    if width < 8 or height < 8:
        return None
    lut = _palette_to_gray_lut(palette)
    gray = bytes(indices).translate(lut)

    min_x, min_y = width, height
    max_x, max_y = -1, -1
    ink_count = 0

    for y in range(height):
        row_start = y * width
        row = gray[row_start : row_start + width]
        if min(row) >= 225:
            continue
        if y < min_y:
            min_y = y
        if y > max_y:
            max_y = y
        for x, px in enumerate(row):
            if px < 225:
                ink_count += 1
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x

    if max_x < min_x or max_y < min_y or ink_count < 25:
        return None

    crop_w = max_x - min_x + 1
    crop_h = max_y - min_y + 1
    if crop_w < 8 or crop_h < 6:
        return None

    cropped = bytearray(crop_w * crop_h)
    for row_idx, y in enumerate(range(min_y, max_y + 1)):
        src_off = y * width + min_x
        dst_off = row_idx * crop_w
        cropped[dst_off : dst_off + crop_w] = gray[src_off : src_off + crop_w]

    return GrayscaleBitmap(width=crop_w, height=crop_h, pixels=bytes(cropped))


class PgsStreamDecoder:
    """Stateful decoder fed raw Matroska S_HDMV/PGS block payloads."""

    def __init__(self, max_bitmaps: int = 36):
        self.max_bitmaps = max_bitmaps
        self.palettes: Dict[int, Dict[int, Tuple[int, int]]] = {}
        self.active_palette_id: int = 0
        self._partial_ods: Dict[int, _PartialOds] = {}
        self._pending_raw_objects: List[Tuple[int, int, bytearray]] = []
        self._seen_hashes: set = set()
        self.bitmaps: List[GrayscaleBitmap] = []

    @property
    def is_full(self) -> bool:
        return len(self.bitmaps) >= self.max_bitmaps

    def feed_block(self, payload: bytes) -> None:
        if self.is_full or not payload:
            return

        pos = 0
        n = len(payload)
        while pos < n and not self.is_full:
            if pos + 13 <= n and payload[pos : pos + 2] == b"PG" and payload[pos + 10] in (
                SEG_PDS,
                SEG_ODS,
                SEG_PCS,
                SEG_WDS,
                SEG_END,
            ):
                pos += 10

            if pos + 3 > n:
                break
            seg_type = payload[pos]
            seg_len = (payload[pos + 1] << 8) | payload[pos + 2]
            pos += 3
            seg_data = payload[pos : pos + seg_len]
            pos += seg_len

            if seg_type == SEG_PCS:
                if len(seg_data) >= 10:
                    self.active_palette_id = seg_data[9]
            elif seg_type == SEG_PDS:
                self._handle_pds(seg_data)
            elif seg_type == SEG_ODS:
                self._handle_ods(seg_data)
            elif seg_type == SEG_END:
                self._flush_display_set()

    def finalize(self) -> None:
        self._flush_display_set()

    def _handle_pds(self, data: bytes) -> None:
        if len(data) < 2:
            return
        pal_id = data[0]
        pal = self.palettes.setdefault(pal_id, {})
        self.active_palette_id = pal_id
        for off in range(2, len(data) - 4, 5):
            entry_id = data[off]
            y_val = data[off + 1]
            alpha = data[off + 4]
            pal[entry_id] = (y_val, alpha)

    def _handle_ods(self, data: bytes) -> None:
        if len(data) < 4:
            return
        obj_id = (data[0] << 8) | data[1]
        seq_flag = data[3]
        is_first = bool(seq_flag & 0x80)
        is_last = bool(seq_flag & 0x40)

        if is_first:
            if len(data) < 11:
                return
            data_len = (data[4] << 16) | (data[5] << 8) | data[6]
            width = (data[7] << 8) | data[8]
            height = (data[9] << 8) | data[10]
            if width == 0 or height == 0 or width > 4096 or height > 2160:
                return
            part = _PartialOds(
                width=width,
                height=height,
                expected_len=max(0, data_len - 4),
                rle_data=bytearray(data[11:]),
            )
            self._partial_ods[obj_id] = part
        else:
            part = self._partial_ods.get(obj_id)
            if part is None:
                return
            part.rle_data.extend(data[4:])

        if is_last:
            finished = self._partial_ods.pop(obj_id, None)
            if finished and finished.rle_data:
                indices = decode_pgs_rle(bytes(finished.rle_data), finished.width, finished.height)
                self._pending_raw_objects.append((finished.width, finished.height, indices))

    def _flush_display_set(self) -> None:
        if not self._pending_raw_objects:
            return
        pal = self.palettes.get(self.active_palette_id) or (
            next(iter(self.palettes.values())) if self.palettes else {}
        )
        for width, height, indices in self._pending_raw_objects:
            if self.is_full:
                break
            bmp = _render_and_crop(indices, width, height, pal)
            if bmp is None:
                continue
            digest = hashlib.md5(bmp.pixels).digest()
            if digest in self._seen_hashes:
                continue
            self._seen_hashes.add(digest)
            self.bitmaps.append(bmp)
        self._pending_raw_objects.clear()


# --- Pure-Python Grayscale PNG Writer (zero Pillow dependency) ---


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def encode_grayscale_png(width: int, height: int, pixels: bytes) -> bytes:
    """Encode 8-bit grayscale row-major pixels as a valid PNG byte stream."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)
        off = y * width
        raw_rows.extend(pixels[off : off + width])
    idat = zlib.compress(bytes(raw_rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def stitch_bitmaps_to_png_strips(
    bitmaps: Sequence[GrayscaleBitmap],
    cues_per_strip: int = 12,
    pad_x: int = 24,
    pad_y: int = 24,
    max_strip_height: int = 2200,
) -> List[bytes]:
    """Pack cropped subtitle bitmaps vertically into white-padded PNG strips."""
    strips: List[bytes] = []
    batch: List[GrayscaleBitmap] = []
    batch_h = pad_y

    def _flush(items: List[GrayscaleBitmap]) -> None:
        if not items:
            return
        strip_w = max(b.width for b in items) + (pad_x * 2)
        strip_h = sum(b.height for b in items) + pad_y * (len(items) + 1)
        canvas = bytearray([255] * (strip_w * strip_h))
        cur_y = pad_y
        for bmp in items:
            for row in range(bmp.height):
                src_off = row * bmp.width
                dst_off = (cur_y + row) * strip_w + pad_x
                canvas[dst_off : dst_off + bmp.width] = bmp.pixels[src_off : src_off + bmp.width]
            cur_y += bmp.height + pad_y
        strips.append(encode_grayscale_png(strip_w, strip_h, bytes(canvas)))

    for bmp in bitmaps:
        projected_h = batch_h + bmp.height + pad_y
        if batch and (len(batch) >= cues_per_strip or projected_h > max_strip_height):
            _flush(batch)
            batch = []
            batch_h = pad_y
        batch.append(bmp)
        batch_h += bmp.height + pad_y

    _flush(batch)
    return strips


# --- Cross-Platform OS-Aware OCR Execution ---


def _macos_ocr_bin_path() -> Path:
    """Store compiled macOS helper in the user cache dir (never inside the repo)."""
    src_hash = "v1"
    if _OCR_SWIFT.is_file():
        src_hash = hashlib.sha256(_OCR_SWIFT.read_bytes()).hexdigest()[:12]
    return default_cache_dir() / "bin" / f"macos_ocr_{src_hash}"


def ensure_macos_ocr_binary() -> Optional[Path]:
    """Return path to compiled macOS Vision OCR helper (compiles on-demand to user cache)."""
    if sys.platform != "darwin":
        return None
    bin_path = _macos_ocr_bin_path()
    if bin_path.is_file() and os.access(bin_path, os.X_OK):
        return bin_path
    swiftc = shutil.which("swiftc") or ("/usr/bin/swiftc" if Path("/usr/bin/swiftc").exists() else None)
    if not swiftc or not _OCR_SWIFT.is_file():
        return None
    try:
        bin_path.parent.mkdir(parents=True, exist_ok=True)
        cache_dir = Path(tempfile.gettempdir()) / "media_rename_swift_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            [
                swiftc,
                "-O",
                "-module-cache-path",
                str(cache_dir),
                str(_OCR_SWIFT),
                "-o",
                str(bin_path),
                "-framework",
                "Vision",
                "-framework",
                "ImageIO",
                "-framework",
                "Foundation",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode == 0 and bin_path.is_file():
            return bin_path
    except Exception:
        return None
    return None


def _find_windows_powershell() -> Optional[str]:
    if sys.platform != "win32":
        return None
    ps = shutil.which("powershell.exe") or shutil.which("powershell")
    if ps:
        return ps
    sys_root = os.environ.get("SystemRoot", r"C:\Windows")
    candidate = Path(sys_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return str(candidate) if candidate.is_file() else None


def _find_tesseract() -> Optional[str]:
    tesseract = shutil.which("tesseract")
    if tesseract:
        return tesseract
    if sys.platform == "win32" or os.name == "nt":
        for win_candidate in (
            r"C:\Program Files\Tesseract-OCR\tesseract.exe",
            r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        ):
            if Path(win_candidate).is_file():
                return win_candidate
    return None


def _run_macos_vision_ocr(strip_paths: Sequence[str]) -> Tuple[List[str], Optional[str]]:
    macos_bin = ensure_macos_ocr_binary()
    if macos_bin is None:
        return [], None
    try:
        proc = subprocess.run(
            [str(macos_bin), *strip_paths],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if proc.returncode == 0:
            lines = _clean_ocr_lines(proc.stdout.splitlines())
            if lines:
                return lines, None
            return [], "macOS Vision OCR recognized no text from PGS frames."
        return [], proc.stderr.strip() or f"macos_ocr exited with code {proc.returncode}"
    except Exception as exc:
        return [], f"macOS Vision OCR error: {exc}"


def _run_windows_winrt_ocr(strip_paths: Sequence[str]) -> Tuple[List[str], Optional[str]]:
    ps = _find_windows_powershell()
    if not ps or not _WIN_OCR_PS1.is_file():
        return [], None
    try:
        kwargs: Dict[str, object] = {}
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = subprocess.run(
            [
                ps,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(_WIN_OCR_PS1),
                *strip_paths,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
            **kwargs,
        )
        if proc.returncode == 0:
            lines = _clean_ocr_lines(proc.stdout.splitlines())
            if lines:
                return lines, None
            return [], "Windows built-in OCR recognized no text from PGS frames."
        return [], proc.stderr.strip() or f"Windows OCR exited with code {proc.returncode}"
    except Exception as exc:
        return [], f"Windows built-in OCR error: {exc}"


def _run_tesseract_ocr(strip_paths: Sequence[str]) -> Tuple[List[str], Optional[str]]:
    tesseract = _find_tesseract()
    if not tesseract:
        return [], None
    raw_out: List[str] = []
    kwargs: Dict[str, object] = {}
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        for sp in strip_paths:
            proc = subprocess.run(
                [tesseract, sp, "stdout", "--psm", "6", "-l", "eng"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=45,
                **kwargs,
            )
            if proc.returncode == 0:
                raw_out.extend(proc.stdout.splitlines())
        lines = _clean_ocr_lines(raw_out)
        if lines:
            return lines, None
        return [], "Tesseract OCR recognized no text from PGS frames."
    except Exception as exc:
        return [], f"Tesseract OCR error: {exc}"


def _clean_ocr_lines(raw_lines: Sequence[str]) -> List[str]:
    cleaned: List[str] = []
    for raw in raw_lines:
        line = raw.strip()
        line = re.sub(r"^[-–—•·|]+\s*", "", line).strip()
        if not line:
            continue
        if re.fullmatch(r"[\[(][^\]\)]+[\])]", line):
            continue
        line = re.sub(r"\[[^\]]*\]", "", line)
        line = re.sub(r"\([^)]*\)", "", line)
        line = re.sub(r"\s+", " ", line).strip()
        if len(line) >= 3 and re.search(r"[A-Za-z]{2,}", line):
            cleaned.append(line)
    return cleaned


def ocr_pgs_bitmaps(bitmaps: Sequence[GrayscaleBitmap]) -> Tuple[List[str], str, Optional[str]]:
    """Run OS-appropriate OCR on decoded PGS subtitle bitmaps."""
    if not bitmaps:
        return [], "", "No readable subtitle bitmap frames found in PGS track."

    png_strips = stitch_bitmaps_to_png_strips(bitmaps)
    if not png_strips:
        return [], "", "Could not render PGS bitmaps to PNG."

    errors: List[str] = []
    with tempfile.TemporaryDirectory(prefix="media_rename_pgs_") as td:
        strip_paths: List[str] = []
        for idx, png_bytes in enumerate(png_strips):
            p = Path(td) / f"strip_{idx:02d}.png"
            p.write_bytes(png_bytes)
            strip_paths.append(str(p))

        if sys.platform == "darwin":
            lines, err = _run_macos_vision_ocr(strip_paths)
            if lines:
                return lines, "pgs-vision-ocr", None
            if err:
                errors.append(err)
        elif sys.platform == "win32":
            lines, err = _run_windows_winrt_ocr(strip_paths)
            if lines:
                return lines, "pgs-windows-ocr", None
            if err:
                errors.append(err)

        lines, err = _run_tesseract_ocr(strip_paths)
        if lines:
            return lines, "pgs-tesseract", None
        if err:
            errors.append(err)

    if errors:
        return [], "pgs-ocr", " | ".join(errors)

    if sys.platform == "win32":
        hint = (
            "Found Blu-ray PGS subtitles, but Windows built-in OCR and Tesseract were unavailable. "
            "Install Tesseract via: winget install UB-Mannheim.TesseractOCR"
        )
    elif sys.platform == "darwin":
        hint = "Found Blu-ray PGS subtitles, but neither macOS Vision OCR (swiftc) nor tesseract is available."
    else:
        hint = "Found Blu-ray PGS subtitles, but tesseract is not installed (e.g. sudo apt install tesseract-ocr)."
    return [], "", hint
