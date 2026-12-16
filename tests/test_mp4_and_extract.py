"""Tests for multi-format media extraction: MKV/EBML, MP4/M4V/MOV ISO BMFF, sidecars, and PGS OCR."""

from __future__ import annotations

import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from typing import List, Optional, Tuple
from unittest import mock

from media_rename.ebml_mkv import (
    ID_BLOCK,
    ID_BLOCK_GROUP,
    ID_CLUSTER,
    ID_CODEC_ID,
    ID_CONTENT_COMP_ALGO,
    ID_CONTENT_COMPRESSION,
    ID_CONTENT_ENCODING,
    ID_CONTENT_ENCODINGS,
    ID_EBML,
    ID_FLAG_DEFAULT,
    ID_FLAG_FORCED,
    ID_LANGUAGE,
    ID_NAME,
    ID_SEEK,
    ID_SEEK_HEAD,
    ID_SEEK_ID,
    ID_SEEK_POSITION,
    ID_SEGMENT,
    ID_SEGMENT_INFO,
    ID_SIMPLE_BLOCK,
    ID_TITLE,
    ID_TRACK_ENTRY,
    ID_TRACK_NUMBER,
    ID_TRACK_TYPE,
    ID_TRACKS,
    TRACK_TYPE_SUBTITLE,
)
from media_rename.media_extract import extract_media_info
from media_rename.paths import discover_video_files


# --- Synthetic Matroska/EBML writer for test fixtures ---


def _encode_id(elem_id: int) -> bytes:
    out = bytearray()
    v = elem_id
    while v > 0:
        out.insert(0, v & 0xFF)
        v >>= 8
    return bytes(out)


def _encode_vint_size(size: Optional[int]) -> bytes:
    if size is None:
        return b"\x01\xff\xff\xff\xff\xff\xff\xff"
    if size < 0x7F:
        return bytes([0x80 | size])
    if size < 0x3FFF:
        return struct.pack(">H", 0x4000 | size)
    if size < 0x1FFFFF:
        val = 0x200000 | size
        return bytes([(val >> 16) & 0xFF, (val >> 8) & 0xFF, val & 0xFF])
    return struct.pack(">I", 0x10000000 | size)


def _ebml_elem(elem_id: int, payload: bytes, unknown_size: bool = False) -> bytes:
    return _encode_id(elem_id) + _encode_vint_size(None if unknown_size else len(payload)) + payload


def _ebml_uint(elem_id: int, value: int) -> bytes:
    raw = b"\x00" if value == 0 else value.to_bytes((value.bit_length() + 7) // 8, "big")
    return _ebml_elem(elem_id, raw)


def _ebml_str(elem_id: int, text: str) -> bytes:
    return _ebml_elem(elem_id, text.encode("utf-8"))


def make_track_entry(
    track_num: int,
    track_type: int,
    codec_id: str,
    lang: str = "eng",
    name: str = "",
    forced: bool = False,
    default: bool = True,
    zlib_compressed: bool = False,
) -> bytes:
    parts = [
        _ebml_uint(ID_TRACK_NUMBER, track_num),
        _ebml_uint(ID_TRACK_TYPE, track_type),
        _ebml_str(ID_CODEC_ID, codec_id),
        _ebml_str(ID_LANGUAGE, lang),
        _ebml_uint(ID_FLAG_DEFAULT, 1 if default else 0),
        _ebml_uint(ID_FLAG_FORCED, 1 if forced else 0),
    ]
    if name:
        parts.append(_ebml_str(ID_NAME, name))
    if zlib_compressed:
        comp = _ebml_elem(ID_CONTENT_COMPRESSION, _ebml_uint(ID_CONTENT_COMP_ALGO, 0))
        enc = _ebml_elem(ID_CONTENT_ENCODING, comp)
        parts.append(_ebml_elem(ID_CONTENT_ENCODINGS, enc))
    return _ebml_elem(ID_TRACK_ENTRY, b"".join(parts))


def make_simple_block(track_num: int, payload: bytes) -> bytes:
    header = bytes([0x80 | track_num, 0x00, 0x00, 0x00])
    return _ebml_elem(ID_SIMPLE_BLOCK, header + payload)


def make_block_group(track_num: int, payload: bytes) -> bytes:
    header = bytes([0x80 | track_num, 0x00, 0x00, 0x00])
    blk = _ebml_elem(ID_BLOCK, header + payload)
    return _ebml_elem(ID_BLOCK_GROUP, blk)


def build_synthetic_mkv(
    path: Path,
    tracks: List[bytes],
    blocks: List[bytes],
    unknown_cluster_size: bool = False,
    tracks_at_end: bool = False,
    segment_title: str = "",
) -> None:
    ebml_hdr = _ebml_elem(ID_EBML, b"\x42\x86\x81\x01")
    info_elem = _ebml_elem(ID_SEGMENT_INFO, _ebml_str(ID_TITLE, segment_title)) if segment_title else b""
    tracks_elem = _ebml_elem(ID_TRACKS, b"".join(tracks))
    cluster_elem = _ebml_elem(ID_CLUSTER, b"".join(blocks), unknown_size=unknown_cluster_size)

    if tracks_at_end:
        dummy_seek = _ebml_elem(
            ID_SEEK,
            _ebml_elem(ID_SEEK_ID, _encode_id(ID_TRACKS))
            + _ebml_elem(ID_SEEK_POSITION, struct.pack(">I", 0)),
        )
        dummy_sh = _ebml_elem(ID_SEEK_HEAD, dummy_seek)
        tracks_rel_pos = len(dummy_sh) + len(info_elem) + len(cluster_elem)
        real_seek = _ebml_elem(
            ID_SEEK,
            _ebml_elem(ID_SEEK_ID, _encode_id(ID_TRACKS))
            + _ebml_elem(ID_SEEK_POSITION, struct.pack(">I", tracks_rel_pos)),
        )
        real_sh = _ebml_elem(ID_SEEK_HEAD, real_seek)
        seg_body = real_sh + info_elem + cluster_elem + tracks_elem
    else:
        seg_body = info_elem + tracks_elem + cluster_elem

    segment = _ebml_elem(ID_SEGMENT, seg_body, unknown_size=unknown_cluster_size)
    path.write_bytes(ebml_hdr + segment)


# --- Synthetic MP4/M4V ISO BMFF writer for test fixtures ---


def _mp4_box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), box_type) + payload


def _encode_iso_lang(lang3: str) -> int:
    a, b, c = (ord(ch) - 0x60 for ch in lang3.lower()[:3])
    return ((a & 0x1F) << 10) | ((b & 0x1F) << 5) | (c & 0x1F)


def build_synthetic_mp4(
    path: Path,
    subtitle_cues: List[str],
    lang: str = "eng",
    title: str = "",
    year: Optional[int] = None,
    show_name: str = "",
    season: Optional[int] = None,
    episode: Optional[int] = None,
) -> None:
    """Create a minimal valid MP4/M4V file with mdat (tx3g samples) and moov (trak + iTunes ilst)."""
    ftyp = _mp4_box(b"ftyp", b"isom\x00\x00\x02\x00isommp42")

    # Build tx3g sample bytes inside mdat after a dummy video chunk
    dummy_video = b"\x00" * 1024
    sample_blobs: List[bytes] = []
    for cue in subtitle_cues:
        enc = cue.encode("utf-8")
        sample_blobs.append(struct.pack(">H", len(enc)) + enc)

    mdat_header_offset = len(ftyp)
    mdat_payload_start = mdat_header_offset + 8
    first_sub_offset = mdat_payload_start + len(dummy_video)
    mdat = _mp4_box(b"mdat", dummy_video + b"".join(sample_blobs))

    # Build subtitle trak
    tkhd = _mp4_box(b"tkhd", b"\x00" * 12 + struct.pack(">I", 2) + b"\x00" * 16)
    mdhd = _mp4_box(b"mdhd", b"\x00" * 20 + struct.pack(">HH", _encode_iso_lang(lang), 0))
    hdlr = _mp4_box(b"hdlr", b"\x00" * 8 + b"sbtl" + b"\x00" * 12 + b"English\x00")
    stsd_entry = _mp4_box(b"tx3g", b"\x00" * 8)
    stsd = _mp4_box(b"stsd", struct.pack(">II", 0, 1) + stsd_entry)
    stsz = _mp4_box(
        b"stsz",
        struct.pack(">III", 0, 0, len(sample_blobs))
        + b"".join(struct.pack(">I", len(s)) for s in sample_blobs),
    )
    stsc = _mp4_box(b"stsc", struct.pack(">IIIII", 0, 1, 1, len(sample_blobs), 1))
    stco = _mp4_box(b"stco", struct.pack(">III", 0, 1, first_sub_offset))
    stbl = _mp4_box(b"stbl", stsd + stsz + stsc + stco)
    minf = _mp4_box(b"minf", stbl)
    mdia = _mp4_box(b"mdia", mdhd + hdlr + minf)
    trak = _mp4_box(b"trak", tkhd + mdia)

    # Build optional iTunes metadata atoms inside moov -> udta -> meta -> ilst
    ilst_atoms: List[bytes] = []
    if title:
        ilst_atoms.append(_mp4_box(b"\xa9nam", _mp4_box(b"data", struct.pack(">II", 1, 0) + title.encode("utf-8"))))
    if show_name:
        ilst_atoms.append(_mp4_box(b"tvsh", _mp4_box(b"data", struct.pack(">II", 1, 0) + show_name.encode("utf-8"))))
    if year is not None:
        ilst_atoms.append(_mp4_box(b"\xa9day", _mp4_box(b"data", struct.pack(">II", 1, 0) + str(year).encode("utf-8"))))
    if season is not None:
        ilst_atoms.append(_mp4_box(b"tvsn", _mp4_box(b"data", struct.pack(">II", 21, 0) + struct.pack(">I", season))))
    if episode is not None:
        ilst_atoms.append(_mp4_box(b"tves", _mp4_box(b"data", struct.pack(">II", 21, 0) + struct.pack(">I", episode))))

    moov_children = trak
    if ilst_atoms:
        ilst = _mp4_box(b"ilst", b"".join(ilst_atoms))
        meta = _mp4_box(b"meta", b"\x00\x00\x00\x00" + ilst)
        udta = _mp4_box(b"udta", meta)
        moov_children += udta

    moov = _mp4_box(b"moov", moov_children)
    path.write_bytes(ftyp + mdat + moov)


class TestMultiFormatExtraction(unittest.TestCase):
    def test_discovers_all_supported_video_formats(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for fname in ("a.mkv", "b.mp4", "c.M4V", "d.avi", "e.mov", "f.ts", "notes.txt", "._hidden.mkv"):
                (root / fname).write_bytes(b"data")
            found = [p.name for p in discover_video_files(root)]
            self.assertEqual(found, ["a.mkv", "b.mp4", "c.M4V", "d.avi", "e.mov", "f.ts"])

    def test_mp4_tx3g_subtitle_and_itunes_metadata_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mp4 = Path(td) / "unlabeled_clip.mp4"
            build_synthetic_mp4(
                mp4,
                subtitle_cues=[
                    "Welcome to the lunar research observatory.",
                    "The orbital relay signal is finally clear.",
                ],
                lang="eng",
                title="Lunar Observatory",
                year=2022,
            )
            res = extract_media_info(mp4, preferred_lang="eng")
            self.assertIsNone(res.error)
            self.assertEqual(res.container, "mp4")
            self.assertEqual(res.source, "mp4-tx3g")
            self.assertEqual(len(res.lines), 2)
            self.assertIn("lunar research observatory", res.lines[0].lower())
            self.assertEqual(res.container_metadata.title, "Lunar Observatory")
            self.assertEqual(res.container_metadata.year, 2022)

    def test_avi_uses_companion_sidecar_subtitle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            avi = Path(td) / "disc1_track02.avi"
            avi.write_bytes(b"RIFF\x00\x00\x00\x00AVI ")
            srt = Path(td) / "disc1_track02.en.srt"
            srt.write_text(
                "1\n00:00:01,000 --> 00:00:03,000\nAll systems ready for orbital insertion.\n",
                encoding="utf-8",
            )
            res = extract_media_info(avi, preferred_lang="eng")
            self.assertIsNone(res.error)
            self.assertEqual(res.container, "avi")
            self.assertIn("sidecar:", res.source)
            self.assertEqual(res.lines, ["All systems ready for orbital insertion."])

    def test_mkv_extracts_full_zlib_english_over_forced_and_reads_segment_title(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mkv = Path(td) / "rip_01.mkv"
            tracks = [
                make_track_entry(1, 1, "V_MPEG4/ISO/AVC", lang="und"),
                make_track_entry(2, TRACK_TYPE_SUBTITLE, "S_TEXT/UTF8", lang="eng", name="Forced", forced=True),
                make_track_entry(
                    3,
                    TRACK_TYPE_SUBTITLE,
                    "S_TEXT/UTF8",
                    lang="eng",
                    name="English Full",
                    forced=False,
                    zlib_compressed=True,
                ),
            ]
            blocks = [
                make_simple_block(1, b"\x00" * 2048),
                make_simple_block(2, b"Foreign sign translation only"),
                make_simple_block(3, zlib.compress(b"<i>The beacon has been lit</i>\nacross the mountain ridge.")),
                make_block_group(3, zlib.compress(b"[thunder rumbles]\n- Prepare the expedition vessels.")),
            ]
            build_synthetic_mkv(
                mkv,
                tracks,
                blocks,
                unknown_cluster_size=True,
                tracks_at_end=False,
                segment_title="Mountain Expedition (2021)",
            )
            res = extract_media_info(mkv, preferred_lang="eng")
            self.assertIsNone(res.error)
            self.assertEqual(res.selected_track.track_number, 3)
            self.assertEqual(res.container_metadata.title, "Mountain Expedition (2021)")
            joined = " ".join(res.lines)
            self.assertIn("The beacon has been lit", joined)
            self.assertIn("Prepare the expedition vessels.", joined)
            self.assertNotIn("Foreign sign", joined)
            self.assertNotIn("thunder rumbles", joined)

    def test_mkv_tracks_at_end_via_seek_head_and_ass_cleaning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mkv = Path(td) / "ass_track.mkv"
            tracks = [
                make_track_entry(1, 1, "V_MPEG4/ISO/AVC", lang="und"),
                make_track_entry(2, TRACK_TYPE_SUBTITLE, "S_TEXT/ASS", lang="en"),
            ]
            ass_line = r"1,0,Default,,0,0,0,,{\i1}Departure confirmed.{\i0}\NSet course for Europa."
            blocks = [
                make_simple_block(1, b"\xAA" * 512),
                make_simple_block(2, ass_line.encode("utf-8")),
            ]
            build_synthetic_mkv(mkv, tracks, blocks, tracks_at_end=True)

            res = extract_media_info(mkv)
            self.assertIsNone(res.error)
            self.assertEqual(res.lines, ["Departure confirmed.", "Set course for Europa."])

    def test_pgs_rle_decode_and_platform_dispatch(self) -> None:
        from media_rename import pgs_ocr

        # Simple 20x12 white-on-transparent RLE test for PgsStreamDecoder + PNG encoding
        width, height = 40, 16
        rle = bytearray()
        for y in range(height):
            if 4 <= y <= 11:
                rle.extend([0x00, 6, 0x00, 0x80 | 28, 2, 0x00, 6, 0x00, 0x00])
            else:
                rle.extend([0x00, width, 0x00, 0x00])

        pds_data = bytes([0, 0, 0, 16, 128, 128, 0, 2, 235, 128, 128, 255])
        pds_seg = struct.pack(">BH", 0x14, len(pds_data)) + pds_data
        ods_body = struct.pack(">HBB", 1, 0, 0xC0)
        obj_len = 4 + len(rle)
        ods_body += bytes([(obj_len >> 16) & 0xFF, (obj_len >> 8) & 0xFF, obj_len & 0xFF])
        ods_body += struct.pack(">HH", width, height) + bytes(rle)
        ods_seg = struct.pack(">BH", 0x15, len(ods_body)) + ods_body
        end_seg = struct.pack(">BH", 0x80, 0)

        dec = pgs_ocr.PgsStreamDecoder(max_bitmaps=5)
        dec.feed_block(pds_seg + ods_seg + end_seg)
        dec.finalize()
        self.assertEqual(len(dec.bitmaps), 1)
        strips = pgs_ocr.stitch_bitmaps_to_png_strips(dec.bitmaps)
        self.assertEqual(len(strips), 1)
        self.assertTrue(strips[0].startswith(b"\x89PNG\r\n\x1a\n"))

        # Platform dispatch checks (Windows -> WinRT -> Tesseract; Linux -> Tesseract)
        sample_bmp = pgs_ocr.GrayscaleBitmap(width=20, height=20, pixels=bytes([255] * 400))
        with mock.patch.object(pgs_ocr.sys, "platform", "win32"):
            self.assertIsNone(pgs_ocr.ensure_macos_ocr_binary())
            with mock.patch.object(
                pgs_ocr, "_run_windows_winrt_ocr", return_value=(["Signal acquired"], None)
            ):
                lines, backend, err = pgs_ocr.ocr_pgs_bitmaps([sample_bmp])
                self.assertEqual(lines, ["Signal acquired"])
                self.assertEqual(backend, "pgs-windows-ocr")
                self.assertIsNone(err)

        with mock.patch.object(pgs_ocr.sys, "platform", "linux"):
            self.assertIsNone(pgs_ocr.ensure_macos_ocr_binary())
            with mock.patch.object(
                pgs_ocr, "_run_tesseract_ocr", return_value=(["All hands on deck"], None)
            ):
                lines, backend, err = pgs_ocr.ocr_pgs_bitmaps([sample_bmp])
                self.assertEqual(lines, ["All hands on deck"])
                self.assertEqual(backend, "pgs-tesseract")
                self.assertIsNone(err)


if __name__ == "__main__":
    unittest.main()
