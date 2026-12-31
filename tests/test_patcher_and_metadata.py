"""Tests for official .exe patch analyzer/applier and VNDB/PE official title lookup."""

from __future__ import annotations

import io
import json
import os
import stat
import struct
import sys
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path

from galgame_manager.core.library import GameLibrary
from galgame_manager.core.metadata import (
    TitleLookupError,
    TitleMatch,
    build_title_query_candidates,
    clean_vndb_description,
    detect_official_title,
    extract_disc_folder_name,
    fetch_cover_image,
    localize_description,
    pick_cover_url,
    pick_official_title,
    read_pe_version_strings,
)
from galgame_manager.core.models import ManagedGame, ProtonTool, RunnerBackend
from galgame_manager.core.patcher import (
    _mirror_wow64_reg_sections,
    _parse_7z_slt,
    _pick_fallback_patch_root,
    _prepare_staging_reg_for_patch,
    _read_install_dir_from_reg,
    _repair_prefix_reg_paths,
    analyze_patch_exe,
    apply_patch_container,
    apply_patch_extract,
)
from galgame_manager.core.prefix import (
    PrefixSnapshot,
    decode_legacy_wine_escapes_in_reg,
    export_reg_diff,
    wine_value_to_standard_reg,
    write_utf16le_reg,
)
from galgame_manager.core.proton import ProtonRunner


def _make_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _build_minimal_pe_with_rsrc(rsrc_payload: bytes) -> bytes:
    """Build a tiny valid PE image with a single `.rsrc` section."""
    dos = bytearray(0x80)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, 0x80)

    pe_hdr = bytearray(24)
    pe_hdr[0:4] = b"PE\x00\x00"
    struct.pack_into("<H", pe_hdr, 4, 0x014C)  # x86
    struct.pack_into("<H", pe_hdr, 6, 1)       # 1 section
    struct.pack_into("<H", pe_hdr, 20, 0xE0)   # PE32 optional header size
    opt_hdr = bytearray(0xE0)
    struct.pack_into("<H", opt_hdr, 0, 0x010B)

    raw_ptr = 0x200
    sec = bytearray(40)
    sec[0:5] = b".rsrc"
    struct.pack_into("<I", sec, 16, len(rsrc_payload))
    struct.pack_into("<I", sec, 20, raw_ptr)

    headers = bytes(dos) + bytes(pe_hdr) + bytes(opt_hdr) + bytes(sec)
    assert len(headers) <= raw_ptr
    return headers.ljust(raw_ptr, b"\x00") + rsrc_payload


class _FakeHttpResponse:
    def __init__(self, payload: dict) -> None:
        self._buf = io.BytesIO(json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *args) -> None:
        self._buf.close()


class PatcherAndMetadataTests(unittest.TestCase):
    def test_zip_sfx_analyze_and_extract_strips_wrapper_and_blocks_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_cache = os.environ.get("XDG_CACHE_HOME")
            os.environ["XDG_CACHE_HOME"] = str(root / "cache")
            try:
                game_dir = root / "Documents" / "Galgame" / "ab_1st"
                game_dir.mkdir(parents=True)
                (game_dir / "Scene.pck").write_bytes(b"ORIG_SCENE")
                (game_dir / "SiglusEngine.exe").write_bytes(b"ORIG_EXE")

                compat_dir = root / "Steam" / "steamapps" / "compatdata" / "3000000000"
                proton_dir = compat_dir / "pfx" / "drive_c" / "Key" / "ab_1st"
                proton_dir.mkdir(parents=True)
                (proton_dir / "Scene.pck").write_bytes(b"OLD_SCENE")
                (proton_dir / "SiglusEngine.exe").write_bytes(b"OLD_EXE")

                # Build a ZIP SFX .exe (MZ stub prepended before ZIP data)
                zip_buf = io.BytesIO()
                with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    zf.writestr("Update_1.01/SCENE.PCK", b"NEW_SCENE_DATA")
                    zf.writestr("Update_1.01/sub/NewVoice.bin", b"VOICE_DATA")
                    zf.writestr("Update_1.01/../../escaped.txt", b"SHOULD_NOT_WRITE")
                sfx_exe = root / "ab_patch_101.exe"
                sfx_exe.write_bytes(b"MZ" + b"\x90" * 128 + zip_buf.getvalue())

                game = ManagedGame(
                    game_id="ab_1st",
                    name="ab 1st",
                    compat_dir=str(compat_dir),
                    exe_path=str(game_dir / "SiglusEngine.exe"),
                    proton_compat_name="GE-Proton10-34",
                    steam_appid=3000000000,
                    game_dir=str(game_dir),
                    old_install_rel="Key/ab_1st",
                )
                analysis = analyze_patch_exe(sfx_exe, game)
                self.assertTrue(analysis.can_direct_extract)
                self.assertEqual(analysis.recommended_mode, "extract")
                self.assertEqual(analysis.strip_prefix, "Update_1.01/")
                self.assertIn("SCENE.PCK", analysis.archive_files)
                self.assertIn("sub/NewVoice.bin", analysis.archive_files)
                self.assertEqual(len(analysis.existing_matches), 1)
                self.assertEqual(len(analysis.new_files), 1)

                # Test extraction using zipfile -> updates proton_dir and syncs patched files to game_dir
                analysis.extract_tool = "zipfile"
                res = apply_patch_extract(sfx_exe, proton_dir, analysis, game=game)
                self.assertEqual(res.overwritten, ["Scene.pck"])
                self.assertEqual(res.added, ["sub/NewVoice.bin"])
                self.assertEqual((proton_dir / "Scene.pck").read_bytes(), b"NEW_SCENE_DATA")
                self.assertEqual((proton_dir / "sub" / "NewVoice.bin").read_bytes(), b"VOICE_DATA")
                self.assertEqual((proton_dir / "SiglusEngine.exe").read_bytes(), b"OLD_EXE")
                self.assertFalse((compat_dir / "pfx" / "drive_c" / "escaped.txt").exists())
                # Patched files are also synced back to original game folder
                self.assertEqual((game_dir / "Scene.pck").read_bytes(), b"NEW_SCENE_DATA")
                self.assertEqual((game_dir / "sub" / "NewVoice.bin").read_bytes(), b"VOICE_DATA")
                self.assertEqual((game_dir / "SiglusEngine.exe").read_bytes(), b"ORIG_EXE")

                patches_cache = root / "cache" / "Galgame_Manager" / "patches"
                self.assertEqual(list(patches_cache.glob("extract_*")), [])
            finally:
                if old_cache is None:
                    os.environ.pop("XDG_CACHE_HOME", None)
                else:
                    os.environ["XDG_CACHE_HOME"] = old_cache

    def test_parse_7z_slt_ignores_raw_pe_sections(self) -> None:
        pe_out = (
            "Path = updater.exe\n"
            "Type = PE\n"
            "Physical Size = 102400\n\n"
            "----------\n"
            "Path = .text\n"
            "Folder = -\n\n"
            "Path = .rsrc\n"
            "Folder = -\n"
        )
        self.assertIsNone(_parse_7z_slt(pe_out, "updater.exe"))

    def test_analyze_installshield_and_apply_container_updates_proton_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_data = os.environ.get("XDG_DATA_HOME")
            old_cache = os.environ.get("XDG_CACHE_HOME")
            os.environ["XDG_DATA_HOME"] = str(root / "data")
            os.environ["XDG_CACHE_HOME"] = str(root / "cache")
            try:
                game_dir = root / "Documents" / "Galgame" / "wa2"
                game_dir.mkdir(parents=True)
                (game_dir / "WA2.exe").write_bytes(b"ORIGINAL_UNTOUCHED_EXE")
                (game_dir / "Untouched.dat").write_bytes(b"ORIGINAL_UNTOUCHED_DAT")

                compat_dir = root / "Steam" / "steamapps" / "compatdata" / "3000000001"
                proton_game_dir = compat_dir / "pfx" / "drive_c" / "LEAF" / "WHITE ALBUM2"
                proton_game_dir.mkdir(parents=True)
                (proton_game_dir / "WA2.exe").write_bytes(b"OLD_PROTON_WA2_EXE")
                (proton_game_dir / "Untouched.dat").write_bytes(b"KEEP_PROTON_REAL_BYTES")
                (compat_dir / "pfx" / "user.reg").write_text("WINE REGISTRY Version 2\n", encoding="utf-8")
                (compat_dir / "pfx" / "system.reg").write_text("WINE REGISTRY Version 2\n", encoding="utf-8")

                # Backup raw registry pointing to C:\LEAF\WHITE ALBUM2
                reg_dir = root / "data" / "Galgame_Manager" / "reg_backups"
                reg_dir.mkdir(parents=True)
                reg_text = (
                    "Windows Registry Editor Version 5.00\r\n\r\n"
                    "[HKEY_CURRENT_USER\\Software\\LEAF\\WHITE ALBUM2]\r\n"
                    '"InstallDir"="C:\\\\LEAF\\\\WHITE ALBUM2"\r\n'
                )
                (reg_dir / "wa2_raw.reg").write_bytes(reg_text.encode("utf-16"))
                (reg_dir / "wa2.reg").write_bytes(reg_text.encode("utf-16"))

                patch_exe = root / "wa2_update_101.exe"
                patch_exe.write_bytes(
                    b"MZ\x00\x00InstallShield\x00\x00Path=C:\\LEAF\\WHITE ALBUM2\r\nWA2.exe\x00"
                )

                game = ManagedGame(
                    game_id="wa2",
                    name="WHITE ALBUM2",
                    compat_dir=str(compat_dir),
                    exe_path=str(game_dir / "WA2.exe"),
                    proton_compat_name="GE-Proton10-4",
                    steam_appid=3000000001,
                    game_dir=str(game_dir),
                    reg_backup=str(reg_dir / "wa2.reg"),
                    old_install_rel="LEAF/WHITE ALBUM2",
                )

                analysis = analyze_patch_exe(patch_exe, game)
                self.assertEqual(analysis.engine, "InstallShield")
                self.assertEqual(analysis.recommended_mode, "container")
                self.assertEqual(analysis.target_rel_dir, "LEAF/WHITE ALBUM2")
                self.assertIn("WA2.exe", analysis.required_files)

                # Mock Proton script running directly inside the game's real Proton container
                proton_dir = root / "proton"
                proton_dir.mkdir()
                proton_script = _make_executable(
                    proton_dir / "proton",
                    f"""#!{sys.executable}
import os, sys
from pathlib import Path
compat = Path(os.environ["STEAM_COMPAT_DATA_PATH"])
pfx = compat / "pfx"
target = sys.argv[2]
if target == "regedit.exe":
    sys.exit(0)
if target.lower().endswith("wa2_update_101.exe"):
    assert compat.name == "3000000001"
    inst = pfx / "drive_c" / "LEAF" / "WHITE ALBUM2"
    assert (inst / "WA2.exe").read_bytes() == b"OLD_PROTON_WA2_EXE"
    (inst / "WA2.exe").write_bytes(b"PATCHED_WA2_EXE_V101")
    (inst / "sub").mkdir(parents=True, exist_ok=True)
    (inst / "sub" / "patch.pck").write_bytes(b"NEW_PATCH_PCK")
    with (pfx / "user.reg").open("a", encoding="utf-8") as f:
        f.write('[Software\\\\\\\\LEAF\\\\\\\\WHITE ALBUM2] 300\\n"Version"="1.01"\\n')
    sys.exit(0)
sys.exit(0)
""",
                )
                tool = ProtonTool(
                    display_name="GE-Proton10-4",
                    compat_name="GE-Proton10-4",
                    root_dir=proton_dir,
                    proton_script=proton_script,
                )
                runner = ProtonRunner(steam_root=root / "Steam", backend=RunnerBackend.STEAM_PROTON)

                res = apply_patch_container(
                    patch_exe,
                    game,
                    tool,
                    r"C:\LEAF\WHITE ALBUM2",
                    ["WA2.exe", "Untouched.dat"],
                    runner=runner,
                )
                self.assertEqual(res.overwritten, ["WA2.exe"])
                self.assertEqual(res.added, ["sub/patch.pck"])
                self.assertGreaterEqual(res.reg_updated, 1)
                self.assertEqual(res.proton_synced, 2)
                self.assertEqual(Path(res.proton_sync_dir).resolve(), proton_game_dir.resolve())

                # Proton game folder updated and temporary staged patch .exe cleaned up
                self.assertEqual((proton_game_dir / "WA2.exe").read_bytes(), b"PATCHED_WA2_EXE_V101")
                self.assertEqual((proton_game_dir / "Untouched.dat").read_bytes(), b"KEEP_PROTON_REAL_BYTES")
                self.assertEqual((proton_game_dir / "sub" / "patch.pck").read_bytes(), b"NEW_PATCH_PCK")
                self.assertFalse((proton_game_dir / "wa2_update_101.exe").exists())

                # Patched files are synced back to original game folder while untouched files remain intact
                self.assertEqual((game_dir / "WA2.exe").read_bytes(), b"PATCHED_WA2_EXE_V101")
                self.assertEqual((game_dir / "Untouched.dat").read_bytes(), b"ORIGINAL_UNTOUCHED_DAT")
                self.assertEqual((game_dir / "sub" / "patch.pck").read_bytes(), b"NEW_PATCH_PCK")
            finally:
                if old_data is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_data
                if old_cache is None:
                    os.environ.pop("XDG_CACHE_HOME", None)
                else:
                    os.environ["XDG_CACHE_HOME"] = old_cache

    def test_pick_official_title_and_pe_metadata_and_vndb_lookup(self) -> None:
        # Japanese official title -> Japanese (not romanized)
        jp_entry = {
            "id": "v16044",
            "title": "Sanoba Witch",
            "alttitle": "サノバウィッチ",
            "olang": "ja",
            "titles": [
                {"lang": "ja", "title": "サノバウィッチ", "latin": "Sanoba Witch", "official": True, "main": True},
                {"lang": "en", "title": "Sabbat of the Witch", "official": True, "main": False},
            ],
            "released": "2015-02-27",
            "developers": [{"name": "Yuzusoft", "original": "ゆずソフト"}],
            "description": "[b]Nene[/b] has a secret [spoiler]hidden[/spoiler] [From VNDB]",
            "image": {
                "url": "https://t.vndb.org/cv/12/12345.jpg",
                "thumbnail": "https://t.vndb.org/cv.t/12/12345.jpg",
            },
        }
        self.assertEqual(pick_official_title(jp_entry), "サノバウィッチ")

        # Japanese-original VN whose official title is English -> English
        en_official_jp = {
            "id": "v13774",
            "title": "Angel Beats! -1st beat-",
            "alttitle": None,
            "olang": "ja",
            "titles": [
                {"lang": "ja", "title": "Angel Beats! -1st beat-", "official": True, "main": True},
            ],
        }
        self.assertEqual(pick_official_title(en_official_jp), "Angel Beats! -1st beat-")

        # Original English VN -> English
        en_vn = {
            "id": "v945",
            "title": "Katawa Shoujo",
            "olang": "en",
            "titles": [
                {"lang": "en", "title": "Katawa Shoujo", "official": True, "main": True},
            ],
        }
        self.assertEqual(pick_official_title(en_vn), "Katawa Shoujo")

        # PE VERSIONINFO extraction & query candidate ranking
        with tempfile.TemporaryDirectory() as td:
            rsrc = (
                b"VS_VERSION_INFO".decode("ascii").encode("utf-16le")
                + b"\x00\x00"
                + "ProductName".encode("utf-16le") + b"\x00\x00" + b"\x00\x00"
                + "サノバウィッチ".encode("utf-16le") + b"\x00\x00"
                + "FileDescription".encode("utf-16le") + b"\x00\x00"
                + "SiglusEngine".encode("utf-16le") + b"\x00\x00"
            )
            exe = Path(td) / "SiglusEngine.exe"
            exe.write_bytes(_build_minimal_pe_with_rsrc(rsrc))
            meta = read_pe_version_strings(exe)
            self.assertEqual(meta["ProductName"], "サノバウィッチ")

            queries = build_title_query_candidates(
                shortcut_name="サノバウィッチを起動",
                exe_path=exe,
                install_dir_name="sanoba",
                game_name="sanoba_witch",
                volume_label="SANOBA_DISC1",
            )
            self.assertEqual(queries[0], "サノバウィッチ")
            self.assertNotIn("SiglusEngine", queries)

        # Mock VNDB lookup
        def fake_opener(req, _timeout):
            body = json.loads(req.data.decode("utf-8"))
            q = body["filters"][2]
            if "サノバウィッチ" in q or "sanoba" in q.lower():
                return _FakeHttpResponse({"results": [jp_entry]})
            return _FakeHttpResponse({"results": []})

        matches, used = detect_official_title(["サノバウィッチ", "sanoba"], opener=fake_opener)
        self.assertEqual(used, "サノバウィッチ")
        self.assertEqual(matches[0].official_title, "サノバウィッチ")
        # Always picks official vertical cover + release date + developer + cleaned synopsis
        self.assertEqual(matches[0].image_url, "https://t.vndb.org/cv/12/12345.jpg")
        self.assertEqual(matches[0].released, "2015-02-27")
        self.assertEqual(matches[0].developer, "ゆずソフト")
        self.assertEqual(matches[0].description, "Nene has a secret")
        self.assertEqual(clean_vndb_description("[url=https://x]Link[/url] text"), "Link text")
        self.assertGreater(matches[0].score, 0.9)
        self.assertEqual(
            pick_cover_url({"image": {"thumbnail": "https://t.vndb.org/cv.t/12/12345.jpg"}}),
            "https://t.vndb.org/cv.t/12/12345.jpg",
        )

        # Cover image download + local cache hit + auto-cleanup on close
        with tempfile.TemporaryDirectory() as td:
            calls = {"n": 0}

            class _FakeImgResp:
                def __init__(self, payload: bytes) -> None:
                    self._payload = payload

                def read(self, _limit: int = -1) -> bytes:
                    return self._payload

                def __enter__(self):
                    return self

                def __exit__(self, *_a):
                    return False

            def fake_img_opener(_req, _timeout):
                calls["n"] += 1
                return _FakeImgResp(b"\x89PNG\r\n\x1a\nFAKECOVER")

            cache_root = Path(td) / "covers"
            img1 = fetch_cover_image(matches[0].image_url, cache_root=cache_root, opener=fake_img_opener)
            img2 = fetch_cover_image(matches[0].image_url, cache_root=cache_root, opener=fake_img_opener)
            self.assertEqual(img1, b"\x89PNG\r\n\x1a\nFAKECOVER")
            self.assertEqual(img2, img1)
            self.assertEqual(calls["n"], 1)
            self.assertTrue(cache_root.is_dir())
            self.assertIsNone(fetch_cover_image("file:///etc/passwd", cache_root=cache_root, opener=fake_img_opener))

        # Network error raises TitleLookupError
        def failing_opener(_req, _timeout):
            raise urllib.error.URLError("offline")

        with self.assertRaises(TitleLookupError):
            detect_official_title(["CLANNAD"], opener=failing_opener)

    def test_extract_disc_folder_name_handles_tags_subfolders_and_generic_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            iso_dir = root / "[20240524][ωstar] 美少女万華鏡異聞 雪おんな"
            iso_dir.mkdir(parents=True)
            iso_path = iso_dir / "IBUN01.ISO"
            iso_path.write_bytes(b"")
            self.assertEqual(extract_disc_folder_name(iso_path), "美少女万華鏡異聞 雪おんな")

            # Nested Disc1 subfolder climbs to parent game folder
            nested = root / "[111222][Leaf] WHITE ALBUM2" / "Disc 1" / "WA2_EE_1.ISO"
            nested.parent.mkdir(parents=True)
            nested.write_bytes(b"")
            self.assertEqual(extract_disc_folder_name(nested), "WHITE ALBUM2")

            # Generic container folder like Downloads returns empty so caller falls back to filename
            dl = root / "Downloads" / "WA2_EE_1.ISO"
            dl.parent.mkdir(parents=True)
            dl.write_bytes(b"")
            self.assertEqual(extract_disc_folder_name(dl), "")

    def test_patch_ignores_proton_system_dirs_and_installshield_boilerplate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_data = os.environ.get("XDG_DATA_HOME")
            old_cache = os.environ.get("XDG_CACHE_HOME")
            os.environ["XDG_DATA_HOME"] = str(root / "data")
            os.environ["XDG_CACHE_HOME"] = str(root / "cache")
            try:
                game_dir = root / "Documents" / "Galgame" / "ヨスガノソラ"
                (game_dir / "system").mkdir(parents=True)
                (game_dir / "yosuga.exe").write_bytes(b"ORIG_YOSUGA")
                (game_dir / "data1.noa").write_bytes(b"ORIG_NOA")

                compat_dir = root / "Steam" / "steamapps" / "compatdata" / "3956168641"
                proton_game_dir = compat_dir / "pfx" / "drive_c" / "Program Files (x86)" / "Sphere" / "ヨスガノソラ"
                (proton_game_dir / "system").mkdir(parents=True)
                (proton_game_dir / "yosuga.exe").write_bytes(b"OLD_YOSUGA")
                (proton_game_dir / "data1.noa").write_bytes(b"OLD_NOA")
                # Even if an earlier buggy run left stray Proton folders, indexing ignores them
                (proton_game_dir / "vrclient").mkdir()
                (proton_game_dir / "vrclient" / "old.dll").write_bytes(b"JUNK")
                (compat_dir / "pfx" / "user.reg").write_text("WINE REGISTRY Version 2\n", encoding="utf-8")
                (compat_dir / "pfx" / "system.reg").write_text("WINE REGISTRY Version 2\n", encoding="utf-8")

                # InstallShield SFX with IKernel.dll / data1.cab must NOT recommend direct extract or list IKernel.dll
                zip_buf = io.BytesIO()
                with zipfile.ZipFile(zip_buf, "w") as zf:
                    zf.writestr("IKernel.dll", b"IS_ENGINE")
                    zf.writestr("Setup.inx", b"IS_SCRIPT")
                    zf.writestr("data1.cab", b"IS_CAB")
                is_patch = root / "Yosuga101.exe"
                is_patch.write_bytes(
                    b"MZ" + b"InstallShield" + b"\x00_isdelet.ini\x00iexplore.exe\x00netscape.exe\x00"
                    + zip_buf.getvalue()
                )

                game = ManagedGame(
                    game_id="yosuga",
                    name="ヨスガノソラ",
                    compat_dir=str(compat_dir),
                    exe_path=str(game_dir / "yosuga.exe"),
                    proton_compat_name="GE-Proton10-4",
                    steam_appid=3956168641,
                    game_dir=str(game_dir),
                    old_install_rel="Program Files (x86)/Sphere/ヨスガノソラ",
                )
                analysis = analyze_patch_exe(is_patch, game)
                self.assertEqual(analysis.recommended_mode, "container")
                self.assertFalse(analysis.can_direct_extract)
                self.assertNotIn("IKernel.dll", analysis.required_files)
                self.assertIn("yosuga.exe", analysis.required_files)
                self.assertTrue(analysis.mirrored_from_game_dir)

                # Case A: updater only causes Proton/InstallShield system writes -> 0 files copied
                proton_dir = root / "proton"
                proton_dir.mkdir()
                mode_flag = root / "mode.txt"
                proton_script = _make_executable(
                    proton_dir / "proton",
                    f"""#!{sys.executable}
import os, sys
from pathlib import Path
pfx = Path(os.environ["STEAM_COMPAT_DATA_PATH"]) / "pfx"
dc = pfx / "drive_c"
target = sys.argv[2]
if target == "regedit.exe":
    sys.exit(0)
if target.lower().endswith("yosuga101.exe"):
    for sub in ("vrclient/vr.dll", "openxr/xr.dll", "proton_shortcuts/s.lnk", "Program Files (x86)/Common Files/InstallShield/IKernel.dll"):
        p = dc / sub
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"SYSTEM_FILE")
    if Path({str(mode_flag)!r}).read_text() == "alt_folder":
        alt = dc / "Program Files" / "Sphere" / "ヨスガノソラ"
        (alt / "system").mkdir(parents=True, exist_ok=True)
        (alt / "yosuga.exe").write_bytes(b"NEW_YOSUGA_101")
        (alt / "system" / "update.noa").write_bytes(b"PATCH_NOA")
    sys.exit(0)
sys.exit(0)
""",
                )
                tool = ProtonTool("GE-Proton10-4", "GE-Proton10-4", proton_dir, proton_script)
                runner = ProtonRunner(steam_root=root / "Steam", backend=RunnerBackend.STEAM_PROTON)

                mode_flag.write_text("system_only")
                res_a = apply_patch_container(is_patch, game, tool, game.old_install_rel, analysis.required_files, runner=runner)
                self.assertEqual(res_a.overwritten, [])
                self.assertEqual(res_a.added, [])
                self.assertFalse((proton_game_dir / "openxr").exists())
                self.assertFalse((proton_game_dir / "proton_shortcuts").exists())

                # Case B: updater writes to 32-bit `Program Files/Sphere/<title>` alongside Proton noise
                mode_flag.write_text("alt_folder")
                res_b = apply_patch_container(is_patch, game, tool, game.old_install_rel, analysis.required_files, runner=runner)
                self.assertEqual(res_b.overwritten, ["yosuga.exe"])
                self.assertEqual(res_b.added, ["system/update.noa"])
                self.assertEqual((proton_game_dir / "yosuga.exe").read_bytes(), b"NEW_YOSUGA_101")
                self.assertEqual((proton_game_dir / "system" / "update.noa").read_bytes(), b"PATCH_NOA")
                # Patched files are synced back to original game folder
                self.assertEqual((game_dir / "yosuga.exe").read_bytes(), b"NEW_YOSUGA_101")
                self.assertEqual((game_dir / "system" / "update.noa").read_bytes(), b"PATCH_NOA")

                # Direct unit check: _pick_fallback_patch_root rejects drive_c / Program Files roots
                self.assertIsNone(_pick_fallback_patch_root([root / "drive_c" / "stray.bin"], root / "drive_c", "Game", proton_game_dir, {}))
            finally:
                if old_data is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_data
                if old_cache is None:
                    os.environ.pop("XDG_CACHE_HOME", None)
                else:
                    os.environ["XDG_CACHE_HOME"] = old_cache

    def test_extract_patch_updates_proton_only_and_isolates_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_cache = os.environ.get("XDG_CACHE_HOME")
            os.environ["XDG_CACHE_HOME"] = str(root / "cache")
            try:
                game_dir = root / "Documents" / "Galgame" / "ヨスガノソラ"
                game_dir.mkdir(parents=True)
                (game_dir / "yosuga.exe").write_bytes(b"ORIG_EXE")

                compat_dir = root / "Steam" / "steamapps" / "compatdata" / "3956168641"
                proton_game_dir = compat_dir / "pfx" / "drive_c" / "Program Files (x86)" / "Sphere" / "ヨスガノソラ"
                proton_game_dir.mkdir(parents=True)
                (proton_game_dir / "YOSUGA.EXE").write_bytes(b"OLD_PROTON_EXE")

                zip_buf = io.BytesIO()
                with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    zf.writestr("yosuga.exe", b"NEW_EXE_101")
                    zf.writestr("data/patch.bin", b"NEW_PATCH_BIN")
                sfx_exe = root / "patch101.exe"
                sfx_exe.write_bytes(b"MZ" + b"\x90" * 64 + zip_buf.getvalue())

                game = ManagedGame(
                    game_id="yosuga",
                    name="ヨスガノソラ",
                    compat_dir=str(compat_dir),
                    exe_path=str(game_dir / "yosuga.exe"),
                    proton_compat_name="GE-Proton10-4",
                    steam_appid=3956168641,
                    game_dir=str(game_dir),
                    old_install_rel="Program Files (x86)/Sphere/ヨスガノソラ",
                )
                analysis = analyze_patch_exe(sfx_exe, game)
                analysis.extract_tool = "zipfile"
                res = apply_patch_extract(sfx_exe, proton_game_dir, analysis, game=game)

                # Proton folder updated and synced back to original game_dir
                self.assertEqual((proton_game_dir / "YOSUGA.EXE").read_bytes(), b"NEW_EXE_101")
                self.assertEqual((proton_game_dir / "data" / "patch.bin").read_bytes(), b"NEW_PATCH_BIN")
                self.assertEqual(res.proton_synced, 2)
                self.assertEqual((game_dir / "yosuga.exe").read_bytes(), b"NEW_EXE_101")
                self.assertEqual((game_dir / "data" / "patch.bin").read_bytes(), b"NEW_PATCH_BIN")

                # When Proton game dir is a symlink to game_dir, isolate it into a standalone copy
                compat_sym = root / "Steam" / "steamapps" / "compatdata" / "3956168642"
                sym_parent = compat_sym / "pfx" / "drive_c" / "Program Files (x86)" / "Sphere"
                sym_parent.mkdir(parents=True)
                sym_target = sym_parent / "ヨスガノソラ"
                os.symlink(game_dir, sym_target)
                game_sym = ManagedGame(
                    game_id="yosuga_sym",
                    name="ヨスガノソラ",
                    compat_dir=str(compat_sym),
                    exe_path=str(game_dir / "yosuga.exe"),
                    proton_compat_name="GE-Proton10-4",
                    steam_appid=3956168642,
                    game_dir=str(game_dir),
                    old_install_rel="Program Files (x86)/Sphere/ヨスガノソラ",
                )
                res_sym = apply_patch_extract(sfx_exe, sym_target, analysis, game=game_sym)
                self.assertFalse(sym_target.is_symlink())
                self.assertTrue(sym_target.is_dir())
                self.assertEqual((sym_target / "yosuga.exe").read_bytes(), b"NEW_EXE_101")
                self.assertEqual((sym_target / "data" / "patch.bin").read_bytes(), b"NEW_PATCH_BIN")
                self.assertEqual(res_sym.proton_synced, 2)
                # Original game_dir receives synced patched files
                self.assertEqual((game_dir / "yosuga.exe").read_bytes(), b"NEW_EXE_101")
                self.assertEqual((game_dir / "data" / "patch.bin").read_bytes(), b"NEW_PATCH_BIN")
            finally:
                if old_cache is None:
                    os.environ.pop("XDG_CACHE_HOME", None)
                else:
                    os.environ["XDG_CACHE_HOME"] = old_cache

    def test_mirror_wow64_and_repair_prefix_reg_paths(self) -> None:
        src = (
            "Windows Registry Editor Version 5.00\r\n\r\n"
            "[HKEY_LOCAL_MACHINE\\Software\\Palette\\9-nine-]\r\n"
            '"InstallDir"="C:\\\\Program Files (x86)\\\\Palette\\\\9-nine-"\r\n\r\n'
            "[HKEY_LOCAL_MACHINE\\Software\\Wow6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\9-nine-]\r\n"
            '"InstallLocation"="C:\\\\Program Files (x86)\\\\Palette\\\\9-nine-"\r\n'
        )
        mirrored = _mirror_wow64_reg_sections(src)
        self.assertIn("[HKEY_LOCAL_MACHINE\\Software\\Wow6432Node\\Palette\\9-nine-]", mirrored)
        self.assertIn("[HKEY_LOCAL_MACHINE\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\9-nine-]", mirrored)

        with tempfile.TemporaryDirectory() as td:
            pfx = Path(td)
            (pfx / "system.reg").write_text(
                '[Software\\\\Wow6432Node\\\\Palette\\\\9-nine-] 100\n'
                '"InstallDir"="Z:\\\\home\\\\deck\\\\Documents\\\\Galgame\\\\9-nine-"\n',
                encoding="utf-8",
            )
            (pfx / "user.reg").write_text(
                '[Software\\\\Palette\\\\9-nine-] 100\n'
                '"Path"="Z:\\\\home\\\\deck\\\\Documents\\\\Galgame\\\\9-nine-\\\\"\n',
                encoding="utf-8",
            )
            hits = _repair_prefix_reg_paths(
                pfx,
                [r"Z:\home\deck\Documents\Galgame\9-nine-"],
                r"C:\Program Files (x86)\Palette\9-nine-",
            )
            self.assertEqual(hits, 2)
            self.assertIn(
                '"InstallDir"="C:\\\\Program Files (x86)\\\\Palette\\\\9-nine-"',
                (pfx / "system.reg").read_text(encoding="utf-8"),
            )
            self.assertIn(
                '"Path"="C:\\\\Program Files (x86)\\\\Palette\\\\9-nine-\\\\"',
                (pfx / "user.reg").read_text(encoding="utf-8"),
            )


    def test_container_patch_enables_dotfiles_uses_drive_c_and_populates_empty_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_data = os.environ.get("XDG_DATA_HOME")
            old_cache = os.environ.get("XDG_CACHE_HOME")
            os.environ["XDG_DATA_HOME"] = str(root / "data")
            os.environ["XDG_CACHE_HOME"] = str(root / "cache")
            try:
                game_dir = root / "Documents" / "Galgame" / "yuki"
                game_dir.mkdir(parents=True)
                (game_dir / "Game.exe").write_bytes(b"ORIG_GAME_EXE")

                compat_dir = root / "Steam" / "steamapps" / "compatdata" / "3370576678"
                proton_game_dir = compat_dir / "pfx" / "drive_c" / "Program Files (x86)" / "yuki"
                # Pre-create an empty directory to verify empty-dir population safeguard
                proton_game_dir.mkdir(parents=True)
                (compat_dir / "pfx" / "user.reg").write_text("WINE REGISTRY Version 2\n", encoding="utf-8")
                (compat_dir / "pfx" / "system.reg").write_text("WINE REGISTRY Version 2\n", encoding="utf-8")

                patch_folder = root / "yuki_patch_102"
                patch_folder.mkdir()
                patch_exe = patch_folder / "Patch.exe"
                patch_exe.write_bytes(b"MZ\x00\x00PATCH")
                (patch_folder / "data.bin").write_bytes(b"COMPANION_DATA")

                game = ManagedGame(
                    game_id="yuki",
                    name="yuki",
                    compat_dir=str(compat_dir),
                    exe_path=str(game_dir / "Game.exe"),
                    proton_compat_name="GE-Proton10-4",
                    steam_appid=3370576678,
                    game_dir=str(game_dir),
                    old_install_rel="Program Files (x86)/yuki",
                )

                seen_dotfiles = root / "seen_dotfiles.txt"
                seen_drive_c = root / "seen_drive_c.txt"
                proton_dir = root / "proton"
                proton_dir.mkdir()
                proton_script = _make_executable(
                    proton_dir / "proton",
                    f"""#!{sys.executable}
import os, sys
from pathlib import Path
pfx = Path(os.environ["STEAM_COMPAT_DATA_PATH"]) / "pfx"
target = sys.argv[2]
if target == "regedit.exe" and len(sys.argv) >= 5:
    reg_unix = Path(sys.argv[4][2:].replace("\\\\", "/"))
    text = reg_unix.read_bytes().decode("utf-16")
    if '"ShowDotFiles"="Y"' in text:
        Path({str(seen_dotfiles)!r}).write_text("ok", encoding="utf-8")
    sys.exit(0)
if target.lower().endswith("patch.exe"):
    assert not (pfx / "dosdevices" / "g:").exists()
    c_link = pfx / "dosdevices" / "c:"
    assert c_link.is_symlink()
    resolved = c_link.resolve()
    Path({str(seen_drive_c)!r}).write_text(str(resolved), encoding="utf-8")
    inst = resolved / "Program Files (x86)" / "yuki"
    assert (inst / "Game.exe").read_bytes() == b"ORIG_GAME_EXE"
    (inst / "Game.exe").write_bytes(b"PATCHED_GAME_EXE")
    sys.exit(0)
sys.exit(0)
""",
                )
                tool = ProtonTool("GE-Proton10-4", "GE-Proton10-4", proton_dir, proton_script)
                runner = ProtonRunner(steam_root=root / "Steam", backend=RunnerBackend.STEAM_PROTON)

                res = apply_patch_container(
                    patch_exe,
                    game,
                    tool,
                    r"C:\Program Files (x86)\yuki",
                    runner=runner,
                )
                self.assertTrue(seen_dotfiles.is_file())
                self.assertEqual(
                    Path(seen_drive_c.read_text(encoding="utf-8")).resolve(),
                    (compat_dir / "pfx" / "drive_c").resolve(),
                )
                self.assertFalse((compat_dir / "pfx" / "dosdevices" / "g:").exists())
                self.assertEqual(res.overwritten, ["Game.exe"])
                self.assertEqual((proton_game_dir / "Game.exe").read_bytes(), b"PATCHED_GAME_EXE")
                self.assertEqual((game_dir / "Game.exe").read_bytes(), b"PATCHED_GAME_EXE")
            finally:
                if old_data is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_data
                if old_cache is None:
                    os.environ.pop("XDG_CACHE_HOME", None)
                else:
                    os.environ["XDG_CACHE_HOME"] = old_cache

    def test_wine_unicode_escapes_decoded_in_reg_export_and_legacy_patch_seed(self) -> None:
        # 1. Plain Wine quoted string with \xHHHH decodes to real Japanese & rewrites path
        raw_wine_val = r'"C:\\Program Files (x86)\\Sphere\\\x30e8\x30b9\x30ac\x30ce\x30bd\x30e9"'
        std_val, rw = wine_value_to_standard_reg(
            raw_wine_val,
            old_win_dir=r"C:\Program Files (x86)\Sphere\ヨスガノソラ",
            new_win_dir=r"Z:\home\deck\Documents\Galgame\ヨスガノソラ",
        )
        self.assertEqual(rw, 1)
        self.assertEqual(std_val, r'"Z:\\home\\deck\\Documents\\Galgame\\ヨスガノソラ"')

        # 2. Literal folder named x1234 after escaped backslash must NOT be corrupted
        legacy_text = (
            "Windows Registry Editor Version 5.00\r\n\r\n"
            r"[HKEY_LOCAL_MACHINE\Software\Wow6432Node\Microsoft\Windows\CurrentVersion\Uninstall\{4F95D46E}]" + "\r\n"
            + r'"DisplayName"="\x30e8\x30b9\x30ac\x30ce\x30bd\x30e9"' + "\r\n"
            + r'"InstallLocation"="C:\\Program Files (x86)\\Sphere\\\x30e8\x30b9\x30ac\x30ce\x30bd\x30e9"' + "\r\n"
            + r'"KeepLiteral"="C:\\foo\\x1234"' + "\r\n"
        )
        decoded = decode_legacy_wine_escapes_in_reg(legacy_text)
        self.assertIn('"DisplayName"="ヨスガノソラ"', decoded)
        self.assertIn(r'"InstallLocation"="C:\\Program Files (x86)\\Sphere\\ヨスガノソラ"', decoded)
        self.assertIn(r'"KeepLiteral"="C:\\foo\\x1234"', decoded)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            # 3. export_reg_diff decodes Japanese values and section names from Wine snapshot
            before = PrefixSnapshot(exes=set(), lnks=set(), user_reg={}, system_reg={})
            after = PrefixSnapshot(
                exes=set(),
                lnks=set(),
                user_reg={},
                system_reg={
                    r"Software\\Wow6432Node\\Sphere\\\x30e8\x30b9\x30ac\x30ce\x30bd\x30e9": {
                        '"InstallLocation"': raw_wine_val,
                    }
                },
            )
            exported = root / "exported.reg"
            count = export_reg_diff(before, after, exported)
            self.assertEqual(count, 1)
            exp_text = exported.read_bytes().decode("utf-16")
            self.assertIn("[HKEY_LOCAL_MACHINE\\Software\\Wow6432Node\\Sphere\\ヨスガノソラ]", exp_text)
            self.assertIn(r'"InstallLocation"="C:\\Program Files (x86)\\Sphere\\ヨスガノソラ"', exp_text)

            # 4. _read_install_dir_from_reg and _prepare_staging_reg_for_patch auto-heal legacy backups
            reg_backup = root / "ヨスガノソラ.reg"
            raw_backup = root / "ヨスガノソラ_raw.reg"
            write_utf16le_reg(legacy_text, reg_backup)
            write_utf16le_reg(legacy_text, raw_backup)
            self.assertEqual(
                _read_install_dir_from_reg(raw_backup),
                "Program Files (x86)/Sphere/ヨスガノソラ",
            )
            game = ManagedGame(
                game_id="ヨスガノソラ",
                name="ヨスガノソラ",
                compat_dir=str(root / "compat"),
                exe_path=str(root / "Documents" / "Galgame" / "ヨスガノソラ" / "yosuga.exe"),
                proton_compat_name="GE-Proton10-4",
                steam_appid=3956168641,
                game_dir=str(root / "Documents" / "Galgame" / "ヨスガノソラ"),
                reg_backup=str(reg_backup),
                old_install_rel="Program Files (x86)/Sphere/ヨスガノソラ",
            )
            seeded = _prepare_staging_reg_for_patch(
                game,
                root / "Documents" / "Galgame" / "ヨスガノソラ",
                r"C:\Program Files (x86)\Sphere\ヨスガノソラ",
                root / "game_seed.reg",
            )
            self.assertIsNotNone(seeded)
            seeded_text = seeded.read_bytes().decode("utf-16")
            self.assertNotIn("\\x30e8", seeded_text)
            self.assertIn(r'"InstallLocation"="C:\\Program Files (x86)\\Sphere\\ヨスガノソラ"', seeded_text)

            # 5. _repair_prefix_reg_paths rewrites Wine \xHHHH-escaped Japanese Z: paths in system.reg
            pfx = root / "pfx"
            pfx.mkdir()
            (pfx / "system.reg").write_text(
                '[Software\\Wow6432Node\\Sphere] 100\n'
                r'"InstallLocation"="Z:\\home\\deck\\Documents\\Galgame\\\x30e8\x30b9\x30ac\x30ce\x30bd\x30e9"' + "\n",
                encoding="utf-8",
            )
            repaired = _repair_prefix_reg_paths(
                pfx,
                [r"Z:\home\deck\Documents\Galgame\ヨスガノソラ"],
                r"C:\Program Files (x86)\Sphere\ヨスガノソラ",
            )
            self.assertEqual(repaired, 1)
            sys_reg = (pfx / "system.reg").read_text(encoding="utf-8")
            self.assertIn(
                r'"InstallLocation"="C:\\Program Files (x86)\\Sphere\\\x30e8\x30b9\x30ac\x30ce\x30bd\x30e9"',
                sys_reg,
            )

    def test_fallback_vendor_dir_and_nested_unwrap_for_yosuga_style_patch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_data = os.environ.get("XDG_DATA_HOME")
            old_cache = os.environ.get("XDG_CACHE_HOME")
            old_host_lc = os.environ.pop("HOST_LC_ALL", None)
            os.environ["XDG_DATA_HOME"] = str(root / "data")
            os.environ["XDG_CACHE_HOME"] = str(root / "cache")
            try:
                game_dir = root / "Documents" / "Galgame" / "ヨスガノソラ"
                (game_dir / "system").mkdir(parents=True)
                (game_dir / "yosuga.exe").write_bytes(b"ORIG_EXE_100")
                (game_dir / "system" / "yosuga.csx").write_bytes(b"ORIG_CSX_100")
                (game_dir / "system" / "input.xml").write_bytes(b"ORIG_XML_100")

                compat_dir = root / "Steam" / "steamapps" / "compatdata" / "3956168641"
                proton_game_dir = compat_dir / "pfx" / "drive_c" / "Program Files (x86)" / "Sphere" / "ヨスガノソラ"
                (proton_game_dir / "system").mkdir(parents=True)
                (proton_game_dir / "yosuga.exe").write_bytes(b"ORIG_EXE_100")
                (proton_game_dir / "system" / "yosuga.csx").write_bytes(b"ORIG_CSX_100")
                (proton_game_dir / "system" / "input.xml").write_bytes(b"ORIG_XML_100")
                (compat_dir / "pfx" / "user.reg").write_text("WINE REGISTRY Version 2\n", encoding="utf-8")
                (compat_dir / "pfx" / "system.reg").write_text("WINE REGISTRY Version 2\n", encoding="utf-8")

                patch_exe = root / "Yosuga101.exe"
                patch_exe.write_bytes(b"MZ\x00\x00InstallShield\x00\x00yosuga.exe\x00")

                # Even with game.japanese_locale=False (Steam LaunchOptions clean),
                # the temporary patch container silently runs with Japanese locale.
                game = ManagedGame(
                    game_id="ヨスガノソラ",
                    name="ヨスガノソラ",
                    compat_dir=str(compat_dir),
                    exe_path=str(game_dir / "yosuga.exe"),
                    proton_compat_name="GE-Proton10-4",
                    steam_appid=3956168641,
                    game_dir=str(game_dir),
                    old_install_rel="Program Files (x86)/Sphere/ヨスガノソラ",
                    japanese_locale=False,
                )

                mode_file = root / "mode.txt"
                proton_dir = root / "proton"
                proton_dir.mkdir()
                proton_script = _make_executable(
                    proton_dir / "proton",
                    f"""#!{sys.executable}
import os, sys
from pathlib import Path
assert os.environ.get("HOST_LC_ALL") == "ja_JP.UTF-8", f"Expected ja_JP.UTF-8, got {{os.environ.get('HOST_LC_ALL')}}"
assert os.environ.get("LANG") == "ja_JP.UTF-8", f"Expected LANG=ja_JP.UTF-8, got {{os.environ.get('LANG')}}"
dc = Path(os.environ["STEAM_COMPAT_DATA_PATH"]) / "pfx" / "drive_c"
target = sys.argv[2]
if target == "regedit.exe":
    sys.exit(0)
if target.lower().endswith("yosuga101.exe"):
    mode = Path({str(mode_file)!r}).read_text()
    if mode == "vendor_parent":
        # InstallShield default `<FOLDER_APPLICATIONS>\\Sphere` writes root exe + system/ subdir
        out = dc / "Program Files (x86)" / "Sphere"
        (out / "system").mkdir(parents=True, exist_ok=True)
        (out / "yosuga.exe").write_bytes(b"PATCHED_EXE_101")
        (out / "patch.txt").write_bytes(b"PATCH_NOTES_101")
        (out / "system" / "yosuga.csx").write_bytes(b"PATCHED_CSX_101")
        (out / "system" / "input.xml").write_bytes(b"PATCHED_XML_101")
    elif mode == "nested_wrapper":
        # InstallShield appends a duplicate title subfolder inside target_dir
        out = dc / "Program Files (x86)" / "Sphere" / "ヨスガノソラ" / "ヨスガノソラ"
        (out / "system").mkdir(parents=True, exist_ok=True)
        (out / "yosuga.exe").write_bytes(b"PATCHED_EXE_102")
        (out / "system" / "yosuga.csx").write_bytes(b"PATCHED_CSX_102")
    elif mode == "direct_orig":
        # Updater writes straight to the Z: Documents game folder
        orig = Path({str(game_dir)!r})
        (orig / "yosuga.exe").write_bytes(b"PATCHED_EXE_103")
        (orig / "system" / "yosuga.csx").write_bytes(b"PATCHED_CSX_103")
    sys.exit(0)
sys.exit(0)
""",
                )
                tool = ProtonTool("GE-Proton10-4", "GE-Proton10-4", proton_dir, proton_script)
                runner = ProtonRunner(steam_root=root / "Steam", backend=RunnerBackend.STEAM_PROTON)

                # Case 1: Updater writes into `Program Files (x86)/Sphere/` (root + system/)
                mode_file.write_text("vendor_parent")
                res1 = apply_patch_container(patch_exe, game, tool, game.old_install_rel, runner=runner)
                self.assertEqual(set(res1.overwritten), {"yosuga.exe", "system/yosuga.csx", "system/input.xml"})
                self.assertEqual(res1.added, ["patch.txt"])
                self.assertEqual((proton_game_dir / "yosuga.exe").read_bytes(), b"PATCHED_EXE_101")
                self.assertEqual((proton_game_dir / "system" / "yosuga.csx").read_bytes(), b"PATCHED_CSX_101")
                self.assertEqual((proton_game_dir / "patch.txt").read_bytes(), b"PATCH_NOTES_101")
                self.assertEqual((game_dir / "yosuga.exe").read_bytes(), b"PATCHED_EXE_101")
                self.assertEqual((game_dir / "system" / "yosuga.csx").read_bytes(), b"PATCHED_CSX_101")
                self.assertEqual((game_dir / "patch.txt").read_bytes(), b"PATCH_NOTES_101")
                self.assertFalse((proton_game_dir.parent / "yosuga.exe").exists())

                # Case 2: Updater writes into nested `target_dir/<title>/...`
                mode_file.write_text("nested_wrapper")
                res2 = apply_patch_container(patch_exe, game, tool, game.old_install_rel, runner=runner)
                self.assertEqual(set(res2.overwritten), {"yosuga.exe", "system/yosuga.csx"})
                self.assertEqual(res2.added, [])
                self.assertFalse((proton_game_dir / "ヨスガノソラ").exists())
                self.assertEqual((proton_game_dir / "yosuga.exe").read_bytes(), b"PATCHED_EXE_102")
                self.assertEqual((game_dir / "yosuga.exe").read_bytes(), b"PATCHED_EXE_102")
                self.assertEqual((game_dir / "system" / "yosuga.csx").read_bytes(), b"PATCHED_CSX_102")

                # Case 3: Updater writes directly to `original_dir` (via Z:\...)
                mode_file.write_text("direct_orig")
                res3 = apply_patch_container(patch_exe, game, tool, game.old_install_rel, runner=runner)
                self.assertEqual(set(res3.overwritten), {"yosuga.exe", "system/yosuga.csx"})
                self.assertEqual((proton_game_dir / "yosuga.exe").read_bytes(), b"PATCHED_EXE_103")
                self.assertEqual((proton_game_dir / "system" / "yosuga.csx").read_bytes(), b"PATCHED_CSX_103")
            finally:
                if old_data is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_data
                if old_cache is None:
                    os.environ.pop("XDG_CACHE_HOME", None)
                else:
                    os.environ["XDG_CACHE_HOME"] = old_cache
                if old_host_lc is not None:
                    os.environ["HOST_LC_ALL"] = old_host_lc

    def test_companion_config_updater_auto_seeds_reg_heals_partial_dir_and_repairs_quoted_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_data = os.environ.get("XDG_DATA_HOME")
            old_cache = os.environ.get("XDG_CACHE_HOME")
            os.environ["XDG_DATA_HOME"] = str(root / "data")
            os.environ["XDG_CACHE_HOME"] = str(root / "cache")
            try:
                game_dir = root / "Documents" / "Galgame" / "美少女万華鏡異聞 雪おんな"
                (game_dir / "GameData").mkdir(parents=True)
                (game_dir / "美少女万華鏡.exe").write_bytes(b"ORIG_EXE")
                (game_dir / "GameData" / "data0.pack").write_bytes(b"DATA0")
                (game_dir / "FileCheck_filelist.txt").write_bytes(b"OLD_LIST")
                (game_dir / "version.txt").write_bytes(b"\xff\xfe" + "version=1.0\r\n".encode("utf-16-le"))

                compat_dir = root / "Steam" / "steamapps" / "compatdata" / "3370576678"
                pfx = compat_dir / "pfx"
                proton_game_dir = pfx / "drive_c" / "Program Files (x86)" / "美少女万華鏡_雪おんな"
                # Simulate a partial/interrupted copy: exe exists, but GameData/data0.pack is missing!
                proton_game_dir.mkdir(parents=True)
                (proton_game_dir / "美少女万華鏡.exe").write_bytes(b"ORIG_EXE")
                (pfx / "user.reg").write_text("WINE REGISTRY Version 2\n", encoding="utf-8")
                # Simulate quoted Z:\ InstallLocation in system.reg (like OmegaStar installer writes)
                z_orig = "Z:\\" + str(game_dir).lstrip("/").replace("/", "\\")
                from galgame_manager.core.prefix import escape_wine_reg_str
                (pfx / "system.reg").write_text(
                    'WINE REGISTRY Version 2\n'
                    '[Software\\\\Wow6432Node\\\\Microsoft\\\\Windows\\\\CurrentVersion\\\\Uninstall\\\\biman_yukionna001] 100\n'
                    f'"InstallLocation"="\\"{escape_wine_reg_str(z_orig)}\\""\n',
                    encoding="utf-8",
                )

                # Build companion-config patch folder (like Yukionna Update 1.02)
                patch_dir = root / "yukionna_update_102"
                (patch_dir / "data").mkdir(parents=True)
                (patch_dir / "appdata" / "GameData").mkdir(parents=True)
                patch_exe = patch_dir / "Patch.exe"
                patch_exe.write_bytes(b"MZ\x00\x00PATCH_BIN")
                (patch_dir / "appdata" / "GameData" / "data8.pack").write_bytes(b"NEW_DATA8")
                (patch_dir / "appdata" / "FileCheck_filelist.txt").write_bytes(b"NEW_LIST_102")
                cfg_text = (
                    "CheckFile=美少女万華鏡.exe\r\n"
                    "AppPath=appdata\\\r\n"
                    "Root=HKEY_LOCAL_MACHINE\r\n"
                    "Key=\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\biman_yukionna001\r\n"
                    "InstallPath=AppPath\r\n"
                    "FileList={\r\n"
                    "GameData\\data8.pack\r\n"
                    "FileCheck_filelist.txt\r\n"
                    "}\r\n"
                    "TargetFile=version.txt\r\n"
                )
                (patch_dir / "data" / "config.u.txt").write_bytes(b"\xff\xfe" + cfg_text.encode("utf-16-le"))

                # Notice reg_backup=None (e.g. imported game!)
                game = ManagedGame(
                    game_id="美少女万華鏡異聞_雪おんな",
                    name="美少女万華鏡異聞 雪おんな",
                    compat_dir=str(compat_dir),
                    exe_path=str(game_dir / "美少女万華鏡.exe"),
                    proton_compat_name="GE-Proton10-4",
                    steam_appid=3370576678,
                    game_dir=str(game_dir),
                    reg_backup=None,
                    old_install_rel="Program Files (x86)/美少女万華鏡_雪おんな",
                    japanese_locale=False,
                )

                analysis = analyze_patch_exe(patch_exe, game)
                self.assertEqual(analysis.recommended_mode, "container")
                self.assertIn("GameData/data8.pack", analysis.required_files)
                self.assertIn("FileCheck_filelist.txt", analysis.required_files)
                self.assertIn("version.txt", analysis.required_files)

                seen_companion_reg = root / "seen_companion.txt"
                proton_dir = root / "proton"
                proton_dir.mkdir()
                proton_script = _make_executable(
                    proton_dir / "proton",
                    f"""#!{sys.executable}
import os, sys
from pathlib import Path
pfx = Path(os.environ["STEAM_COMPAT_DATA_PATH"]) / "pfx"
target = sys.argv[2]
if target == "regedit.exe" and len(sys.argv) >= 5:
    reg_unix = Path(sys.argv[4][2:].replace("\\\\", "/"))
    text = reg_unix.read_bytes().decode("utf-16")
    if "biman_yukionna001" in text and "AppPath" in text and "Wow6432Node" in text:
        Path({str(seen_companion_reg)!r}).write_text(text, encoding="utf-8")
    sys.exit(0)
if target.lower().endswith("patch.exe"):
    inst = pfx / "drive_c" / "Program Files (x86)" / "美少女万華鏡_雪おんな"
    # Verify partial copy was self-healed (data0.pack and version.txt exist!)
    assert (inst / "GameData" / "data0.pack").is_file()
    assert (inst / "version.txt").is_file()
    (inst / "GameData" / "data8.pack").write_bytes(b"NEW_DATA8")
    (inst / "FileCheck_filelist.txt").write_bytes(b"NEW_LIST_102")
    (inst / "version.txt").write_bytes(b"\\xff\\xfe" + "version=1.01\\r\\n".encode("utf-16-le"))
    sys.exit(0)
sys.exit(0)
""",
                )
                tool = ProtonTool("GE-Proton10-4", "GE-Proton10-4", proton_dir, proton_script)
                runner = ProtonRunner(steam_root=root / "Steam", backend=RunnerBackend.STEAM_PROTON)

                res = apply_patch_container(patch_exe, game, tool, game.old_install_rel, runner=runner)
                self.assertTrue(seen_companion_reg.is_file())
                # Verify quoted Z:\ InstallLocation in system.reg was also repaired!
                sys_reg_after = (pfx / "system.reg").read_text(encoding="utf-8")
                self.assertNotIn("Z:\\\\home", sys_reg_after)
                self.assertIn("C:\\\\Program Files (x86)", sys_reg_after)
                self.assertIn("GameData/data8.pack", res.added)
                self.assertEqual(set(res.overwritten), {"FileCheck_filelist.txt", "version.txt"})
                self.assertEqual((game_dir / "GameData" / "data8.pack").read_bytes(), b"NEW_DATA8")
                self.assertEqual((game_dir / "FileCheck_filelist.txt").read_bytes(), b"NEW_LIST_102")
            finally:
                if old_data is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_data
                if old_cache is None:
                    os.environ.pop("XDG_CACHE_HOME", None)
                else:
                    os.environ["XDG_CACHE_HOME"] = old_cache

    def test_localize_description_multilingual_cache_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cache_root = root / "desc_cache"
            src = (
                "First paragraph story.\n\n"
                "Second paragraph story. [Based on the official site]"
            )

            # 1. English returns cleaned text directly with zero network calls
            calls: list[str] = []

            def strict_opener(req, _timeout):
                calls.append(req.full_url)
                if "mymemory.translated.net" in req.full_url:
                    if "langpair=en|ja" in req.full_url:
                        if "First" in req.full_url:
                            return _FakeHttpResponse({"responseData": {"translatedText": "第一段落の物語。"}})
                        return _FakeHttpResponse({"responseData": {"translatedText": "第二段落の物語。"}})
                    if "langpair=en|zh-CN" in req.full_url:
                        if "First" in req.full_url:
                            return _FakeHttpResponse({"responseData": {"translatedText": "第一段故事。"}})
                        return _FakeHttpResponse({"responseData": {"translatedText": "第二段故事。"}})
                raise AssertionError(f"Unexpected URL: {req.full_url}")

            en_out = localize_description(src, "en", cache_root=cache_root, opener=strict_opener)
            self.assertEqual(en_out, "First paragraph story.\n\nSecond paragraph story.")
            self.assertEqual(calls, [])

            # 2. Japanese & Chinese translate and persist to disk cache (second call hits cache)
            ja_out = localize_description(src, "ja", cache_root=cache_root, opener=strict_opener)
            self.assertEqual(ja_out, "第一段落の物語。\n\n第二段落の物語。")
            self.assertEqual(sum("mymemory.translated.net" in u for u in calls), 2)
            calls_after_ja = len(calls)
            ja_cached = localize_description(src, "ja", cache_root=cache_root, opener=strict_opener)
            self.assertEqual(ja_cached, ja_out)
            self.assertEqual(len(calls), calls_after_ja)

            zh_out = localize_description(src, "zh", cache_root=cache_root, opener=strict_opener)
            self.assertEqual(zh_out, "第一段故事。\n\n第二段故事。")
            self.assertEqual(sum("mymemory.translated.net" in u for u in calls), 4)

            # 3. MyMemory warning is rejected and falls back cleanly to Wikipedia exact-title intro
            def fallback_opener(req, _timeout):
                if "mymemory.translated.net" in req.full_url:
                    return _FakeHttpResponse(
                        {"responseData": {"translatedText": "MYMEMORY WARNING: QUOTA EXCEEDED"}}
                    )
                if "ja.wikipedia.org" in req.full_url:
                    return _FakeHttpResponse(
                        {"query": {"pages": {"123": {"extract": "ウィキペディアの日本語概要。"}}}}
                    )
                raise urllib.error.URLError("offline")

            wiki_out = localize_description(
                "Fresh untranslated text.",
                "ja",
                title="ヨスガノソラ",
                cache_root=cache_root,
                opener=fallback_opener,
            )
            self.assertEqual(wiki_out, "ウィキペディアの日本語概要。")

            # 4. Complete offline failure falls back to cleaned English only when fallback_to_source=True
            def offline_opener(_req, _timeout):
                raise urllib.error.URLError("offline")

            off_out = localize_description(
                "Offline synopsis text.",
                "zh",
                title="ヨスガノソラ",
                cache_root=cache_root,
                opener=offline_opener,
            )
            self.assertEqual(off_out, "Offline synopsis text.")
            strict_off = localize_description(
                "Offline synopsis text.",
                "ja",
                title="ヨスガノソラ",
                cache_root=cache_root,
                opener=offline_opener,
                fallback_to_source=False,
            )
            self.assertEqual(strict_off, "")

            # 5. TitleMatch / ManagedGame strict language filtering & poisoned cache self-healing
            m = TitleMatch(
                official_title="ヨスガノソラ",
                vndb_id="v1194",
                description=en_out,
                descriptions={"en": en_out, "ja": ja_out, "zh": zh_out},
            )
            self.assertEqual(m.description_for("ja", strict=True), ja_out)
            self.assertEqual(m.description_for("zh", strict=True), zh_out)
            self.assertEqual(m.description_for("en", strict=True), en_out)
            m_poisoned = TitleMatch(
                official_title="Biman 5",
                vndb_id="v999",
                description=en_out,
                descriptions={"en": en_out, "ja": en_out},
            )
            self.assertEqual(m_poisoned.description_for("ja", strict=True), "")

            lib = GameLibrary(root / "library.json")
            rec = ManagedGame(
                game_id="yosuga",
                name="ヨスガノソラ",
                compat_dir=str(root / "compat"),
                exe_path=str(root / "yosuga.exe"),
                proton_compat_name="GE-Proton10-4",
                description=en_out,
                descriptions={"en": en_out, "ja": en_out, "zh": zh_out},
            )
            lib.upsert(rec)
            loaded = lib.list_games()[0]
            # Poisoned English text stored under "ja" is automatically stripped on load!
            self.assertEqual(loaded.description_for("ja", strict=True), "")
            self.assertEqual(loaded.description_for("zh", strict=True), zh_out)
            self.assertEqual(loaded.description_for("en", strict=True), en_out)

    def test_isolated_proton_dir_overlap_guard_and_vndb_zh_precedence(self) -> None:
        from galgame_manager.core.metadata import _extract_vndb_titles_by_lang
        from galgame_manager.core.models import text_matches_language
        from galgame_manager.core.patcher import _ensure_isolated_proton_game_dir

        with tempfile.TemporaryDirectory() as td:
            orig_dir = Path(td).resolve() / "StandaloneGame"
            orig_dir.mkdir()
            (orig_dir / "game.exe").write_bytes(b"MZ")
            nested_target = orig_dir / "drive_c" / "StandaloneGame"
            resolved = _ensure_isolated_proton_game_dir(nested_target, orig_dir)
            self.assertEqual(resolved, orig_dir)
            self.assertFalse(nested_target.exists())

        # Official zh-hant outranks unofficial zh-hans
        titles = _extract_vndb_titles_by_lang(
            {
                "title": "Sakura",
                "alttitle": "サクラ",
                "olang": "ja",
                "titles": [
                    {"lang": "zh-Hans", "title": "民间汉化版", "official": False, "main": False},
                    {"lang": "zh-Hant", "title": "官方繁中版", "official": True, "main": False},
                ],
            }
        )
        self.assertEqual(titles.get("zh"), "官方繁中版")

        # Short Japanese synopsis using standard Joyo kanji passes Japanese language validation
        self.assertTrue(text_matches_language("少女と出会う、静かな夏の物語。", "ja"))

    def test_metadata_helpers_respect_is_cancelled(self) -> None:
        from galgame_manager.core.metadata import (
            detect_official_title,
            fetch_portrait_cover,
            get_cached_description,
            localize_description,
        )

        calls: list[str] = []

        def counting_opener(req, timeout):
            calls.append(req.full_url)
            raise OSError("network unavailable")

        # 1. Pre-cancelled calls issue zero HTTP requests.
        matches, used = detect_official_title(
            ["Sakura", "Clannad"],
            opener=counting_opener,
            is_cancelled=lambda: True,
        )
        self.assertEqual((matches, used), ([], ""))
        self.assertEqual(calls, [])

        raw, url, path = fetch_portrait_cover(
            ["https://example.invalid/a.jpg", "https://example.invalid/b.jpg"],
            opener=counting_opener,
            is_cancelled=lambda: True,
        )
        self.assertEqual((raw, url, path), (None, "", None))
        self.assertEqual(calls, [])

        with tempfile.TemporaryDirectory() as td:
            cache_root = Path(td) / "desc_cache"
            en_text = "A story about a quiet summer town and its hidden memories."
            out = localize_description(
                en_text,
                "ja",
                title="TestTitle",
                cache_root=cache_root,
                opener=counting_opener,
                fallback_to_source=True,
                is_cancelled=lambda: True,
            )
            self.assertEqual(out, "")
            self.assertEqual(calls, [])
            self.assertEqual(get_cached_description(en_text, "ja", cache_root=cache_root), "")

            # 2. Mid-loop cancellation aborts after the first backend without trying fallbacks.
            cancelled = False

            def cancel_after_first(req, timeout):
                nonlocal cancelled
                calls.append(req.full_url)
                cancelled = True
                raise OSError("simulated timeout")

            out2 = localize_description(
                en_text,
                "ja",
                title="TestTitle",
                cache_root=cache_root,
                opener=cancel_after_first,
                fallback_to_source=True,
                is_cancelled=lambda: cancelled,
            )
            self.assertEqual(out2, "")
            self.assertEqual(len(calls), 1)
            self.assertEqual(get_cached_description(en_text, "ja", cache_root=cache_root), "")

    def test_gui_shutdown_qthread_cleanup_invariants(self) -> None:
        src_root = Path(__file__).resolve().parents[1] / "src" / "galgame_manager" / "gui"
        widgets_src = (src_root / "widgets.py").read_text(encoding="utf-8")
        mw_src = (src_root / "main_window.py").read_text(encoding="utf-8")
        app_src = (src_root / "app.py").read_text(encoding="utf-8")

        self.assertIn("def cleanup_detached_qthreads(", widgets_src)
        self.assertIn("def wait_qthreads_with_budget(", widgets_src)
        self.assertIn("def stop_qthread_gracefully(", widgets_src)
        self.assertIn("cleanup_detached_qthreads(", mw_src)
        self.assertIn("self._closing = True", mw_src)
        self.assertIn("_finalize_shutdown_qthreads(", app_src)
        self.assertIn("os._exit(rc)", app_src)

        try:
            import PySide6  # noqa: F401
        except ImportError:
            return

        # Real subprocess test: exit cleanly (rc=0, no SIGABRT) even when a detached QThread
        # remains blocked inside a long I/O wait during app shutdown.
        import subprocess
        import sys

        probe_code = """
import os, shutil, sys, tempfile, time
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
tmp_xdg = tempfile.mkdtemp(prefix="gm_shutdown_probe_")
os.environ["XDG_DATA_HOME"] = tmp_xdg
os.environ["XDG_CACHE_HOME"] = tmp_xdg
os.environ["XDG_CONFIG_HOME"] = tmp_xdg
from PySide6.QtCore import QThread, QTimer
from PySide6.QtWidgets import QApplication
from galgame_manager.gui.app import _finalize_shutdown_qthreads
from galgame_manager.gui.main_window import MainWindow
from galgame_manager.gui.widgets import (
    cleanup_detached_qthreads,
    detach_qthread,
    stop_qthread_gracefully,
    wait_qthreads_with_budget,
)

app = QApplication([])

class _FastStopWorker(QThread):
    def __init__(self):
        super().__init__()
        self._stop = False
    def stop(self):
        self._stop = True
    def run(self):
        while not self._stop:
            time.sleep(0.01)

class _StuckNetworkWorker(QThread):
    def run(self):
        time.sleep(30.0)

fast_w = _FastStopWorker()
fast_w.start()
stop_qthread_gracefully(fast_w)
assert wait_qthreads_with_budget([fast_w], timeout_ms=1000) == []

win = MainWindow()
win.show()
stuck_bg = _StuckNetworkWorker()
win._track_worker(stuck_bg)
stuck_bg.start()

stuck_detached = _StuckNetworkWorker()
stuck_detached.start()
while not (stuck_bg.isRunning() and stuck_detached.isRunning()):
    time.sleep(0.005)
detach_qthread(stuck_detached)

QTimer.singleShot(30, win.close)
rc = app.exec()
assert win._closing is True
stragglers = _finalize_shutdown_qthreads(win, timeout_ms=150)
assert len(stragglers) == 2, f"expected 2 stragglers, got {len(stragglers)}"
shutil.rmtree(tmp_xdg, ignore_errors=True)
os._exit(rc)
"""
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        proc = subprocess.run(
            [sys.executable, "-c", probe_code],
            env=env,
            capture_output=True,
            text=True,
            timeout=20.0,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr!r} stdout={proc.stdout!r}")


if __name__ == "__main__":
    unittest.main()
