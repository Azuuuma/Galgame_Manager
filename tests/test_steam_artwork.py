"""Tests for 3-tier Steam custom artwork fetching, local logo/PE icon extraction, and grid writing."""

from __future__ import annotations

import io
import json
import os
import struct
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from galgame_manager.core.metadata import TitleMatch, query_vndb_titles
from galgame_manager.core.steam import (
    loads_binary_vdf,
    register_non_steam_shortcut,
    unregister_non_steam_shortcut,
    update_steam_shortcut_fields,
)
from galgame_manager.core.steam_artwork import (
    ArtworkAsset,
    SteamArtworkBundle,
    bmp_bytes_to_png,
    detect_image_info,
    encode_rgba_png,
    extract_exe_best_icon_png,
    extract_ico_best_png,
    fetch_steam_artwork,
    find_local_game_icon,
    find_local_game_logo,
    get_steamgriddb_api_key,
    install_steam_grid_artwork,
    lookup_steam_appid_from_vndb,
    search_steam_store_appid,
    set_steamgriddb_api_key,
    update_managed_game_steam_artwork,
)
from galgame_manager.i18n import load_language, set_language


class _FakeHttpResponse:
    def __init__(self, body: bytes) -> None:
        self._buf = io.BytesIO(body)

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def _make_png(width: int, height: int, rgba: tuple[int, int, int, int] = (20, 120, 220, 255)) -> bytes:
    row = bytes(rgba) * width
    return encode_rgba_png(width, height, [row] * height)


def _make_jpeg_stub(width: int, height: int) -> bytes:
    # Minimal valid SOI + SOF0 + EOI byte sequence sufficient for detect_image_info.
    sof0_payload = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    return b"\xff\xd8\xff\xc0" + struct.pack(">H", len(sof0_payload) + 2) + sof0_payload + b"\xff\xd9"


def _make_dib_icon_payload(width: int, height: int, *, bpp: int = 32) -> bytes:
    hdr = struct.pack("<IiiHHIIiiII", 40, width, height * 2, 1, bpp, 0, 0, 0, 0, 0, 0)
    xor_stride = ((width * bpp + 31) // 32) * 4
    and_stride = ((width + 31) // 32) * 4
    xor_rows = bytearray()
    for _ in range(height):
        row = bytearray(xor_stride)
        for x in range(width):
            if bpp == 32:
                row[x * 4 : x * 4 + 4] = bytes((200, 100, 50, 255))
            elif bpp == 24:
                row[x * 3 : x * 3 + 3] = bytes((200, 100, 50))
        xor_rows.extend(row)
    and_rows = bytes(and_stride * height)
    return hdr + bytes(xor_rows) + and_rows


def _make_bmp_bytes(width: int, height: int) -> bytes:
    row_stride = ((width * 24 + 31) // 32) * 4
    pixels = bytearray()
    for _ in range(height):
        row = bytearray(row_stride)
        for x in range(width):
            row[x * 3 : x * 3 + 3] = bytes((30, 180, 90))
        pixels.extend(row)
    dib = struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, len(pixels), 0, 0, 0, 0)
    file_hdr = struct.pack("<2sIHHI", b"BM", 14 + len(dib) + len(pixels), 0, 0, 14 + len(dib))
    return file_hdr + dib + bytes(pixels)


def _make_ico_bytes(frames: list[tuple[int, int, int, bytes]]) -> bytes:
    # frames: [(w, h, bpp, payload), ...]
    header = struct.pack("<HHH", 0, 1, len(frames))
    dir_size = 6 + 16 * len(frames)
    offset = dir_size
    entries = bytearray()
    blobs = bytearray()
    for w, h, bpp, payload in frames:
        wb = 0 if w >= 256 else w
        hb = 0 if h >= 256 else h
        entries.extend(struct.pack("<BBBBHHII", wb, hb, 0, 0, 1, bpp, len(payload), offset))
        blobs.extend(payload)
        offset += len(payload)
    return header + bytes(entries) + bytes(blobs)


def _build_synthetic_pe_with_icons(icons: list[tuple[int, int, int, bytes]]) -> bytes:
    """Build a minimal valid PE32 binary whose `.rsrc` section holds RT_GROUP_ICON + RT_ICON."""
    rsrc_va = 0x2000
    rsrc_file_off = 0x200

    # Assemble resource directory tree:
    # Root dir (2 types: RT_ICON=3, RT_GROUP_ICON=14)
    #   RT_ICON dir (len(icons) IDs: 1..N) -> lang dir (1 entry) -> data entry
    #   RT_GROUP_ICON dir (1 ID: 1) -> lang dir (1 entry) -> data entry
    n = len(icons)
    grp_blob = bytearray(struct.pack("<HHH", 0, 1, n))
    for idx, (w, h, bpp, payload) in enumerate(icons, start=1):
        wb = 0 if w >= 256 else w
        hb = 0 if h >= 256 else h
        grp_blob.extend(struct.pack("<BBBBHHIH", wb, hb, 0, 0, 1, bpp, len(payload), idx))

    def _dir_hdr(num_id: int) -> bytes:
        return struct.pack("<IIHHHH", 0, 0, 0, 0, 0, num_id)

    # Calculate deterministic offsets inside .rsrc
    off = 16 + 2 * 8  # 2 type entries
    rt_icon_dir_off = off
    off += 16 + n * 8
    rt_group_dir_off = off
    off += 16 + 1 * 8

    icon_lang_offs: list[int] = []
    for _ in range(n):
        icon_lang_offs.append(off)
        off += 16 + 8
    group_lang_off = off
    off += 16 + 8

    icon_data_entry_offs: list[int] = []
    for _ in range(n):
        icon_data_entry_offs.append(off)
        off += 16
    group_data_entry_off = off
    off += 16

    icon_payload_offs: list[int] = []
    for _w, _h, _bpp, payload in icons:
        icon_payload_offs.append(off)
        off += len(payload)
    group_payload_off = off
    off += len(grp_blob)

    rsrc = bytearray()
    # Root directory
    rsrc.extend(_dir_hdr(2))
    rsrc.extend(struct.pack("<II", 3, 0x80000000 | rt_icon_dir_off))
    rsrc.extend(struct.pack("<II", 14, 0x80000000 | rt_group_dir_off))
    assert len(rsrc) == rt_icon_dir_off

    # RT_ICON directory
    rsrc.extend(_dir_hdr(n))
    for idx in range(n):
        rsrc.extend(struct.pack("<II", idx + 1, 0x80000000 | icon_lang_offs[idx]))
    assert len(rsrc) == rt_group_dir_off

    # RT_GROUP_ICON directory
    rsrc.extend(_dir_hdr(1))
    rsrc.extend(struct.pack("<II", 1, 0x80000000 | group_lang_off))

    # Language directories
    for idx in range(n):
        assert len(rsrc) == icon_lang_offs[idx]
        rsrc.extend(_dir_hdr(1))
        rsrc.extend(struct.pack("<II", 0x0411, icon_data_entry_offs[idx]))
    assert len(rsrc) == group_lang_off
    rsrc.extend(_dir_hdr(1))
    rsrc.extend(struct.pack("<II", 0x0411, group_data_entry_off))

    # Data entries
    for idx, (_w, _h, _bpp, payload) in enumerate(icons):
        assert len(rsrc) == icon_data_entry_offs[idx]
        rsrc.extend(struct.pack("<IIII", rsrc_va + icon_payload_offs[idx], len(payload), 0, 0))
    assert len(rsrc) == group_data_entry_off
    rsrc.extend(struct.pack("<IIII", rsrc_va + group_payload_off, len(grp_blob), 0, 0))

    # Raw payloads
    for idx, (_w, _h, _bpp, payload) in enumerate(icons):
        assert len(rsrc) == icon_payload_offs[idx]
        rsrc.extend(payload)
    assert len(rsrc) == group_payload_off
    rsrc.extend(grp_blob)

    # PE headers (DOS + PE signature + COFF + Optional PE32 + 1 section header)
    dos = bytearray(0x80)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, 0x80)

    opt_size = 224  # standard PE32 optional header with 16 data directories
    coff = b"PE\x00\x00" + struct.pack("<HHIIIHH", 0x14C, 1, 0, 0, 0, opt_size, 0x0102)
    opt = bytearray(opt_size)
    struct.pack_into("<H", opt, 0, 0x10B)  # PE32 magic
    struct.pack_into("<I", opt, 92, 16)  # NumberOfRvaAndSizes
    struct.pack_into("<II", opt, 96 + 2 * 8, rsrc_va, len(rsrc))  # Resource directory RVA & size

    sec_hdr = bytearray(40)
    sec_hdr[0:5] = b".rsrc"
    struct.pack_into("<IIII", sec_hdr, 8, len(rsrc), rsrc_va, len(rsrc), rsrc_file_off)

    headers = bytes(dos) + coff + bytes(opt) + bytes(sec_hdr)
    assert len(headers) <= rsrc_file_off
    return headers.ljust(rsrc_file_off, b"\x00") + bytes(rsrc)


class SteamArtworkTests(unittest.TestCase):
    def test_steamgriddb_key_settings_preserves_language(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_xdg = os.environ.get("XDG_DATA_HOME")
            old_env_key = os.environ.pop("STEAMGRIDDB_API_KEY", None)
            os.environ["XDG_DATA_HOME"] = td
            try:
                set_language("ja", persist=True)
                self.assertEqual(get_steamgriddb_api_key(), "")

                set_steamgriddb_api_key("  secret_key_123  ")
                self.assertEqual(get_steamgriddb_api_key(), "secret_key_123")
                # Language setting must remain intact
                self.assertEqual(load_language(), "ja")

                # Clearing key falls back to env var when set
                set_steamgriddb_api_key("")
                self.assertEqual(get_steamgriddb_api_key(), "")
                os.environ["STEAMGRIDDB_API_KEY"] = "env_key_999"
                self.assertEqual(get_steamgriddb_api_key(), "env_key_999")
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_xdg
                if old_env_key is None:
                    os.environ.pop("STEAMGRIDDB_API_KEY", None)
                else:
                    os.environ["STEAMGRIDDB_API_KEY"] = old_env_key
                set_language("zh", persist=False)

    def test_image_detection_bmp_ico_and_pe_exe_icon_extraction(self) -> None:
        png_256 = _make_png(256, 256)
        self.assertEqual(detect_image_info(png_256), ("png", 256, 256))

        jpg_hi = _make_jpeg_stub(3840, 1240)
        self.assertEqual(detect_image_info(jpg_hi), ("jpg", 3840, 1240))

        bmp = _make_bmp_bytes(120, 40)
        self.assertEqual(detect_image_info(bmp), ("bmp", 120, 40))
        conv_bmp = bmp_bytes_to_png(bmp)
        self.assertIsNotNone(conv_bmp)
        assert conv_bmp is not None
        self.assertEqual(detect_image_info(conv_bmp[0]), ("png", 120, 40))

        # ICO with 32x32 DIB and 256x256 embedded PNG must pick the highest-res 256x256 frame
        ico = _make_ico_bytes(
            [
                (32, 32, 32, _make_dib_icon_payload(32, 32, bpp=32)),
                (256, 256, 32, png_256),
            ]
        )
        best_ico = extract_ico_best_png(ico)
        self.assertIsNotNone(best_ico)
        assert best_ico is not None
        self.assertEqual((best_ico[1], best_ico[2]), (256, 256))
        self.assertEqual(detect_image_info(best_ico[0]), ("png", 256, 256))

        # ICO with only 24bpp DIB frame still converts cleanly to valid RGBA PNG
        ico_dib = _make_ico_bytes([(48, 48, 24, _make_dib_icon_payload(48, 48, bpp=24))])
        best_dib = extract_ico_best_png(ico_dib)
        self.assertIsNotNone(best_dib)
        assert best_dib is not None
        self.assertEqual((best_dib[1], best_dib[2]), (48, 48))

        # Synthetic PE32 executable with 32x32 DIB + 256x256 PNG icon extracts 256x256 PNG
        with tempfile.TemporaryDirectory() as td:
            exe = Path(td) / "game.exe"
            exe.write_bytes(
                _build_synthetic_pe_with_icons(
                    [
                        (32, 32, 32, _make_dib_icon_payload(32, 32, bpp=32)),
                        (256, 256, 32, png_256),
                    ]
                )
            )
            extracted = extract_exe_best_icon_png(exe)
            self.assertIsNotNone(extracted)
            assert extracted is not None
            self.assertEqual((extracted[1], extracted[2]), (256, 256))
            self.assertEqual(detect_image_info(extracted[0]), ("png", 256, 256))

    def test_local_logo_picks_highest_res_or_falls_back_to_exe_icon(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gdir = Path(td) / "MyVN"
            (gdir / "assets").mkdir(parents=True)
            exe = gdir / "myvn.exe"
            exe.write_bytes(_build_synthetic_pe_with_icons([(128, 128, 32, _make_png(128, 128))]))

            # Without explicit logo* image, falls back to the game's embedded .exe icon
            fallback_logo = find_local_game_logo(gdir, exe)
            self.assertIsNotNone(fallback_logo)
            assert fallback_logo is not None
            self.assertEqual((fallback_logo.width, fallback_logo.height), (128, 128))
            self.assertEqual(fallback_logo.ext, "png")

            # Add small logo.bmp, tiny junk logo, setup_logo.png (ignored), and high-res title_logo.png
            (gdir / "logo_small.bmp").write_bytes(_make_bmp_bytes(200, 80))
            (gdir / "tiny_logo.png").write_bytes(_make_png(16, 16))
            (gdir / "setup_logo.png").write_bytes(_make_png(1600, 900))
            (gdir / "assets" / "title_logo.png").write_bytes(_make_png(1200, 420))

            best_logo = find_local_game_logo(gdir, exe)
            self.assertIsNotNone(best_logo)
            assert best_logo is not None
            self.assertEqual((best_logo.width, best_logo.height), (1200, 420))
            self.assertEqual(best_logo.source, "local_logo")

            # Icon picker prefers the highest-res icon between .exe and .ico
            (gdir / "myvn.ico").write_bytes(_make_ico_bytes([(256, 256, 32, _make_png(256, 256))]))
            best_icon = find_local_game_icon(gdir, exe)
            self.assertIsNotNone(best_icon)
            assert best_icon is not None
            self.assertEqual((best_icon.width, best_icon.height), (256, 256))

    def test_tier1_steamgriddb_picks_highest_resolution_across_all_slots(self) -> None:
        img_map = {
            "https://cdn2.steamgriddb.com/grid/p_low.png": _make_png(600, 900),
            "https://cdn2.steamgriddb.com/grid/p_hi.png": _make_png(1200, 1800),
            "https://cdn2.steamgriddb.com/grid/w_low.jpg": _make_jpeg_stub(460, 215),
            "https://cdn2.steamgriddb.com/grid/w_hi.png": _make_png(1840, 860),
            "https://cdn2.steamgriddb.com/hero/h_low.jpg": _make_jpeg_stub(1920, 620),
            "https://cdn2.steamgriddb.com/hero/h_4k.png": _make_png(3840, 1240),
            "https://cdn2.steamgriddb.com/logo/l_low.png": _make_png(640, 240),
            "https://cdn2.steamgriddb.com/logo/l_hi.png": _make_png(1920, 720),
            "https://cdn2.steamgriddb.com/icon/i_hi.png": _make_png(512, 512),
        }

        def fake_opener(req, _timeout):
            url = req.full_url
            if url in img_map:
                return _FakeHttpResponse(img_map[url])
            if "api.vndb.org/kana/release" in url:
                return _FakeHttpResponse(
                    json.dumps(
                        {"results": [{"extlinks": [{"name": "steam", "id": "897220", "url": "https://store.steampowered.com/app/897220"}]}]}
                    ).encode("utf-8")
                )
            if "/games/steam/897220" in url:
                assert req.get_header("Authorization") == "Bearer test_sgdb_key"
                return _FakeHttpResponse(json.dumps({"success": True, "data": {"id": 5001, "name": "Summer Pockets"}}).encode("utf-8"))
            if "/grids/game/5001" in url:
                return _FakeHttpResponse(
                    json.dumps(
                        {
                            "success": True,
                            "data": [
                                {"url": "https://cdn2.steamgriddb.com/grid/p_low.png", "width": 600, "height": 900, "mime": "image/png", "score": 50},
                                {"url": "https://cdn2.steamgriddb.com/grid/p_hi.png", "width": 1200, "height": 1800, "mime": "image/png", "score": 10},
                                {"url": "https://cdn2.steamgriddb.com/grid/w_low.jpg", "width": 460, "height": 215, "mime": "image/jpeg", "score": 20},
                                {"url": "https://cdn2.steamgriddb.com/grid/w_hi.png", "width": 1840, "height": 860, "mime": "image/png", "score": 5},
                                {"url": "https://cdn2.steamgriddb.com/grid/ignored.webp", "width": 9999, "height": 9999, "mime": "image/webp", "score": 99},
                            ],
                        }
                    ).encode("utf-8")
                )
            if "/heroes/game/5001" in url:
                return _FakeHttpResponse(
                    json.dumps(
                        {
                            "success": True,
                            "data": [
                                {"url": "https://cdn2.steamgriddb.com/hero/h_low.jpg", "width": 1920, "height": 620, "mime": "image/jpeg", "score": 40},
                                {"url": "https://cdn2.steamgriddb.com/hero/h_4k.png", "width": 3840, "height": 1240, "mime": "image/png", "score": 5},
                            ],
                        }
                    ).encode("utf-8")
                )
            if "/logos/game/5001" in url:
                return _FakeHttpResponse(
                    json.dumps(
                        {
                            "success": True,
                            "data": [
                                {"url": "https://cdn2.steamgriddb.com/logo/l_low.png", "width": 640, "height": 240, "mime": "image/png", "score": 30},
                                {"url": "https://cdn2.steamgriddb.com/logo/l_hi.png", "width": 1920, "height": 720, "mime": "image/png", "score": 2},
                            ],
                        }
                    ).encode("utf-8")
                )
            if "/icons/game/5001" in url:
                return _FakeHttpResponse(
                    json.dumps(
                        {
                            "success": True,
                            "data": [
                                {"url": "https://cdn2.steamgriddb.com/icon/i_hi.png", "width": 512, "height": 512, "mime": "image/png", "score": 1},
                            ],
                        }
                    ).encode("utf-8")
                )
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

        match = TitleMatch(official_title="Summer Pockets", vndb_id="v20424", romanized="Summer Pockets")
        bundle = fetch_steam_artwork(
            "Summer Pockets",
            title_match=match,
            steamgriddb_api_key="test_sgdb_key",
            opener=fake_opener,
        )
        assert bundle.portrait and bundle.hero and bundle.logo and bundle.wide and bundle.icon
        self.assertEqual((bundle.portrait.width, bundle.portrait.height), (1200, 1800))
        self.assertEqual((bundle.wide.width, bundle.wide.height), (1840, 860))
        self.assertEqual((bundle.hero.width, bundle.hero.height), (3840, 1240))
        self.assertEqual((bundle.logo.width, bundle.logo.height), (1920, 720))
        self.assertEqual((bundle.icon.width, bundle.icon.height), (512, 512))

    def test_tier2_steam_cdn_prefers_2x_high_res_without_api_key(self) -> None:
        cdn_files = {
            "library_600x900_2x.jpg": _make_jpeg_stub(1200, 1800),
            "library_hero_2x.jpg": _make_jpeg_stub(3840, 1240),
            "logo_2x.png": _make_png(2560, 800),
            "header_2x.jpg": _make_jpeg_stub(920, 430),
        }

        def fake_opener(req, _timeout):
            url = req.full_url
            if "store.steampowered.com/api/storesearch/" in url:
                return _FakeHttpResponse(
                    json.dumps({"items": [{"id": 897220, "type": "app", "name": "Summer Pockets"}]}).encode("utf-8")
                )
            for fname, blob in cdn_files.items():
                if url.endswith(f"/897220/{fname}"):
                    return _FakeHttpResponse(blob)
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

        with tempfile.TemporaryDirectory() as td:
            gdir = Path(td) / "SummerPockets"
            gdir.mkdir()
            exe = gdir / "SiglusEngine.exe"
            exe.write_bytes(_build_synthetic_pe_with_icons([(256, 256, 32, _make_png(256, 256))]))

            self.assertEqual(search_steam_store_appid(["Summer Pockets"], opener=fake_opener), 897220)
            bundle = fetch_steam_artwork(
                "Summer Pockets",
                game_dir=gdir,
                exe_path=exe,
                title_match=TitleMatch(official_title="Summer Pockets", vndb_id=""),
                steamgriddb_api_key="",
                opener=fake_opener,
            )
            assert bundle.portrait and bundle.hero and bundle.logo and bundle.wide and bundle.icon
            self.assertEqual((bundle.portrait.width, bundle.portrait.height), (1200, 1800))
            self.assertEqual((bundle.hero.width, bundle.hero.height), (3840, 1240))
            self.assertEqual((bundle.logo.width, bundle.logo.height), (2560, 800))
            self.assertEqual((bundle.wide.width, bundle.wide.height), (920, 430))
            self.assertEqual((bundle.icon.width, bundle.icon.height), (256, 256))

    def test_tier3_vndb_cover_screenshots_and_local_logo_fallback(self) -> None:
        vndb_cover = _make_jpeg_stub(1400, 2000)
        shot_hd = _make_png(1920, 1080)
        shot_fhd = _make_png(2560, 1440)
        shot_nsfw = _make_png(4096, 2160)

        def fake_opener(req, _timeout):
            url = req.full_url
            if url == "https://t.vndb.org/cv/full.jpg":
                return _FakeHttpResponse(vndb_cover)
            if url == "https://t.vndb.org/sf/fhd.png":
                return _FakeHttpResponse(shot_fhd)
            if url == "https://t.vndb.org/sf/hd.png":
                return _FakeHttpResponse(shot_hd)
            if url == "https://t.vndb.org/sf/nsfw.png":
                return _FakeHttpResponse(shot_nsfw)
            if "api.vndb.org/kana/vn" in url:
                return _FakeHttpResponse(
                    json.dumps(
                        {
                            "results": [
                                {
                                    "id": "v99999",
                                    "title": "Exclusive VN",
                                    "olang": "ja",
                                    "image": {"url": "https://t.vndb.org/cv/full.jpg"},
                                    "screenshots": [
                                        {"url": "https://t.vndb.org/sf/hd.png", "dims": [1920, 1080], "sexual": 0.0, "violence": 0.0},
                                        {"url": "https://t.vndb.org/sf/nsfw.png", "dims": [4096, 2160], "sexual": 2.0, "violence": 0.0},
                                        {"url": "https://t.vndb.org/sf/fhd.png", "dims": [2560, 1440], "sexual": 0.0, "violence": 0.0},
                                    ],
                                }
                            ]
                        }
                    ).encode("utf-8")
                )
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

        with tempfile.TemporaryDirectory() as td:
            old_xdg = os.environ.get("XDG_DATA_HOME")
            os.environ["XDG_DATA_HOME"] = td
            try:
                # Verify query_vndb_titles parses screenshots cleanly
                matches = query_vndb_titles("Exclusive VN", opener=fake_opener)
                self.assertEqual(len(matches), 1)
                self.assertEqual(len(matches[0].screenshots), 3)
                self.assertEqual(lookup_steam_appid_from_vndb("v99999", opener=fake_opener), None)

                gdir = Path(td) / "ExclusiveVN"
                gdir.mkdir()
                exe = gdir / "start.exe"
                exe.write_bytes(_build_synthetic_pe_with_icons([(128, 128, 32, _make_png(128, 128))]))
                (gdir / "game_logo.png").write_bytes(_make_png(960, 320))

                bundle = fetch_steam_artwork(
                    "Exclusive VN",
                    game_dir=gdir,
                    exe_path=exe,
                    title_match=matches[0],
                    steamgriddb_api_key="",
                    opener=fake_opener,
                )
                assert bundle.portrait and bundle.hero and bundle.logo and bundle.wide and bundle.icon
                # Portrait uses original full-res VNDB cover
                self.assertEqual((bundle.portrait.width, bundle.portrait.height), (1400, 2000))
                # Hero & wide pick highest-res SAFE VNDB screenshots (skipping sexual=2.0)
                self.assertEqual((bundle.hero.width, bundle.hero.height), (2560, 1440))
                self.assertEqual((bundle.wide.width, bundle.wide.height), (1920, 1080))
                # Logo falls back to installed game folder's logo file
                self.assertEqual((bundle.logo.width, bundle.logo.height), (960, 320))
                self.assertEqual(bundle.logo.source, "local_logo")
                # Icon uses installed exe icon
                self.assertEqual((bundle.icon.width, bundle.icon.height), (128, 128))
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_xdg

    def test_install_steam_grid_replaces_stale_extensions_and_integrates_with_shortcut(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            steam_root = root / "Steam"
            grid_dir = steam_root / "userdata" / "123456" / "config" / "grid"
            grid_dir.mkdir(parents=True)
            (steam_root / "config").mkdir(parents=True)

            exe = root / "Game" / "vn.exe"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"MZ")

            bundle = SteamArtworkBundle(
                portrait=ArtworkAsset(_make_png(1200, 1800), "png", 1200, 1800, "test"),
                hero=ArtworkAsset(_make_jpeg_stub(3840, 1240), "jpg", 3840, 1240, "test"),
                logo=ArtworkAsset(_make_png(1280, 400), "png", 1280, 400, "test"),
                wide=ArtworkAsset(_make_jpeg_stub(920, 430), "jpg", 920, 430, "test"),
                icon=ArtworkAsset(_make_png(256, 256), "png", 256, 256, "test"),
            )

            # Seed stale conflicting extension for portrait
            appid, sc_path, _ = register_non_steam_shortcut(
                app_name="TestVN",
                exe_path=exe,
                proton_compat_name="GE-Proton10-4",
                steam_root=steam_root,
                user_id="123456",
            )
            stale_p = grid_dir / f"{appid}p.jpg"
            stale_p.write_bytes(b"OLD")

            written = install_steam_grid_artwork(appid, bundle, steam_root=steam_root, user_id="123456")
            self.assertEqual(set(written.keys()), {"portrait", "hero", "logo", "wide", "icon"})
            self.assertFalse(stale_p.exists())
            self.assertTrue((grid_dir / f"{appid}p.png").is_file())
            self.assertTrue((grid_dir / f"{appid}_hero.jpg").is_file())
            self.assertTrue((grid_dir / f"{appid}_logo.png").is_file())
            self.assertTrue((grid_dir / f"{appid}.jpg").is_file())
            self.assertTrue((grid_dir / f"{appid}_icon.png").is_file())

            # Passing icon_path registers it into shortcuts.vdf
            register_non_steam_shortcut(
                app_name="TestVN",
                exe_path=exe,
                proton_compat_name="GE-Proton10-4",
                steam_root=steam_root,
                user_id="123456",
                icon_path=written["icon"],
            )
            parsed = loads_binary_vdf(sc_path.read_bytes())
            self.assertEqual(parsed["shortcuts"]["0"]["icon"], str(written["icon"].resolve()))

            # Unregistering cleans up all 5 grid files cleanly
            removed, _ = unregister_non_steam_shortcut(appid=appid, steam_root=steam_root)
            self.assertEqual(removed, 1)
            self.assertEqual(list(grid_dir.iterdir()), [])

    def test_session_finalize_installs_steam_grid_and_shortcut_icon(self) -> None:
        from galgame_manager.core.models import ProtonTool, RunnerBackend
        from galgame_manager.core.proton import ProtonRunner
        from galgame_manager.core.session import import_existing_game
        from galgame_manager.core.library import GameLibrary

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            steam_root = root / "Steam"
            (steam_root / "userdata" / "777" / "config").mkdir(parents=True)
            (steam_root / "config").mkdir(parents=True)

            src_game = root / "Downloads" / "LocalVN"
            src_game.mkdir(parents=True)
            exe = src_game / "localvn.exe"
            exe.write_bytes(_build_synthetic_pe_with_icons([(256, 256, 32, _make_png(256, 256))]))
            (src_game / "title_logo.png").write_bytes(_make_png(800, 260))

            cached_cover = root / "cover.jpg"
            cached_cover.write_bytes(_make_jpeg_stub(1000, 1500))

            proton_dir = root / "proton"
            proton_dir.mkdir()
            proton_script = proton_dir / "proton"
            proton_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            proton_script.chmod(0o755)
            tool = ProtonTool("GE-Proton10-4", "GE-Proton10-4", proton_dir, proton_script)
            runner = ProtonRunner(steam_root=steam_root, backend=RunnerBackend.STEAM_PROTON)
            lib = GameLibrary(root / "library.json")

            # Offline-safe mock: network lookup returns nothing, Tier 3 local cover + folder logo + exe icon take over
            with (
                patch("galgame_manager.core.steam_artwork.lookup_steam_appid_from_vndb", return_value=None),
                patch("galgame_manager.core.steam_artwork.search_steam_store_appid", return_value=None),
                patch("galgame_manager.core.steam_artwork.detect_official_title", return_value=([], "")),
                patch("galgame_manager.core.steam_artwork.get_steamgriddb_api_key", return_value=""),
            ):
                rec = import_existing_game(
                    src_game,
                    exe,
                    display_name="LocalVN",
                    proton=tool,
                    add_to_steam=True,
                    steam_user_id="777",
                    steam_root=steam_root,
                    save_root=root / "Games",
                    library=lib,
                    runner=runner,
                    restart_steam=False,
                    install_jp_fonts=False,
                    cover_portrait_path=cached_cover,
                )

            assert rec.steam_appid is not None
            grid_dir = steam_root / "userdata" / "777" / "config" / "grid"
            self.assertTrue((grid_dir / f"{rec.steam_appid}p.jpg").is_file())
            self.assertTrue((grid_dir / f"{rec.steam_appid}_logo.png").is_file())
            self.assertTrue((grid_dir / f"{rec.steam_appid}_icon.png").is_file())
            self.assertTrue((grid_dir / f"{rec.steam_appid}_hero.jpg").is_file())
            self.assertTrue((grid_dir / f"{rec.steam_appid}.jpg").is_file())

            sc = loads_binary_vdf((steam_root / "userdata" / "777" / "config" / "shortcuts.vdf").read_bytes())
            self.assertEqual(
                sc["shortcuts"]["0"]["icon"],
                str((grid_dir / f"{rec.steam_appid}_icon.png").resolve()),
            )

    def test_manual_update_steam_artwork_for_existing_game_preserves_launch_options(self) -> None:
        from galgame_manager.core.models import ManagedGame

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            steam_root = root / "Steam"
            (steam_root / "userdata" / "4242" / "config").mkdir(parents=True)
            (steam_root / "config").mkdir(parents=True)

            game_dir = root / "Games" / "OldGame"
            game_dir.mkdir(parents=True)
            exe = game_dir / "oldgame.exe"
            exe.write_bytes(_build_synthetic_pe_with_icons([(256, 256, 32, _make_png(256, 256))]))
            (game_dir / "logo.png").write_bytes(_make_png(1000, 300))

            cover_file = root / "cached_cover.jpg"
            cover_file.write_bytes(_make_jpeg_stub(1200, 1800))

            # Pre-existing Non-Steam shortcut with custom Japanese LaunchOptions
            appid, sc_path, _ = register_non_steam_shortcut(
                app_name="OldGame",
                exe_path=exe,
                proton_compat_name="GE-Proton10-4",
                steam_root=steam_root,
                user_id="4242",
                japanese_locale=True,
            )
            orig_launch_opts = loads_binary_vdf(sc_path.read_bytes())["shortcuts"]["0"]["LaunchOptions"]
            self.assertIn("HOST_LC_ALL=ja_JP.UTF-8", orig_launch_opts)

            # Case 1: ManagedGame without steam_appid set -> still discovers existing Steam shortcut!
            old_rec = ManagedGame(
                game_id="oldgame",
                name="OldGame",
                compat_dir=str(steam_root / "steamapps" / "compatdata" / str(appid)),
                exe_path=str(exe),
                proton_compat_name="GE-Proton10-4",
                steam_appid=None,
                game_dir=str(game_dir),
                cover_portrait=str(cover_file),
            )

            events: list[str] = []

            def _fake_shutdown(timeout_seconds: float = 20.0) -> bool:
                events.append("shutdown")
                return True

            def _fake_relaunch(sr: Path | None = None) -> bool:
                events.append("relaunch")
                return True

            with (
                patch("galgame_manager.core.steam_artwork.lookup_steam_appid_from_vndb", return_value=None),
                patch("galgame_manager.core.steam_artwork.search_steam_store_appid", return_value=None),
                patch("galgame_manager.core.steam_artwork.detect_official_title", return_value=([], "")),
                patch("galgame_manager.core.steam_artwork.get_steamgriddb_api_key", return_value=""),
                patch("galgame_manager.core.steam_artwork.is_steam_running", return_value=True),
                patch("galgame_manager.core.steam_artwork.shutdown_steam", side_effect=_fake_shutdown),
                patch("galgame_manager.core.steam_artwork.relaunch_steam", side_effect=_fake_relaunch),
            ):
                res = update_managed_game_steam_artwork(old_rec, steam_root=steam_root, restart_steam=True)

            self.assertEqual(res.error, "")
            self.assertEqual(res.appid, appid)
            self.assertEqual(res.user_id, "4242")
            self.assertTrue(res.icon_updated)
            self.assertTrue(res.restarted_steam)
            self.assertEqual(events, ["shutdown", "relaunch"])
            self.assertEqual(set(res.written.keys()), {"portrait", "hero", "logo", "wide", "icon"})

            # Verify shortcuts.vdf updated ONLY icon and preserved custom LaunchOptions verbatim
            parsed = loads_binary_vdf(sc_path.read_bytes())
            entry = parsed["shortcuts"]["0"]
            self.assertEqual(entry["LaunchOptions"], orig_launch_opts)
            self.assertEqual(entry["icon"], str(res.written["icon"].resolve()))

            # Direct check on update_steam_shortcut_fields icon idempotency
            found_ic, exe_ch, icon_ch, opts_ch = update_steam_shortcut_fields(
                appid, icon_path=res.written["icon"], steam_root=steam_root, user_id="4242"
            )
            self.assertTrue(found_ic)
            self.assertFalse(exe_ch)
            self.assertFalse(icon_ch)
            self.assertFalse(opts_ch)

            # Case 2: Steam not running -> writes grid without starting Steam
            with (
                patch("galgame_manager.core.steam_artwork.lookup_steam_appid_from_vndb", return_value=None),
                patch("galgame_manager.core.steam_artwork.search_steam_store_appid", return_value=None),
                patch("galgame_manager.core.steam_artwork.detect_official_title", return_value=([], "")),
                patch("galgame_manager.core.steam_artwork.get_steamgriddb_api_key", return_value=""),
                patch("galgame_manager.core.steam_artwork.is_steam_running", return_value=False),
                patch("galgame_manager.core.steam_artwork.relaunch_steam") as mock_rl,
            ):
                res2 = update_managed_game_steam_artwork(old_rec, steam_root=steam_root, restart_steam=True)
                self.assertEqual(res2.error, "")
                self.assertFalse(res2.restarted_steam)
                mock_rl.assert_not_called()

            # Case 3: Game not present in Steam shortcuts at all -> returns clean error
            orphan_rec = ManagedGame(
                game_id="orphan",
                name="NeverAdded",
                compat_dir=str(root / "compat"),
                exe_path=str(root / "Other" / "other.exe"),
                proton_compat_name="GE-Proton10-4",
                steam_appid=None,
                game_dir=str(root / "Other"),
            )
            res3 = update_managed_game_steam_artwork(orphan_rec, steam_root=steam_root, restart_steam=False)
            self.assertIsNone(res3.appid)
            self.assertTrue(bool(res3.error))

    def test_switch_shortcut_exe_to_cn_patch_preserves_appid_and_handles_offline(self) -> None:
        from galgame_manager.core.models import ManagedGame
        from galgame_manager.core.session import collect_game_executables
        from galgame_manager.core.steam import dumps_binary_vdf, update_steam_shortcut_fields

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            steam_root = root / "Steam"
            (steam_root / "userdata" / "7777" / "config").mkdir(parents=True)
            (steam_root / "config").mkdir(parents=True)

            game_dir = root / "Games" / "SampleVN"
            game_dir.mkdir(parents=True)
            orig_exe = game_dir / "SampleVN.exe"
            orig_exe.write_bytes(b"MZ" + b"\x00" * 4096)
            cn_exe = game_dir / "SampleVN_CN.exe"
            cn_exe.write_bytes(_build_synthetic_pe_with_icons([(256, 256, 32, _make_png(256, 256))]))
            unins_exe = game_dir / "unins000.exe"
            unins_exe.write_bytes(b"MZ" + b"\x00" * 1024)

            compat_dir = steam_root / "steamapps" / "compatdata" / "0"
            appid, sc_path, _ = register_non_steam_shortcut(
                app_name="SampleVN",
                exe_path=orig_exe,
                proton_compat_name="GE-Proton10-4",
                steam_root=steam_root,
                user_id="7777",
                japanese_locale=True,
            )
            compat_dir = steam_root / "steamapps" / "compatdata" / str(appid)
            proton_game_dir = compat_dir / "pfx" / "drive_c" / "SampleVN"
            proton_game_dir.mkdir(parents=True)
            proton_only_exe = proton_game_dir / "ExtraLauncher.exe"
            proton_only_exe.write_bytes(b"MZ" + b"\x00" * 2048)

            # Simulate legacy shortcut missing explicit `appid` tag to verify appid preservation
            doc = loads_binary_vdf(sc_path.read_bytes())
            orig_launch_opts = doc["shortcuts"]["0"]["LaunchOptions"]
            doc["shortcuts"]["0"].pop("appid", None)
            sc_path.write_bytes(dumps_binary_vdf(doc))

            rec = ManagedGame(
                game_id="samplevn",
                name="SampleVN",
                compat_dir=str(compat_dir),
                exe_path=str(orig_exe),
                proton_compat_name="GE-Proton10-4",
                steam_appid=appid,
                game_dir=str(game_dir),
                old_install_rel="SampleVN",
            )

            # 1. collect_game_executables puts current first, boosts CN exe above uninstaller, and finds Proton exe
            candidates = collect_game_executables(rec)
            self.assertEqual(candidates[0].exe_path, orig_exe.resolve())
            self.assertEqual(candidates[0].source, "current")
            cand_paths = [c.exe_path for c in candidates]
            self.assertIn(cn_exe.resolve(), cand_paths)
            self.assertIn(proton_only_exe.resolve(), cand_paths)
            self.assertLess(cand_paths.index(cn_exe.resolve()), cand_paths.index(unins_exe.resolve()))
            proton_cand = next(c for c in candidates if c.exe_path == proton_only_exe.resolve())
            self.assertEqual(proton_cand.source, "proton_dir")

            # 2. Switch target EXE to CN.exe + update artwork + restart Steam while preserving AppID & LaunchOptions
            events: list[str] = []
            with (
                patch("galgame_manager.core.steam_artwork.lookup_steam_appid_from_vndb", return_value=None),
                patch("galgame_manager.core.steam_artwork.search_steam_store_appid", return_value=None),
                patch("galgame_manager.core.steam_artwork.detect_official_title", return_value=([], "")),
                patch("galgame_manager.core.steam_artwork.get_steamgriddb_api_key", return_value=""),
                patch("galgame_manager.core.steam_artwork.is_steam_running", return_value=True),
                patch("galgame_manager.core.steam_artwork.shutdown_steam", side_effect=lambda **_kw: events.append("stop") or True),
                patch("galgame_manager.core.steam_artwork.relaunch_steam", side_effect=lambda _sr=None: events.append("start") or True),
            ):
                res = update_managed_game_steam_artwork(
                    rec,
                    new_exe_path=cn_exe,
                    steam_root=steam_root,
                    restart_steam=True,
                )

            self.assertEqual(res.error, "")
            self.assertEqual(res.appid, appid)
            self.assertTrue(res.exe_updated)
            self.assertEqual(Path(res.exe_path), cn_exe.resolve())
            self.assertTrue(res.icon_updated)
            self.assertTrue(res.restarted_steam)
            self.assertEqual(events, ["stop", "start"])

            parsed = loads_binary_vdf(sc_path.read_bytes())
            entry = parsed["shortcuts"]["0"]
            self.assertEqual(entry["Exe"], f'"{cn_exe.resolve()}"')
            self.assertEqual(entry["StartDir"], f'"{cn_exe.resolve().parent}/"')
            self.assertEqual(entry["LaunchOptions"], orig_launch_opts)
            self.assertEqual(entry["appid"].value & 0xFFFFFFFF, appid)

            # 3. Switching EXE offline (0 artwork assets available) still succeeds and updates shortcuts.vdf
            cn_exe.unlink()
            plain_cn = game_dir / "Plain_CN.exe"
            plain_cn.write_bytes(b"NOT_A_PE")
            rec.exe_path = str(cn_exe.resolve())
            events.clear()
            with (
                patch("galgame_manager.core.steam_artwork.lookup_steam_appid_from_vndb", return_value=None),
                patch("galgame_manager.core.steam_artwork.search_steam_store_appid", return_value=None),
                patch("galgame_manager.core.steam_artwork.detect_official_title", return_value=([], "")),
                patch("galgame_manager.core.steam_artwork.get_steamgriddb_api_key", return_value=""),
                patch("galgame_manager.core.steam_artwork.is_steam_running", return_value=True),
                patch("galgame_manager.core.steam_artwork.shutdown_steam", side_effect=lambda **_kw: events.append("stop") or True),
                patch("galgame_manager.core.steam_artwork.relaunch_steam", side_effect=lambda _sr=None: events.append("start") or True),
            ):
                res_offline = update_managed_game_steam_artwork(
                    rec,
                    new_exe_path=plain_cn,
                    steam_root=steam_root,
                    restart_steam=True,
                )

            self.assertEqual(res_offline.error, "")
            self.assertTrue(res_offline.exe_updated)
            self.assertEqual(res_offline.written, {})
            self.assertTrue(res_offline.restarted_steam)
            self.assertEqual(events, ["stop", "start"])
            parsed2 = loads_binary_vdf(sc_path.read_bytes())
            self.assertEqual(parsed2["shortcuts"]["0"]["Exe"], f'"{plain_cn.resolve()}"')

            # 4. Non-existent EXE fails cleanly before touching Steam
            res_bad = update_managed_game_steam_artwork(
                rec,
                new_exe_path=game_dir / "missing.exe",
                steam_root=steam_root,
                restart_steam=False,
            )
            self.assertTrue(bool(res_bad.error))

            # 5. Direct idempotency check on update_steam_shortcut_fields
            found, exe_ch, icon_ch, opts_ch = update_steam_shortcut_fields(
                appid, exe_path=plain_cn, steam_root=steam_root, user_id="7777"
            )
            self.assertTrue(found)
            self.assertFalse(exe_ch)
            self.assertFalse(icon_ch)
            self.assertFalse(opts_ch)

    def test_launch_options_locale_cn_jp_toggle_and_preservation(self) -> None:
        from galgame_manager.core.models import ManagedGame
        from galgame_manager.core.steam import (
            apply_locale_to_launch_options,
            detect_launch_options_locale,
        )
        from galgame_manager.core.steam_artwork import read_game_steam_launch_locale

        # Unit checks on locale launch option builder & detector
        self.assertEqual(detect_launch_options_locale(""), "")
        cn_opts = apply_locale_to_launch_options("", "zh_CN.UTF-8")
        self.assertEqual(cn_opts, "HOST_LC_ALL=zh_CN.UTF-8 LANG=zh_CN.UTF-8 %command%")
        self.assertEqual(detect_launch_options_locale(cn_opts), "zh_CN.UTF-8")

        jp_opts = apply_locale_to_launch_options(cn_opts, "ja_JP.UTF-8")
        self.assertEqual(jp_opts, "HOST_LC_ALL=ja_JP.UTF-8 LANG=ja_JP.UTF-8 %command%")
        self.assertEqual(detect_launch_options_locale(jp_opts), "ja_JP.UTF-8")

        en_opts = apply_locale_to_launch_options(jp_opts, "en_US.UTF-8")
        self.assertEqual(en_opts, "HOST_LC_ALL=en_US.UTF-8 LANG=en_US.UTF-8 %command%")
        self.assertEqual(detect_launch_options_locale(en_opts), "en_US.UTF-8")
        self.assertEqual(apply_locale_to_launch_options(en_opts, ""), "")

        # Preserves complex wrapper / quoted paths / game args verbatim
        complex_orig = (
            'PROTON_USE_WINED3D=1 STEAM_COMPAT_DATA_PATH="/home/deck/My Games" '
            'HOST_LC_ALL=ja_JP.UTF-8 /opt/wrapper.sh -- %command% --windowed'
        )
        self.assertEqual(detect_launch_options_locale(complex_orig), "ja_JP.UTF-8")
        complex_cn = apply_locale_to_launch_options(complex_orig, "zh_CN.UTF-8")
        self.assertEqual(
            complex_cn,
            'HOST_LC_ALL=zh_CN.UTF-8 LANG=zh_CN.UTF-8 PROTON_USE_WINED3D=1 '
            'STEAM_COMPAT_DATA_PATH="/home/deck/My Games" /opt/wrapper.sh -- %command% --windowed',
        )
        complex_cleared = apply_locale_to_launch_options(complex_cn, "")
        self.assertEqual(
            complex_cleared,
            'PROTON_USE_WINED3D=1 STEAM_COMPAT_DATA_PATH="/home/deck/My Games" '
            '/opt/wrapper.sh -- %command% --windowed',
        )

        # Bare game flags without %command% stay after %command% when locale added, and restore cleanly
        flag_cn = apply_locale_to_launch_options("--windowed", "zh_CN.UTF-8")
        self.assertEqual(flag_cn, "HOST_LC_ALL=zh_CN.UTF-8 LANG=zh_CN.UTF-8 %command% --windowed")
        self.assertEqual(apply_locale_to_launch_options(flag_cn, ""), "--windowed")

        # End-to-end shortcut LaunchOptions update + readback (including offline without artwork)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            steam_root = root / "Steam"
            (steam_root / "userdata" / "8888" / "config").mkdir(parents=True)
            (steam_root / "config").mkdir(parents=True)

            game_dir = root / "Games" / "LocaleVN"
            game_dir.mkdir(parents=True)
            exe = game_dir / "LocaleVN.exe"
            exe.write_bytes(b"NOT_A_PE")

            appid, sc_path, _ = register_non_steam_shortcut(
                app_name="LocaleVN",
                exe_path=exe,
                proton_compat_name="GE-Proton10-4",
                steam_root=steam_root,
                user_id="8888",
                use_wined3d=True,
                japanese_locale=False,
            )
            rec = ManagedGame(
                game_id="localevn",
                name="LocaleVN",
                compat_dir=str(steam_root / "steamapps" / "compatdata" / str(appid)),
                exe_path=str(exe),
                proton_compat_name="GE-Proton10-4",
                steam_appid=appid,
                game_dir=str(game_dir),
            )
            self.assertEqual(read_game_steam_launch_locale(rec, steam_root=steam_root), "")

            events: list[str] = []
            with (
                patch("galgame_manager.core.steam_artwork.lookup_steam_appid_from_vndb", return_value=None),
                patch("galgame_manager.core.steam_artwork.search_steam_store_appid", return_value=None),
                patch("galgame_manager.core.steam_artwork.detect_official_title", return_value=([], "")),
                patch("galgame_manager.core.steam_artwork.get_steamgriddb_api_key", return_value=""),
                patch("galgame_manager.core.steam_artwork.is_steam_running", return_value=True),
                patch("galgame_manager.core.steam_artwork.shutdown_steam", side_effect=lambda **_kw: events.append("stop") or True),
                patch("galgame_manager.core.steam_artwork.relaunch_steam", side_effect=lambda _sr=None: events.append("start") or True),
            ):
                res_cn = update_managed_game_steam_artwork(
                    rec,
                    new_exe_path=exe,
                    launch_locale="zh_CN.UTF-8",
                    steam_root=steam_root,
                    restart_steam=True,
                )

            self.assertEqual(res_cn.error, "")
            self.assertTrue(res_cn.launch_options_updated)
            self.assertEqual(res_cn.launch_locale, "zh_CN.UTF-8")
            self.assertTrue(res_cn.restarted_steam)
            self.assertEqual(events, ["stop", "start"])
            self.assertEqual(read_game_steam_launch_locale(rec, steam_root=steam_root), "zh_CN.UTF-8")
            saved_opts = loads_binary_vdf(sc_path.read_bytes())["shortcuts"]["0"]["LaunchOptions"]
            self.assertEqual(
                saved_opts,
                "HOST_LC_ALL=zh_CN.UTF-8 LANG=zh_CN.UTF-8 PROTON_USE_WINED3D=1 %command%",
            )

            # Switch CN -> JP and then clear
            with (
                patch("galgame_manager.core.steam_artwork.lookup_steam_appid_from_vndb", return_value=None),
                patch("galgame_manager.core.steam_artwork.search_steam_store_appid", return_value=None),
                patch("galgame_manager.core.steam_artwork.detect_official_title", return_value=([], "")),
                patch("galgame_manager.core.steam_artwork.get_steamgriddb_api_key", return_value=""),
                patch("galgame_manager.core.steam_artwork.is_steam_running", return_value=False),
            ):
                res_jp = update_managed_game_steam_artwork(
                    rec,
                    launch_locale="ja_JP.UTF-8",
                    steam_root=steam_root,
                    restart_steam=False,
                )
                self.assertEqual(res_jp.error, "")
                self.assertTrue(res_jp.launch_options_updated)
                self.assertEqual(read_game_steam_launch_locale(rec, steam_root=steam_root), "ja_JP.UTF-8")

                res_clr = update_managed_game_steam_artwork(
                    rec,
                    launch_locale="",
                    steam_root=steam_root,
                    restart_steam=False,
                )
                self.assertEqual(res_clr.error, "")
                self.assertTrue(res_clr.launch_options_updated)
                self.assertEqual(read_game_steam_launch_locale(rec, steam_root=steam_root), "")
                cleared_opts = loads_binary_vdf(sc_path.read_bytes())["shortcuts"]["0"]["LaunchOptions"]
                self.assertEqual(cleared_opts, "PROTON_USE_WINED3D=1 %command%")


if __name__ == "__main__":
    unittest.main()
