"""Pure-Python ISO BMFF (MP4 / M4V / MOV) subtitle & metadata extractor.

Parses MP4/M4V/MOV container boxes directly without external tools, seeking
straight over multi-gigabyte 'mdat' media payloads to read:
  1. Embedded text subtitle tracks (tx3g / mov_text, text, wvtt) via stbl sample tables.
  2. Embedded iTunes/QuickTime metadata atoms (©nam, tvsh, tvsn, tves, ©day, stik).
"""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Dict, Iterator, List, Optional, Tuple

from .ebml_mkv import SubtitleTrack, clean_subtitle_cue, select_best_subtitle_track

_SUBTITLE_HANDLERS = {b"sbtl", b"text", b"subt"}
_TEXT_SAMPLE_CODECS = {b"tx3g", b"text", b"wvtt"}


@dataclass
class Mp4Metadata:
    title: str = ""
    show_name: str = ""
    year: Optional[int] = None
    season: Optional[int] = None
    episode: Optional[int] = None
    media_type: str = ""  # "movie", "episode", or ""


@dataclass
class Mp4ExtractionResult:
    lines: List[str] = field(default_factory=list)
    source: str = ""
    selected_track: Optional[SubtitleTrack] = None
    all_subtitle_tracks: List[SubtitleTrack] = field(default_factory=list)
    metadata: Mp4Metadata = field(default_factory=Mp4Metadata)
    error: Optional[str] = None


@dataclass
class _Mp4SubTrackInfo:
    track: SubtitleTrack
    sample_sizes: List[int]
    stsc_entries: List[Tuple[int, int]]  # (first_chunk_1based, samples_per_chunk)
    chunk_offsets: List[int]


def _iter_boxes(f: BinaryIO, start: int, end: int) -> Iterator[Tuple[bytes, int, int]]:
    """Yield (box_type, payload_start, box_end) for direct child boxes in [start, end)."""
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        hdr = f.read(8)
        if len(hdr) < 8:
            break
        size, box_type = struct.unpack(">I4s", hdr)
        header_len = 8
        if size == 1:
            ext = f.read(8)
            if len(ext) < 8:
                break
            size = struct.unpack(">Q", ext)[0]
            header_len = 16
        elif size == 0:
            size = end - pos

        if size < header_len or pos + size > end:
            break
        yield box_type, pos + header_len, pos + size
        pos += size


def _decode_mdhd_language(code: int) -> str:
    """Decode packed 15-bit ISO-639-2/T language code from mdhd box."""
    c1 = ((code >> 10) & 0x1F) + 0x60
    c2 = ((code >> 5) & 0x1F) + 0x60
    c3 = (code & 0x1F) + 0x60
    if all(97 <= c <= 122 for c in (c1, c2, c3)):
        return chr(c1) + chr(c2) + chr(c3)
    return "und"


def _parse_ilst_atom_data(f: BinaryIO, start: int, end: int) -> Tuple[Optional[int], bytes]:
    """Read the first 'data' sub-box inside an iTunes ilst item atom."""
    for btype, pstart, bend in _iter_boxes(f, start, end):
        if btype == b"data" and bend - pstart >= 8:
            f.seek(pstart)
            hdr = f.read(8)
            data_type = struct.unpack(">I", hdr[:4])[0]
            payload = f.read(bend - pstart - 8)
            return data_type, payload
    return None, b""


def _parse_ilst(f: BinaryIO, start: int, end: int) -> Mp4Metadata:
    meta = Mp4Metadata()
    for btype, pstart, bend in _iter_boxes(f, start, end):
        dtype, payload = _parse_ilst_atom_data(f, pstart, bend)
        if not payload:
            continue
        if btype == b"\xa9nam":
            meta.title = payload.decode("utf-8", errors="replace").strip("\x00").strip()
        elif btype == b"tvsh":
            meta.show_name = payload.decode("utf-8", errors="replace").strip("\x00").strip()
        elif btype == b"\xa9day":
            day_str = payload.decode("utf-8", errors="replace").strip()
            m = re.search(r"((?:19|20)\d{2})", day_str)
            if m:
                meta.year = int(m.group(1))
        elif btype == b"tvsn":
            if len(payload) in (1, 2, 4):
                meta.season = int.from_bytes(payload, "big")
        elif btype == b"tves":
            if len(payload) in (1, 2, 4):
                meta.episode = int.from_bytes(payload, "big")
        elif btype == b"stik" and len(payload) >= 1:
            stik = payload[-1]
            if stik == 9:
                meta.media_type = "movie"
            elif stik == 10:
                meta.media_type = "episode"

    if not meta.media_type and meta.show_name and meta.season is not None and meta.episode is not None:
        meta.media_type = "episode"
    return meta


def _parse_udta_metadata(f: BinaryIO, start: int, end: int) -> Mp4Metadata:
    for btype, pstart, bend in _iter_boxes(f, start, end):
        if btype == b"meta":
            # 'meta' is a FullBox (4-byte version/flags) in ISO BMFF, or plain container in legacy QuickTime
            f.seek(pstart)
            probe = f.read(12)
            # Check if bytes 4..8 look like a box type (e.g., hdlr/ilst) after 4-byte FullBox header
            child_start = pstart + 4 if len(probe) >= 12 and probe[8:12] in (b"hdlr", b"ilst", b"keys") else pstart
            for mbtype, mpstart, mbend in _iter_boxes(f, child_start, bend):
                if mbtype == b"ilst":
                    return _parse_ilst(f, mpstart, mbend)
    return Mp4Metadata()


def _parse_stbl(
    f: BinaryIO, start: int, end: int
) -> Tuple[str, List[int], List[Tuple[int, int]], List[int]]:
    codec = ""
    sample_sizes: List[int] = []
    stsc_entries: List[Tuple[int, int]] = []
    chunk_offsets: List[int] = []

    for btype, pstart, bend in _iter_boxes(f, start, end):
        if btype == b"stsd" and bend - pstart >= 16:
            f.seek(pstart + 8)
            entry_hdr = f.read(8)
            if len(entry_hdr) == 8:
                _, fmt = struct.unpack(">I4s", entry_hdr)
                codec = fmt.decode("ascii", errors="replace").strip("\x00")
        elif btype == b"stsz" and bend - pstart >= 12:
            f.seek(pstart)
            hdr = f.read(12)
            _, sample_size, sample_count = struct.unpack(">III", hdr)
            if sample_size > 0:
                sample_sizes = [sample_size] * min(sample_count, 50_000)
            else:
                count = min(sample_count, (bend - pstart - 12) // 4, 50_000)
                raw = f.read(count * 4)
                sample_sizes = list(struct.unpack(f">{count}I", raw))
        elif btype == b"stsc" and bend - pstart >= 8:
            f.seek(pstart)
            _, entry_count = struct.unpack(">II", f.read(8))
            count = min(entry_count, (bend - pstart - 8) // 12, 50_000)
            raw = f.read(count * 12)
            for i in range(count):
                first_chunk, spc, _ = struct.unpack_from(">III", raw, i * 12)
                stsc_entries.append((first_chunk, spc))
        elif btype == b"stco" and bend - pstart >= 8:
            f.seek(pstart)
            _, entry_count = struct.unpack(">II", f.read(8))
            count = min(entry_count, (bend - pstart - 8) // 4, 50_000)
            raw = f.read(count * 4)
            chunk_offsets = list(struct.unpack(f">{count}I", raw))
        elif btype == b"co64" and bend - pstart >= 8:
            f.seek(pstart)
            _, entry_count = struct.unpack(">II", f.read(8))
            count = min(entry_count, (bend - pstart - 8) // 8, 50_000)
            raw = f.read(count * 8)
            chunk_offsets = list(struct.unpack(f">{count}Q", raw))

    return codec, sample_sizes, stsc_entries, chunk_offsets


def _parse_trak(f: BinaryIO, start: int, end: int, fallback_track_num: int) -> Optional[_Mp4SubTrackInfo]:
    track_id = fallback_track_num
    language = "und"
    handler = b""
    track_name = ""
    codec = ""
    sample_sizes: List[int] = []
    stsc_entries: List[Tuple[int, int]] = []
    chunk_offsets: List[int] = []

    for btype, pstart, bend in _iter_boxes(f, start, end):
        if btype == b"tkhd" and bend - pstart >= 20:
            f.seek(pstart)
            ver = f.read(1)[0]
            if ver == 1 and bend - pstart >= 28:
                f.seek(pstart + 20)
                track_id = struct.unpack(">I", f.read(4))[0]
            else:
                f.seek(pstart + 12)
                track_id = struct.unpack(">I", f.read(4))[0]
        elif btype == b"mdia":
            for mbtype, mpstart, mbend in _iter_boxes(f, pstart, bend):
                if mbtype == b"mdhd" and mbend - mpstart >= 24:
                    f.seek(mpstart)
                    ver = f.read(1)[0]
                    lang_off = 32 if ver == 1 else 20
                    if mbend - mpstart >= lang_off + 2:
                        f.seek(mpstart + lang_off)
                        lang_code = struct.unpack(">H", f.read(2))[0]
                        language = _decode_mdhd_language(lang_code)
                elif mbtype == b"hdlr" and mbend - mpstart >= 12:
                    f.seek(mpstart + 8)
                    handler = f.read(4)
                    if mbend - mpstart > 24:
                        f.seek(mpstart + 24)
                        raw_name = f.read(min(128, mbend - mpstart - 24))
                        track_name = raw_name.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
                elif mbtype == b"minf":
                    for nbtype, npstart, nbend in _iter_boxes(f, mpstart, mbend):
                        if nbtype == b"stbl":
                            codec, sample_sizes, stsc_entries, chunk_offsets = _parse_stbl(f, npstart, nbend)

    if handler not in _SUBTITLE_HANDLERS and codec.encode("ascii", errors="ignore") not in _TEXT_SAMPLE_CODECS:
        return None

    codec_label = codec or handler.decode("ascii", errors="replace")
    track = SubtitleTrack(
        track_number=track_id,
        codec_id=codec_label,
        language=language,
        name=track_name,
        flag_default=True,
        flag_forced="forced" in track_name.lower(),
    )
    return _Mp4SubTrackInfo(
        track=track,
        sample_sizes=sample_sizes,
        stsc_entries=stsc_entries,
        chunk_offsets=chunk_offsets,
    )


def _iter_sample_locations(info: _Mp4SubTrackInfo) -> Iterator[Tuple[int, int]]:
    """Yield (file_offset, byte_length) for every sample in the track."""
    if not info.chunk_offsets or not info.sample_sizes:
        return

    num_chunks = len(info.chunk_offsets)
    stsc = info.stsc_entries or [(1, 1)]
    sample_idx = 0
    total_samples = len(info.sample_sizes)

    for entry_idx, (first_chunk, spc) in enumerate(stsc):
        next_first = stsc[entry_idx + 1][0] if entry_idx + 1 < len(stsc) else num_chunks + 1
        for chunk_1based in range(first_chunk, min(next_first, num_chunks + 1)):
            offset = info.chunk_offsets[chunk_1based - 1]
            for _ in range(spc):
                if sample_idx >= total_samples:
                    return
                sz = info.sample_sizes[sample_idx]
                sample_idx += 1
                yield offset, sz
                offset += sz


def _decode_mp4_subtitle_sample(raw: bytes, codec: str) -> List[str]:
    if not raw:
        return []
    codec_low = codec.lower()

    if codec_low == "wvtt":
        # WebVTT in MP4: vttc box containing payl box
        lines: List[str] = []
        pos = 0
        n = len(raw)
        while pos + 8 <= n:
            size, btype = struct.unpack_from(">I4s", raw, pos)
            if size < 8 or pos + size > n:
                break
            if btype == b"vttc":
                sub_pos = pos + 8
                sub_end = pos + size
                while sub_pos + 8 <= sub_end:
                    ssize, stype = struct.unpack_from(">I4s", raw, sub_pos)
                    if ssize < 8 or sub_pos + ssize > sub_end:
                        break
                    if stype == b"payl":
                        txt = raw[sub_pos + 8 : sub_pos + ssize].decode("utf-8", errors="replace")
                        lines.extend(clean_subtitle_cue(txt, "S_TEXT/UTF8"))
                    sub_pos += ssize
            pos += size
        return lines

    # tx3g / text: 2-byte big-endian string length followed by UTF-8 or UTF-16 text
    if len(raw) < 2:
        return []
    text_len = struct.unpack(">H", raw[:2])[0]
    if text_len == 0 or 2 + text_len > len(raw):
        return []
    text_bytes = raw[2 : 2 + text_len]
    if text_bytes.startswith((b"\xfe\xff", b"\xff\xfe")):
        decoded = text_bytes.decode("utf-16", errors="replace")
    else:
        decoded = text_bytes.decode("utf-8", errors="replace")
    return clean_subtitle_cue(decoded, "S_TEXT/UTF8")


def extract_mp4_subtitles_and_metadata(
    mp4_path: Path,
    preferred_lang: str = "eng",
    max_cues: int = 200,
) -> Mp4ExtractionResult:
    """Extract embedded text subtitles and iTunes/QuickTime metadata from MP4/M4V/MOV."""
    result = Mp4ExtractionResult(source="mp4-builtin")
    file_size = mp4_path.stat().st_size

    with mp4_path.open("rb") as f:
        moov_bounds: Optional[Tuple[int, int]] = None
        for btype, pstart, bend in _iter_boxes(f, 0, file_size):
            if btype == b"moov":
                moov_bounds = (pstart, bend)
                break

        if moov_bounds is None:
            result.error = "Not a valid MP4/M4V/MOV container (moov box not found)."
            return result

        moov_start, moov_end = moov_bounds
        sub_infos: List[_Mp4SubTrackInfo] = []
        track_counter = 0

        for btype, pstart, bend in _iter_boxes(f, moov_start, moov_end):
            if btype == b"udta":
                result.metadata = _parse_udta_metadata(f, pstart, bend)
            elif btype == b"trak":
                track_counter += 1
                info = _parse_trak(f, pstart, bend, fallback_track_num=track_counter)
                if info is not None:
                    sub_infos.append(info)

        result.all_subtitle_tracks = [i.track for i in sub_infos]
        if not sub_infos:
            result.error = "No embedded subtitle tracks found in MP4/M4V/MOV container."
            return result

        chosen_track = select_best_subtitle_track(result.all_subtitle_tracks, preferred_lang=preferred_lang)
        if chosen_track is None:
            codecs = ", ".join(sorted({t.codec_id for t in result.all_subtitle_tracks}))
            result.error = f"No text subtitle tracks found in MP4/M4V/MOV (codecs: {codecs})."
            return result

        result.selected_track = chosen_track
        chosen_info = next(i for i in sub_infos if i.track is chosen_track)

        lines: List[str] = []
        for offset, size in _iter_sample_locations(chosen_info):
            if len(lines) >= max_cues:
                break
            if size <= 0 or size > 65536 or offset + size > file_size:
                continue
            f.seek(offset)
            raw = f.read(size)
            cue_lines = _decode_mp4_subtitle_sample(raw, chosen_track.codec_id)
            if cue_lines:
                lines.extend(cue_lines)

        result.lines = lines[:max_cues]
        result.source = f"mp4-{chosen_track.codec_id.lower()}"
        if not result.lines:
            result.error = (
                f"Selected MP4 subtitle track #{chosen_track.track_number} ({chosen_track.codec_id}) "
                "contained no readable dialogue cues."
            )
        return result
