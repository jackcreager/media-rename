"""Pure-Python Matroska / WebM (MKV/EBML) subtitle and metadata extractor.

Reads embedded text subtitle tracks (SRT/UTF-8, ASS/SSA, WebVTT), Blu-ray PGS
image tracks, and Segment title metadata directly from multi-gigabyte MKV/WebM
files without reading video/audio frames into memory, by seeking past
non-matching tracks at the EBML block level.
"""

from __future__ import annotations

import re
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Dict, List, Optional, Tuple

from .pgs_ocr import PgsStreamDecoder, ocr_pgs_bitmaps

# EBML Element IDs (Matroska specification)
ID_EBML = 0x1A45DFA3
ID_SEGMENT = 0x18538067
ID_SEEK_HEAD = 0x114D9B74
ID_SEEK = 0x4DBB
ID_SEEK_ID = 0x53AB
ID_SEEK_POSITION = 0x53AC
ID_SEGMENT_INFO = 0x1549A966
ID_TITLE = 0x7BA9
ID_TRACKS = 0x1654AE6B
ID_TRACK_ENTRY = 0xAE
ID_TRACK_NUMBER = 0xD7
ID_TRACK_TYPE = 0x83
ID_FLAG_DEFAULT = 0x88
ID_FLAG_FORCED = 0x55AA
ID_LANGUAGE = 0x22B59C
ID_LANGUAGE_IETF = 0x22B59D
ID_NAME = 0x536E
ID_CODEC_ID = 0x86
ID_CONTENT_ENCODINGS = 0x6D80
ID_CONTENT_ENCODING = 0x6240
ID_CONTENT_COMPRESSION = 0x5034
ID_CONTENT_COMP_ALGO = 0x4254
ID_CONTENT_COMP_SETTINGS = 0x4255
ID_CLUSTER = 0x1F43B675
ID_CUES = 0x1C53BB6B
ID_ATTACHMENTS = 0x1941A469
ID_CHAPTERS = 0x1043A770
ID_TAGS = 0x1254C367
ID_TIMESTAMP = 0xE7
ID_SIMPLE_BLOCK = 0xA3
ID_BLOCK_GROUP = 0xA0
ID_BLOCK = 0xA1

SEGMENT_TOP_LEVEL_IDS = {
    ID_SEEK_HEAD,
    ID_SEGMENT_INFO,
    ID_TRACKS,
    ID_CHAPTERS,
    ID_CLUSTER,
    ID_CUES,
    ID_ATTACHMENTS,
    ID_TAGS,
}

TRACK_TYPE_SUBTITLE = 0x11

TEXT_SUBTITLE_CODECS = {
    "S_TEXT/UTF8",
    "S_TEXT/ASCII",
    "S_TEXT/ASS",
    "S_TEXT/SSA",
    "S_TEXT/WEBVTT",
    "S_TEXT/USF",
    "TX3G",
    "TEXT",
    "WVTT",
    "MOV_TEXT",
    "SUBRIP",
    "SRT",
    "ASS",
    "SSA",
    "WEBVTT",
}

IMAGE_SUBTITLE_CODECS = {
    "S_HDMV/PGS",
    "S_VOBSUB",
    "S_DVBSUB",
    "S_HDMV/TEXTST",
    "HDMV_PGS_SUBTITLE",
    "DVD_SUBTITLE",
    "DVB_SUBTITLE",
}

ENGLISH_LANG_CODES = {"eng", "en", "en-us", "en-gb", "und", ""}

UNKNOWN_SIZES = {
    (1, 0x7F),
    (2, 0x3FFF),
    (3, 0x1FFFFF),
    (4, 0x0FFFFFFF),
    (5, 0x07FFFFFFFF),
    (6, 0x03FFFFFFFFFF),
    (7, 0x01FFFFFFFFFFFF),
    (8, 0x00FFFFFFFFFFFFFF),
}


@dataclass
class SubtitleTrack:
    track_number: int
    codec_id: str
    language: str = "und"
    name: str = ""
    flag_default: bool = True
    flag_forced: bool = False
    compression_algo: Optional[int] = None  # 0 = zlib, 3 = header stripping
    compression_settings: bytes = b""

    @property
    def is_text(self) -> bool:
        return self.codec_id.upper() in TEXT_SUBTITLE_CODECS

    @property
    def is_image(self) -> bool:
        return self.codec_id.upper() in IMAGE_SUBTITLE_CODECS


@dataclass
class MkvExtractionResult:
    lines: List[str] = field(default_factory=list)
    source: str = ""
    selected_track: Optional[SubtitleTrack] = None
    all_subtitle_tracks: List[SubtitleTrack] = field(default_factory=list)
    segment_title: str = ""
    error: Optional[str] = None


def clean_subtitle_cue(raw_text: str, codec_id: str = "S_TEXT/UTF8") -> List[str]:
    """Normalize raw subtitle payload from SRT/ASS/VTT/tx3g into clean dialogue lines."""
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    codec = codec_id.upper()

    if codec in {"S_TEXT/ASS", "S_TEXT/SSA", "ASS", "SSA"}:
        parts = text.split(",", 8)
        if len(parts) == 9:
            text = parts[8]
        text = re.sub(r"\{[^}]*\}", "", text)
        text = text.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")

    text = re.sub(r"<[^>]+>", "", text)

    lines: List[str] = []
    for line in text.split("\n"):
        cleaned = line.strip()
        cleaned = re.sub(r"^[-–—]\s*", "", cleaned).strip()
        if not cleaned:
            continue
        if re.fullmatch(r"[\[(][^\]\)]+[\])]", cleaned):
            continue
        cleaned = re.sub(r"\[[^\]]*\]", "", cleaned)
        cleaned = re.sub(r"\([^)]*\)", "", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if len(cleaned) >= 2:
            lines.append(cleaned)
    return lines


def select_best_subtitle_track(
    tracks: List[SubtitleTrack], preferred_lang: str = "eng"
) -> Optional[SubtitleTrack]:
    """Choose the best full-dialogue text subtitle track.

    Deprioritizes forced/foreign-only tracks, commentary tracks, and non-matching languages.
    """
    text_tracks = [t for t in tracks if t.is_text]
    if not text_tracks:
        return None

    pref = preferred_lang.lower().strip()
    pref_short = pref[:2]

    def score(track: SubtitleTrack) -> Tuple[int, int, int, int, int]:
        lang = track.language.lower()
        name_lower = track.name.lower()

        if lang == pref or lang.startswith(pref_short + "-") or lang == pref_short:
            lang_score = 3
        elif pref in ENGLISH_LANG_CODES and lang in {"eng", "en", "en-us", "en-gb"}:
            lang_score = 3
        elif lang in {"und", ""}:
            lang_score = 2
        else:
            lang_score = 0

        is_forced_name = any(w in name_lower for w in ("forced", "foreign", "signs", "songs"))
        not_forced = 0 if (track.flag_forced or is_forced_name) else 1
        not_commentary = 0 if "commentary" in name_lower else 1
        codec_score = 2 if track.codec_id.upper() in {"S_TEXT/UTF8", "TX3G", "SUBRIP", "SRT"} else 1
        default_score = 1 if track.flag_default else 0
        return (lang_score, not_forced, not_commentary, codec_score, default_score)

    return max(text_tracks, key=score)


def _read_vint_id(f: BinaryIO, limit: Optional[int] = None) -> Optional[Tuple[int, int]]:
    if limit is not None and f.tell() >= limit:
        return None
    b0 = f.read(1)
    if not b0:
        return None
    first = b0[0]
    if first == 0:
        return None
    length = 1
    mask = 0x80
    while (first & mask) == 0:
        mask >>= 1
        length += 1
        if length > 4:
            return None
    rest = f.read(length - 1)
    if len(rest) < length - 1:
        return None
    val = first
    for b in rest:
        val = (val << 8) | b
    return val, length


def _read_vint_size(f: BinaryIO, limit: Optional[int] = None) -> Optional[Tuple[Optional[int], int]]:
    if limit is not None and f.tell() >= limit:
        return None
    b0 = f.read(1)
    if not b0:
        return None
    first = b0[0]
    if first == 0:
        return None
    length = 1
    mask = 0x80
    while (first & mask) == 0:
        mask >>= 1
        length += 1
        if length > 8:
            return None
    rest = f.read(length - 1)
    if len(rest) < length - 1:
        return None
    val = first & (mask - 1)
    for b in rest:
        val = (val << 8) | b
    if (length, val) in UNKNOWN_SIZES:
        return None, length
    return val, length


def _read_uint(data: bytes) -> int:
    val = 0
    for b in data:
        val = (val << 8) | b
    return val


def _parse_vint_from_bytes(buf: bytes, offset: int = 0) -> Optional[Tuple[int, int]]:
    if offset >= len(buf):
        return None
    first = buf[offset]
    if first == 0:
        return None
    length = 1
    mask = 0x80
    while (first & mask) == 0:
        mask >>= 1
        length += 1
        if length > 8 or offset + length > len(buf):
            return None
    val = first & (mask - 1)
    for i in range(1, length):
        val = (val << 8) | buf[offset + i]
    return val, length


def _iter_children(f: BinaryIO, end_pos: int):
    while f.tell() < end_pos:
        id_res = _read_vint_id(f, end_pos)
        if id_res is None:
            break
        elem_id, _ = id_res
        size_res = _read_vint_size(f, end_pos)
        if size_res is None:
            break
        size, _ = size_res
        data_start = f.tell()
        elem_end = end_pos if size is None else min(data_start + size, end_pos)
        yield elem_id, data_start, size, elem_end
        if size is None:
            break
        f.seek(elem_end)


def _parse_seek_head(f: BinaryIO, start: int, end: int) -> Dict[int, int]:
    seeks: Dict[int, int] = {}
    f.seek(start)
    for elem_id, dstart, _, dend in _iter_children(f, end):
        if elem_id != ID_SEEK:
            continue
        target_id: Optional[int] = None
        target_pos: Optional[int] = None
        f.seek(dstart)
        for cid, cdstart, csize, cdend in _iter_children(f, dend):
            if csize is None:
                continue
            raw = f.read(cdend - cdstart)
            if cid == ID_SEEK_ID:
                target_id = _read_uint(raw)
            elif cid == ID_SEEK_POSITION:
                target_pos = _read_uint(raw)
        if target_id is not None and target_pos is not None and target_id not in seeks:
            seeks[target_id] = target_pos
    return seeks


def _parse_segment_info_title(f: BinaryIO, start: int, end: int) -> str:
    f.seek(start)
    for elem_id, dstart, size, dend in _iter_children(f, end):
        if elem_id == ID_TITLE and size is not None:
            raw = f.read(dend - dstart)
            return raw.decode("utf-8", errors="replace").strip("\x00").strip()
    return ""


def _parse_tracks(f: BinaryIO, start: int, end: int) -> List[SubtitleTrack]:
    sub_tracks: List[SubtitleTrack] = []
    f.seek(start)
    for elem_id, dstart, _, dend in _iter_children(f, end):
        if elem_id != ID_TRACK_ENTRY:
            continue
        track_num = None
        track_type = None
        codec_id = ""
        language = "und"
        name = ""
        flag_default = True
        flag_forced = False
        comp_algo: Optional[int] = None
        comp_settings = b""

        f.seek(dstart)
        for cid, cdstart, csize, cdend in _iter_children(f, dend):
            if cid == ID_CONTENT_ENCODINGS:
                f.seek(cdstart)
                for eid, edstart, _, edend in _iter_children(f, cdend):
                    if eid != ID_CONTENT_ENCODING:
                        continue
                    f.seek(edstart)
                    for ceid, cedstart, _, cedend in _iter_children(f, edend):
                        if ceid != ID_CONTENT_COMPRESSION:
                            continue
                        comp_algo = 0
                        f.seek(cedstart)
                        for ccid, ccdstart, _, ccdend in _iter_children(f, cedend):
                            raw = f.read(ccdend - ccdstart)
                            if ccid == ID_CONTENT_COMP_ALGO:
                                comp_algo = _read_uint(raw)
                            elif ccid == ID_CONTENT_COMP_SETTINGS:
                                comp_settings = raw
                continue

            if csize is None:
                continue
            raw = f.read(cdend - cdstart)
            if cid == ID_TRACK_NUMBER:
                track_num = _read_uint(raw)
            elif cid == ID_TRACK_TYPE:
                track_type = _read_uint(raw)
            elif cid == ID_CODEC_ID:
                codec_id = raw.decode("ascii", errors="replace").strip("\x00")
            elif cid == ID_LANGUAGE:
                language = raw.decode("ascii", errors="replace").strip("\x00").lower()
            elif cid == ID_LANGUAGE_IETF:
                ietf = raw.decode("ascii", errors="replace").strip("\x00").lower()
                if ietf:
                    language = ietf
            elif cid == ID_NAME:
                name = raw.decode("utf-8", errors="replace").strip("\x00")
            elif cid == ID_FLAG_DEFAULT:
                flag_default = _read_uint(raw) != 0
            elif cid == ID_FLAG_FORCED:
                flag_forced = _read_uint(raw) != 0

        if track_type == TRACK_TYPE_SUBTITLE and track_num is not None:
            sub_tracks.append(
                SubtitleTrack(
                    track_number=track_num,
                    codec_id=codec_id,
                    language=language or "und",
                    name=name,
                    flag_default=flag_default,
                    flag_forced=flag_forced,
                    compression_algo=comp_algo,
                    compression_settings=comp_settings,
                )
            )
    return sub_tracks


def _decode_block_bytes(raw_payload: bytes, track: SubtitleTrack) -> bytes:
    data = raw_payload
    if track.compression_algo == 0:
        try:
            data = zlib.decompress(data)
        except zlib.error:
            pass
    elif track.compression_algo == 3 and track.compression_settings:
        data = track.compression_settings + data
    return data


def _decode_block_payload(raw_payload: bytes, track: SubtitleTrack) -> str:
    data = _decode_block_bytes(raw_payload, track)
    for enc in ("utf-8", "utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _extract_raw_from_block(
    f: BinaryIO,
    block_start: int,
    block_size: int,
    tracks_by_num: Dict[int, SubtitleTrack],
) -> Optional[Tuple[int, bytes]]:
    if block_size <= 4:
        return None
    f.seek(block_start)
    header = f.read(min(12, block_size))
    vint = _parse_vint_from_bytes(header, 0)
    if vint is None:
        return None
    track_num, vint_len = vint
    track = tracks_by_num.get(track_num)
    if track is None:
        return None

    payload_offset = vint_len + 3
    if payload_offset >= block_size:
        return None
    f.seek(block_start + payload_offset)
    raw_payload = f.read(block_size - payload_offset)
    return track_num, _decode_block_bytes(raw_payload, track)


def _extract_lines_from_block(
    f: BinaryIO,
    block_start: int,
    block_size: int,
    target_track: SubtitleTrack,
) -> List[str]:
    if block_size <= 4:
        return []
    f.seek(block_start)
    header = f.read(min(12, block_size))
    vint = _parse_vint_from_bytes(header, 0)
    if vint is None:
        return []
    track_num, vint_len = vint
    if track_num != target_track.track_number:
        return []

    payload_offset = vint_len + 3
    if payload_offset >= block_size:
        return []
    f.seek(block_start + payload_offset)
    raw_payload = f.read(block_size - payload_offset)
    decoded = _decode_block_payload(raw_payload, target_track)
    return clean_subtitle_cue(decoded, target_track.codec_id)


def _locate_segment_and_tracks(
    f: BinaryIO, file_size: int
) -> Tuple[Optional[int], Optional[int], List[SubtitleTrack], str]:
    f.seek(0)
    seg_data_start: Optional[int] = None
    seg_end: Optional[int] = None

    for elem_id, dstart, size, dend in _iter_children(f, file_size):
        if elem_id == ID_SEGMENT:
            seg_data_start = dstart
            seg_end = file_size if size is None else dend
            break

    if seg_data_start is None or seg_end is None:
        return None, None, [], ""

    tracks: List[SubtitleTrack] = []
    seek_positions: Dict[int, int] = {}
    segment_title = ""

    f.seek(seg_data_start)
    for elem_id, dstart, size, dend in _iter_children(f, seg_end):
        if elem_id == ID_SEEK_HEAD:
            seek_positions.update(_parse_seek_head(f, dstart, dend))
        elif elem_id == ID_SEGMENT_INFO and not segment_title:
            segment_title = _parse_segment_info_title(f, dstart, dend)
        elif elem_id == ID_TRACKS:
            tracks = _parse_tracks(f, dstart, dend)
        elif elem_id == ID_CLUSTER:
            if not tracks and ID_TRACKS in seek_positions:
                tracks_elem_pos = seg_data_start + seek_positions[ID_TRACKS]
                if seg_data_start <= tracks_elem_pos < seg_end:
                    f.seek(tracks_elem_pos)
                    tid = _read_vint_id(f, seg_end)
                    tsize = _read_vint_size(f, seg_end) if tid else None
                    if tid and tid[0] == ID_TRACKS and tsize:
                        tdstart = f.tell()
                        tdend = seg_end if tsize[0] is None else min(tdstart + tsize[0], seg_end)
                        tracks = _parse_tracks(f, tdstart, tdend)
            break

    return seg_data_start, seg_end, tracks, segment_title


def select_candidate_pgs_tracks(
    tracks: List[SubtitleTrack], preferred_lang: str = "eng"
) -> List[SubtitleTrack]:
    """Rank S_HDMV/PGS tracks, returning top candidate(s) in priority order."""
    pgs_tracks = [t for t in tracks if t.codec_id.upper() == "S_HDMV/PGS"]
    if not pgs_tracks:
        return []

    pref = preferred_lang.lower().strip()
    pref_short = pref[:2]

    def score(track: SubtitleTrack) -> Tuple[int, int, int, int]:
        lang = track.language.lower()
        name_lower = track.name.lower()

        if lang == pref or lang.startswith(pref_short + "-") or lang == pref_short:
            lang_score = 3
        elif pref in ENGLISH_LANG_CODES and lang in {"eng", "en", "en-us", "en-gb"}:
            lang_score = 3
        elif lang in {"und", ""}:
            lang_score = 2
        else:
            lang_score = 0

        is_forced_name = any(w in name_lower for w in ("forced", "foreign", "signs", "songs"))
        not_forced = 0 if (track.flag_forced or is_forced_name) else 1
        not_commentary = 0 if "commentary" in name_lower else 1
        default_score = 1 if track.flag_default else 0
        return (lang_score, not_forced, not_commentary, default_score)

    ranked = sorted(pgs_tracks, key=score, reverse=True)
    best_lang_score = score(ranked[0])[0]
    same_lang = [t for t in ranked if score(t)[0] == best_lang_score and score(t)[2] == 1]
    return (same_lang or ranked)[:4]


def extract_mkv_text_subtitles(
    mkv_path: Path,
    preferred_lang: str = "eng",
    max_cues: int = 200,
) -> MkvExtractionResult:
    """Fast pure-Python Matroska/WebM subtitle & segment title extraction."""
    result = MkvExtractionResult(source="mkv-builtin")
    file_size = mkv_path.stat().st_size

    with mkv_path.open("rb") as f:
        seg_start, seg_end, tracks, seg_title = _locate_segment_and_tracks(f, file_size)
        result.all_subtitle_tracks = tracks
        result.segment_title = seg_title

        if seg_start is None or seg_end is None:
            result.error = "Not a valid Matroska/EBML file (Segment element not found)."
            return result

        if not tracks:
            result.error = "No embedded subtitle tracks found in Matroska container."
            return result

        target = select_best_subtitle_track(tracks, preferred_lang=preferred_lang)
        if target is None:
            codecs = ", ".join(sorted({t.codec_id for t in tracks}))
            result.error = (
                f"No text subtitle tracks found (found image/unsupported codecs: {codecs})."
            )
            return result

        result.selected_track = target
        lines: List[str] = []

        f.seek(seg_start)
        while f.tell() < seg_end and len(lines) < max_cues:
            id_res = _read_vint_id(f, seg_end)
            if id_res is None:
                break
            elem_id, _ = id_res
            size_res = _read_vint_size(f, seg_end)
            if size_res is None:
                break
            size, _ = size_res
            dstart = f.tell()
            dend = seg_end if size is None else min(dstart + size, seg_end)

            if elem_id != ID_CLUSTER:
                if size is None:
                    break
                f.seek(dend)
                continue

            f.seek(dstart)
            while f.tell() < dend and len(lines) < max_cues:
                pos_before = f.tell()
                cid_res = _read_vint_id(f, dend)
                if cid_res is None:
                    break
                cid, _ = cid_res
                if size is None and cid in SEGMENT_TOP_LEVEL_IDS:
                    f.seek(pos_before)
                    break
                csize_res = _read_vint_size(f, dend)
                if csize_res is None:
                    break
                csize, _ = csize_res
                cdstart = f.tell()
                cdend = dend if csize is None else min(cdstart + csize, dend)

                if cid == ID_SIMPLE_BLOCK and csize is not None:
                    cue_lines = _extract_lines_from_block(f, cdstart, cdend - cdstart, target)
                    if cue_lines:
                        lines.extend(cue_lines)
                elif cid == ID_BLOCK_GROUP:
                    f.seek(cdstart)
                    for bgid, bgdstart, bgsize, bgdend in _iter_children(f, cdend):
                        if bgid == ID_BLOCK and bgsize is not None:
                            cue_lines = _extract_lines_from_block(
                                f, bgdstart, bgdend - bgdstart, target
                            )
                            if cue_lines:
                                lines.extend(cue_lines)
                if csize is None:
                    break
                f.seek(cdend)
            else:
                if size is not None:
                    f.seek(dend)

        result.lines = lines[:max_cues]
        if not result.lines:
            result.error = (
                f"Selected subtitle track #{target.track_number} ({target.codec_id}, {target.language}) "
                "contained no readable dialogue cues."
            )
        return result


def extract_mkv_pgs_subtitles(
    mkv_path: Path,
    preferred_lang: str = "eng",
    max_bitmaps: int = 36,
) -> MkvExtractionResult:
    """Decode Blu-ray S_HDMV/PGS subtitle bitmaps directly from MKV and OCR them."""
    result = MkvExtractionResult(source="pgs-ocr")
    file_size = mkv_path.stat().st_size

    with mkv_path.open("rb") as f:
        seg_start, seg_end, tracks, seg_title = _locate_segment_and_tracks(f, file_size)
        result.all_subtitle_tracks = tracks
        result.segment_title = seg_title
        if seg_start is None or seg_end is None:
            result.error = "Not a valid Matroska/EBML file (Segment element not found)."
            return result

        candidates = select_candidate_pgs_tracks(tracks, preferred_lang=preferred_lang)
        if not candidates:
            result.error = "No Blu-ray PGS (S_HDMV/PGS) subtitle tracks found."
            return result

        tracks_by_num = {t.track_number: t for t in candidates}
        decoders = {t.track_number: PgsStreamDecoder(max_bitmaps=max_bitmaps) for t in candidates}

        f.seek(seg_start)
        done = False
        while f.tell() < seg_end and not done:
            id_res = _read_vint_id(f, seg_end)
            if id_res is None:
                break
            elem_id, _ = id_res
            size_res = _read_vint_size(f, seg_end)
            if size_res is None:
                break
            size, _ = size_res
            dstart = f.tell()
            dend = seg_end if size is None else min(dstart + size, seg_end)

            if elem_id != ID_CLUSTER:
                if size is None:
                    break
                f.seek(dend)
                continue

            f.seek(dstart)
            while f.tell() < dend and not done:
                pos_before = f.tell()
                cid_res = _read_vint_id(f, dend)
                if cid_res is None:
                    break
                cid, _ = cid_res
                if size is None and cid in SEGMENT_TOP_LEVEL_IDS:
                    f.seek(pos_before)
                    break
                csize_res = _read_vint_size(f, dend)
                if csize_res is None:
                    break
                csize, _ = csize_res
                cdstart = f.tell()
                cdend = dend if csize is None else min(cdstart + csize, dend)

                if cid == ID_SIMPLE_BLOCK and csize is not None:
                    extracted = _extract_raw_from_block(f, cdstart, cdend - cdstart, tracks_by_num)
                    if extracted is not None:
                        tnum, payload = extracted
                        decoders[tnum].feed_block(payload)
                        if decoders[tnum].is_full:
                            done = True
                elif cid == ID_BLOCK_GROUP:
                    f.seek(cdstart)
                    for bgid, bgdstart, bgsize, bgdend in _iter_children(f, cdend):
                        if bgid == ID_BLOCK and bgsize is not None:
                            extracted = _extract_raw_from_block(f, bgdstart, bgdend - bgdstart, tracks_by_num)
                            if extracted is not None:
                                tnum, payload = extracted
                                decoders[tnum].feed_block(payload)
                                if decoders[tnum].is_full:
                                    done = True
                if csize is None:
                    break
                f.seek(cdend)
            else:
                if size is not None:
                    f.seek(dend)

    for dec in decoders.values():
        dec.finalize()

    best_track = max(
        candidates,
        key=lambda t: (len(decoders[t.track_number].bitmaps), -candidates.index(t)),
    )
    best_bitmaps = decoders[best_track.track_number].bitmaps
    result.selected_track = best_track

    if not best_bitmaps:
        result.error = (
            f"PGS track #{best_track.track_number} ({best_track.language}) contained no decodable subtitle images."
        )
        return result

    lines, backend, err = ocr_pgs_bitmaps(best_bitmaps)
    result.lines = lines
    result.source = backend or "pgs-ocr"
    result.error = err
    return result
