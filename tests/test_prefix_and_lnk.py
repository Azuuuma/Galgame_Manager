"""Tests for Wine prefix helpers, atomic swap, .reg diff/encoding, .lnk, and autorun."""

from __future__ import annotations

import os
import struct
import tempfile
import unittest
from pathlib import Path

from galgame_manager.core.lnk_parser import (
    FLAG_HAS_LINK_INFO,
    LINKINFO_VOLUME_ID_AND_LOCAL_BASE_PATH,
    LNK_CLSID,
    LNK_HEADER_SIZE,
    parse_lnk_target,
)
from galgame_manager.core.models import DiscImage, MountedDisc, ProtonTool, RunnerBackend
from galgame_manager.core.mounter import build_merged_slot, find_installer_candidates, parse_autorun_inf
from galgame_manager.core.prefix import (
    PrefixSnapshot,
    _iter_ttc_face_offsets,
    _read_sfnt_face_tables,
    _read_sfnt_family_name,
    build_cdrom_reg_text,
    build_cjk_ui_alias_ttc,
    build_dpi_reg_text,
    detect_installed_game_dir,
    export_reg_diff,
    locate_proton_game_dir,
    merge_reg_files,
    normalize_drive_c_path,
    write_utf16le_reg,
    normalize_reg_file,
    parse_wine_reg,
    prepare_japanese_fonts,
    read_prefix_dpi,
    set_wine_drive_symlink,
    verify_reg_imported,
    windows_path_to_unix,
    wine_value_to_standard_reg,
)


def build_synthetic_lnk(target_path: str) -> bytes:
    hdr = bytearray(LNK_HEADER_SIZE)
    struct.pack_into("<I", hdr, 0, LNK_HEADER_SIZE)
    hdr[4:20] = LNK_CLSID
    struct.pack_into("<I", hdr, 20, FLAG_HAS_LINK_INFO)

    ansi_bytes = target_path.encode("cp932", errors="replace") + b"\x00"
    uni_bytes = target_path.encode("utf-16-le") + b"\x00\x00"
    vol_id = struct.pack("<IIII", 16, 3, 0, 0)
    li_hdr_size = 0x24
    vol_off = li_hdr_size
    ansi_off = vol_off + len(vol_id)
    common_off = ansi_off + len(ansi_bytes) - 1  # points to NUL
    uni_off = ansi_off + len(ansi_bytes)
    common_uni_off = uni_off + len(uni_bytes) - 2
    li_body = vol_id + ansi_bytes + uni_bytes
    li_size = li_hdr_size + len(li_body)
    li_hdr = struct.pack(
        "<IIIIIIIII",
        li_size,
        li_hdr_size,
        LINKINFO_VOLUME_ID_AND_LOCAL_BASE_PATH,
        vol_off,
        ansi_off,
        0,
        common_off,
        uni_off,
        common_uni_off,
    )
    return bytes(hdr + li_hdr + li_body)


class PrefixAndLnkTests(unittest.TestCase):
    def test_atomic_drive_symlink_and_stale_device_removal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pfx = root / "pfx"
            dos = pfx / "dosdevices"
            dos.mkdir(parents=True)
            d1 = root / "slot1"
            d2 = root / "slot2"
            d1.mkdir()
            d2.mkdir()
            os.symlink("/dev/loop9", dos / "d::")

            set_wine_drive_symlink(pfx, "d", d1)
            self.assertEqual(os.readlink(dos / "d:"), str(d1))
            self.assertFalse((dos / "d::").exists())

            set_wine_drive_symlink(pfx, "D:", d2)
            self.assertEqual(os.readlink(dos / "d:"), str(d2))

    def test_normalize_reg_shift_jis_and_export_diff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            src = d / "jp.reg"
            src.write_bytes(
                'REGEDIT4\r\n\r\n[HKEY_CURRENT_USER\\Software\\LEAF]\r\n"Title"="ホワイトアルバム2"\r\n'.encode(
                    "cp932"
                )
            )
            dst = normalize_reg_file(src, d / "out.reg")
            raw = dst.read_bytes()
            self.assertTrue(raw.startswith(b"\xff\xfe"))
            decoded = raw.decode("utf-16")
            self.assertIn("Windows Registry Editor Version 5.00", decoded)
            self.assertIn("ホワイトアルバム2", decoded)

            # Strict text decoding rejects invalid binary or malformed UTF-8 BOM instead of silently using latin-1
            from galgame_manager.core.utils import decode_text_bytes

            bad_reg = d / "corrupt.reg"
            bad_reg.write_bytes(b"\xef\xbb\xbf\xff\xfe\xfd")
            self.assertIsNone(decode_text_bytes(b"\xef\xbb\xbf\xff\xfe\xfd", strict=True))
            self.assertIsNone(decode_text_bytes(b"\x81\x00\xff\xfe\x80", strict=True))
            with self.assertRaises(ValueError):
                normalize_reg_file(bad_reg, d / "corrupt_out.reg")

            u_before = d / "u1.reg"
            u_after = d / "u2.reg"
            u_before.write_text(
                'WINE REGISTRY Version 2\n[Software\\\\Keep] 123 #time=1a\n"A"="1"\n',
                encoding="utf-8",
            )
            u_after.write_text(
                'WINE REGISTRY Version 2\n'
                '[Software\\\\Keep] 123 #time=1a\n"A"="1"\n'
                '[Software\\\\LEAF\\\\WA2] 456 #time=2b\n'
                '@="default"\n'
                '"InstallDir"="C:\\\\LEAF\\\\WA2"\n'
                '"Bin"=hex:01,02,\\\n  03,04\n',
                encoding="utf-8",
            )
            snap1 = PrefixSnapshot(set(), set(), parse_wine_reg(u_before), {})
            snap2 = PrefixSnapshot(set(), set(), parse_wine_reg(u_after), {})
            diff_path = d / "diff.reg"
            cnt = export_reg_diff(snap1, snap2, diff_path)
            self.assertEqual(cnt, 3)
            diff_txt = diff_path.read_bytes().decode("utf-16")
            self.assertIn("[HKEY_CURRENT_USER\\Software\\LEAF\\WA2]", diff_txt)
            self.assertNotIn("Software\\Keep", diff_txt)
            self.assertIn("03,04", diff_txt)

    def test_prepare_japanese_fonts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            font_src = d / "fonts"
            font_src.mkdir()
            (font_src / "NotoSansCJK-Regular.ttc").write_bytes(b"FAKEFONT1")
            (font_src / "NotoSansCJK-Bold.ttc").write_bytes(b"FAKEFONT1B")
            (font_src / "NotoSerifCJK-Regular.ttc").write_bytes(b"FAKEFONT2")

            # 1. Bare prefix (no Proton msgothic.ttc / micross.ttf):
            #    Wine built-in fonts (Tahoma/Arial/Courier New/MS Sans Serif) must NOT be in
            #    FontSubstitutes (which disables Wine FontLink\SystemLink and produces tofu boxes),
            #    while missing faces (MS Shell Dlg, Segoe UI, MS Gothic, MS Mincho) are substituted.
            pfx = d / "pfx"
            reg = prepare_japanese_fonts(pfx, d / "fonts.reg", extra_font_dirs=[font_src])
            self.assertIsNotNone(reg)
            assert reg is not None
            txt = reg.read_bytes().decode("utf-16")
            self.assertIn(r"[HKEY_LOCAL_MACHINE\Software\Microsoft\Windows NT\CurrentVersion\Fonts]", txt)
            self.assertIn('"Noto Sans CJK JP (TrueType)"="NotoSansCJK-Regular.ttc"', txt)
            self.assertIn('"Noto Sans Mono CJK JP (TrueType)"="NotoSansCJK-Regular.ttc"', txt)
            self.assertIn('"Noto Serif CJK JP (TrueType)"="NotoSerifCJK-Regular.ttc"', txt)
            subst_section = txt.split(r"[HKEY_LOCAL_MACHINE\Software\Microsoft\Windows NT\CurrentVersion\FontSubstitutes]", 1)[1].split("\r\n\r\n[", 1)[0]
            self.assertIn('"MS Gothic"="Noto Sans CJK JP"', subst_section)
            self.assertIn('"MS Mincho"="Noto Serif CJK JP"', subst_section)
            self.assertIn('"MS Shell Dlg"="Noto Sans CJK JP"', subst_section)
            self.assertIn('"MS Shell Dlg 2"="Noto Sans CJK JP"', subst_section)
            self.assertIn('"Segoe UI"="Noto Sans CJK JP"', subst_section)
            # Built-in Wine faces are cleared (=-) instead of substituted so SystemLink stays active
            self.assertIn('"Tahoma"=-', subst_section)
            self.assertIn('"Tahoma,0"=-', subst_section)
            self.assertIn('"Tahoma,128"=-', subst_section)
            self.assertIn('"Arial"=-', subst_section)
            self.assertIn('"MS Sans Serif"=-', subst_section)
            self.assertIn('"Courier New"=-', subst_section)
            self.assertNotIn('"Tahoma"="Noto Sans CJK JP"', subst_section)
            self.assertNotIn('"Arial"="Noto Sans CJK JP"', subst_section)
            self.assertNotIn('"Courier New"="Noto Sans Mono CJK JP"', subst_section)
            self.assertIn(r"[HKEY_LOCAL_MACHINE\Software\Microsoft\Windows NT\CurrentVersion\FontLink\SystemLink]", txt)
            self.assertIn('"Tahoma"=hex(7):', txt)
            self.assertIn('"Arial"=hex(7):', txt)
            self.assertIn('"Courier New"=hex(7):', txt)
            self.assertIn('"MS Sans Serif"=hex(7):', txt)
            repl_section = txt.split(r"[HKEY_CURRENT_USER\Software\Wine\Fonts\Replacements]", 1)[1].split("\r\n\r\n[", 1)[0]
            self.assertIn('"Tahoma"=-', repl_section)
            self.assertIn('"Arial"=-', repl_section)
            self.assertIn('"Courier New"=-', repl_section)
            self.assertIn('"Segoe UI"="Noto Sans CJK JP"', repl_section)
            self.assertTrue((pfx / "drive_c" / "windows" / "Fonts" / "NotoSansCJK-Regular.ttc").is_file())
            self.assertTrue((pfx / "drive_c" / "windows" / "Fonts" / "NotoSansCJK-Bold.ttc").is_file())

            # 2. Proton-like prefix with msgothic.ttc & micross.ttf already installed:
            #    MS Gothic / MS PGothic / MS UI Gothic / Microsoft Sans Serif must NOT be
            #    substituted either, otherwise Proton's MSGOTHIC.TTC,MS UI Gothic SystemLink fails.
            pfx_proton = d / "pfx_proton"
            p_fonts = pfx_proton / "drive_c" / "windows" / "Fonts"
            p_fonts.mkdir(parents=True)
            for fname in ("tahoma.ttf", "arial.ttf", "cour.ttf", "micross.ttf", "msgothic.ttc"):
                (p_fonts / fname).write_bytes(b"FAKE")
            reg_p = prepare_japanese_fonts(pfx_proton, d / "fonts_proton.reg", extra_font_dirs=[font_src])
            self.assertIsNotNone(reg_p)
            assert reg_p is not None
            txt_p = reg_p.read_bytes().decode("utf-16")
            subst_p = txt_p.split(r"[HKEY_LOCAL_MACHINE\Software\Microsoft\Windows NT\CurrentVersion\FontSubstitutes]", 1)[1].split("\r\n\r\n[", 1)[0]
            self.assertIn('"MS UI Gothic"=-', subst_p)
            self.assertIn('"MS Gothic"=-', subst_p)
            self.assertIn('"MS PGothic"=-', subst_p)
            self.assertIn('"Microsoft Sans Serif"=-', subst_p)
            self.assertNotIn('"MS UI Gothic"="Noto Sans CJK JP"', subst_p)
            self.assertIn('"MSGothic"="MS Gothic"', subst_p)
            self.assertIn('"MS Shell Dlg"="Noto Sans CJK JP"', subst_p)
            self.assertIn('"Meiryo"="Noto Sans CJK JP"', subst_p)
            self.assertIn('"Microsoft Sans Serif"=hex(7):', txt_p)

    def test_build_cjk_ui_alias_ttc_deduplicates_tables_and_matches_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            # Construct a minimal valid OpenType SFNT font with a large bulk glyph table
            head = bytearray(54)
            struct.pack_into(">II", head, 0, 0x00010000, 0x00020000)
            struct.pack_into(">I", head, 12, 0x5F0F3CF5)
            struct.pack_into(">H", head, 18, 1000)  # unitsPerEm = 1000
            os2 = bytearray(86)
            struct.pack_into(">HH", os2, 74, 1160, 288)
            hhea = bytearray(36)
            struct.pack_into(">hhh", hhea, 4, 1160, -288, 0)
            bulk_cff = b"CFF_PAYLOAD_" * 4096  # ~48 KB shared across all aliased faces
            name_tbl = struct.pack(">HHH", 0, 0, 6)

            tables = [
                (b"CFF ", bulk_cff),
                (b"OS/2", bytes(os2)),
                (b"head", bytes(head)),
                (b"hhea", bytes(hhea)),
                (b"name", name_tbl),
            ]
            hdr = struct.pack(">4sHHHH", b"OTTO", len(tables), 64, 2, 16)
            off = 12 + len(tables) * 16
            dirs = []
            bodies = []
            for tag, raw in tables:
                dirs.append(struct.pack(">4sIII", tag, 0, off, len(raw)))
                pad = (4 - (len(raw) % 4)) % 4
                bodies.append(raw + b"\x00" * pad)
                off += len(raw) + pad
            src_font = d / "src.otf"
            src_font.write_bytes(hdr + b"".join(dirs) + b"".join(bodies))

            out_ttc = d / "ui_alias.ttc"
            ok = build_cjk_ui_alias_ttc(
                src_font,
                out_ttc,
                [
                    (0, "Tahoma", "Regular", 2049 / 2048, 423 / 2048),
                    (0, "Arial", "Regular", 1854 / 2048, 434 / 2048),
                    (0, "Courier New", "Regular", 1705 / 2048, 615 / 2048),
                    (0, "Microsoft Sans Serif", "Regular", 2049 / 2048, 423 / 2048),
                ],
            )
            self.assertTrue(ok)
            raw_ttc = out_ttc.read_bytes()
            self.assertEqual(raw_ttc[:4], b"ttcf")
            # Shared CFF payload must NOT be duplicated 4x
            self.assertLess(len(raw_ttc), len(bulk_cff) * 2)

            face_offsets = _iter_ttc_face_offsets(raw_ttc)
            self.assertEqual(len(face_offsets), 4)
            families: list[str] = []
            for foff in face_offsets:
                parsed = _read_sfnt_face_tables(raw_ttc, foff)
                self.assertIsNotNone(parsed)
                assert parsed is not None
                _sfnt, ftables = parsed
                rev = struct.unpack_from(">I", ftables[b"head"], 4)[0]
                self.assertEqual(rev, 0x00640000)
                families.append(_read_sfnt_family_name(ftables[b"name"]))
            self.assertEqual(families, ["Tahoma", "Arial", "Courier New", "Microsoft Sans Serif"])

            # Verify Tahoma vertical metrics match Windows Tahoma ratio (winA=1000, winD=207 at upem=1000)
            tahoma_parsed = _read_sfnt_face_tables(raw_ttc, face_offsets[0])
            assert tahoma_parsed is not None
            win_a, win_d = struct.unpack_from(">HH", tahoma_parsed[1][b"OS/2"], 74)
            self.assertEqual((win_a, win_d), (1000, 207))

    def test_lnk_parser_and_windows_path_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            lnk = d / "WA2.lnk"
            lnk.write_bytes(build_synthetic_lnk(r"C:\LEAF\白色相簿2\WA2.exe"))
            self.assertEqual(parse_lnk_target(lnk), r"C:\LEAF\白色相簿2\WA2.exe")

            pfx = d / "pfx"
            exe = pfx / "drive_c" / "leaf" / "白色相簿2" / "wa2.exe"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"MZ")
            self.assertEqual(windows_path_to_unix(pfx, r"C:\LEAF\白色相簿2\WA2.exe"), exe.resolve())
            self.assertEqual(
                windows_path_to_unix(pfx, r"C:\LEAF\.\白色相簿2\..\白色相簿2\WA2.exe"),
                exe.resolve(),
            )
            self.assertEqual(
                windows_path_to_unix(pfx, r"C:\..\..\LEAF\白色相簿2\WA2.exe"),
                exe.resolve(),
            )

            # LinkInfo LocalBasePath + CommonPathSuffix without boundary slash inserts backslash
            base_b = b"C:\\GameDir\x00"
            suffix_b = b"bin\\start.exe\x00"
            vol_id = struct.pack("<IIII", 16, 3, 0, 0)
            li_hdr_size = 0x1C
            li_body = vol_id + base_b + suffix_b
            li_hdr = struct.pack(
                "<IIIIIII",
                li_hdr_size + len(li_body),
                li_hdr_size,
                LINKINFO_VOLUME_ID_AND_LOCAL_BASE_PATH,
                li_hdr_size,
                li_hdr_size + len(vol_id),
                0,
                li_hdr_size + len(vol_id) + len(base_b),
            )
            hdr2 = bytearray(LNK_HEADER_SIZE)
            struct.pack_into("<I", hdr2, 0, LNK_HEADER_SIZE)
            hdr2[4:20] = LNK_CLSID
            struct.pack_into("<I", hdr2, 20, FLAG_HAS_LINK_INFO)
            lnk_joined = d / "joined.lnk"
            lnk_joined.write_bytes(bytes(hdr2 + li_hdr + li_body))
            self.assertEqual(parse_lnk_target(lnk_joined), r"C:\GameDir\bin\start.exe")

            # Relative path + working dir fallback when LinkInfo is absent
            from galgame_manager.core.lnk_parser import (
                FLAG_HAS_RELATIVE_PATH,
                FLAG_HAS_WORKING_DIR,
                FLAG_IS_UNICODE,
            )

            def _pack_u16(s: str) -> bytes:
                return struct.pack("<H", len(s)) + s.encode("utf-16-le")

            hdr3 = bytearray(LNK_HEADER_SIZE)
            struct.pack_into("<I", hdr3, 0, LNK_HEADER_SIZE)
            hdr3[4:20] = LNK_CLSID
            struct.pack_into("<I", hdr3, 20, FLAG_HAS_RELATIVE_PATH | FLAG_HAS_WORKING_DIR | FLAG_IS_UNICODE)
            lnk_rel = d / "rel.lnk"
            lnk_rel.write_bytes(bytes(hdr3) + _pack_u16(r"bin\game.exe") + _pack_u16(r"C:\Games\MyVN"))
            self.assertEqual(parse_lnk_target(lnk_rel), r"C:\Games\MyVN\bin\game.exe")

    def test_autorun_and_merged_slot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            disc1 = d / "d1"
            disc2 = d / "d2"
            (disc1 / "Install").mkdir(parents=True)
            (disc1 / "Install" / "Setup.exe").write_bytes(b"MZ")
            (disc1 / "dxsetup.exe").write_bytes(b"MZ")
            (disc1 / "data1.cab").write_bytes(b"D1")
            (disc1 / "README.TXT").write_bytes(b"R1")
            (disc1 / "AUTORUN.INF").write_bytes(
                '; コメント\r\n[AutoRun]\r\nopen="Install\\setup.exe" /lang=jp\r\n'.encode("cp932")
            )
            self.assertEqual(parse_autorun_inf(disc1), "Install/Setup.exe")
            cands = find_installer_candidates(disc1)
            self.assertEqual(cands[0].relative_path, "Install/Setup.exe")
            self.assertEqual(cands[0].windows_path, r"D:\Install\Setup.exe")

            disc2.mkdir()
            (disc2 / "data2.cab").write_bytes(b"D2")
            (disc2 / "readme.txt").write_bytes(b"R2")

            dummy_img = DiscImage(primary_path=d / "x.iso", data_files=[d / "x.iso"])
            md1 = MountedDisc(1, dummy_img, disc1, disc1, "VOL_1", "udisks")
            md2 = MountedDisc(2, dummy_img, disc2, disc2, "VOL_2", "udisks")
            merged, conflicts = build_merged_slot([md1, md2], d / "merged")
            self.assertTrue((merged / "data1.cab").is_symlink())
            self.assertTrue((merged / "data2.cab").is_symlink())
            self.assertEqual((merged / "README.TXT").read_bytes(), b"R1")
            self.assertEqual(conflicts, ["readme.txt"])
            self.assertEqual((merged / ".windows-label").read_text(encoding="utf-8"), "VOL_1")

    def test_dpi_reg_detect_game_dir_and_rewrite_reg(self) -> None:
        dpi_txt = build_dpi_reg_text(288, high_dpi_exes=[r"D:\setup.exe"])
        self.assertIn('"LogPixels"=dword:00000120', dpi_txt)
        self.assertEqual(dpi_txt.count("LogPixels"), 3)
        self.assertIn('"FontSmoothing"="2"', dpi_txt)
        self.assertIn('"FontSmoothingType"=dword:00000002', dpi_txt)
        self.assertIn('@="~ HIGHDPIAWARE"', dpi_txt)
        self.assertIn('"D:\\\\setup.exe"="~ HIGHDPIAWARE"', dpi_txt)

        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            dc = d / "drive_c"
            pf = dc / "Program Files (x86)"
            pf.mkdir(parents=True)
            before = PrefixSnapshot(set(), set(), {}, {}, dirs={dc, pf})

            # Normal game dir
            exe1 = pf / "Key" / "AB_1ST" / "SiglusEngine.exe"
            exe1.parent.mkdir(parents=True)
            exe1.write_bytes(b"MZ")
            self.assertEqual(detect_installed_game_dir(dc, exe1, before), exe1.parent.resolve())

            # Nested bin/ subdir promotes to parent game folder
            exe2 = pf / "Studio" / "MyGame" / "bin" / "game.exe"
            exe2.parent.mkdir(parents=True)
            exe2.write_bytes(b"MZ")
            self.assertEqual(detect_installed_game_dir(dc, exe2, before), (pf / "Studio" / "MyGame").resolve())

            # Protected root returns None
            exe3 = pf / "loose.exe"
            exe3.write_bytes(b"MZ")
            self.assertIsNone(detect_installed_game_dir(dc, exe3, before))

            # Wine str(2): conversion + path rewrite to UTF-16LE hex(2)
            std_v, rw = wine_value_to_standard_reg(
                'str(2):"C:\\\\Program Files (x86)\\\\Key\\\\AB_1ST\\\\bin"',
                old_win_dir=r"C:\Program Files (x86)\Key\AB_1ST",
                new_win_dir=r"Z:\home\deck\Documents\Galgame\AB_1ST",
            )
            self.assertEqual(rw, 1)
            self.assertTrue(std_v.startswith("hex(2):"))
            decoded_bytes = bytes(int(h, 16) for h in std_v[len("hex(2):") :].split(","))
            self.assertEqual(decoded_bytes.decode("utf-16-le").rstrip("\x00"), r"Z:\home\deck\Documents\Galgame\AB_1ST\bin")

            # Verify build_dpi_reg_text(96) clears the AppCompatFlags default scaling override
            dpi_96 = build_dpi_reg_text(96)
            self.assertIn('"LogPixels"=dword:00000060', dpi_96)
            self.assertIn("@=-", dpi_96)

            # Multi-line Wine REG_SZ is exported as UTF-16LE hex(1) so regedit.exe imports it cleanly
            ml_val, ml_rw = wine_value_to_standard_reg('"Line1\\nLine2"')
            self.assertEqual(ml_rw, 0)
            self.assertTrue(ml_val.startswith("hex(1):"))
            ml_bytes = bytes(int(h, 16) for h in ml_val[len("hex(1):") :].split(","))
            self.assertEqual(ml_bytes.decode("utf-16-le").rstrip("\x00"), "Line1\nLine2")

            # read_prefix_dpi & verify_reg_imported & noise filtering
            pfx = d / "pfx_dpi"
            pfx.mkdir()
            (pfx / "user.reg").write_text(
                'WINE REGISTRY Version 2\n[Control Panel\\\\Desktop] 1\n"LogPixels"=dword:00000120\n',
                encoding="utf-8",
            )
            self.assertEqual(read_prefix_dpi(pfx), 288)
            s_before = PrefixSnapshot(set(), set(), {}, {})
            s_after = PrefixSnapshot(
                set(),
                set(),
                {
                    "Software\\\\Wine\\\\MenuFiles": {'"x"': '"1"'},
                    "Software\\\\Key\\\\AB": {'"Dir"': '"C:\\\\Program Files (x86)\\\\Key\\\\AB_1ST"'},
                },
                {},
            )
            clean_reg = d / "clean.reg"
            n_exp = export_reg_diff(s_before, s_after, clean_reg, filter_noise=True)
            self.assertEqual(n_exp, 1)
            self.assertEqual(verify_reg_imported(pfx, clean_reg), (0, 1))
            with (pfx / "user.reg").open("a", encoding="utf-8") as f:
                f.write('[Software\\\\Key\\\\AB] 2\n"Dir"="Z:\\\\x"\n')
            self.assertEqual(verify_reg_imported(pfx, clean_reg), (1, 1))

    def test_drive_c_normalization_and_proton_game_dir_search(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            compat = root / "compatdata" / "3956168641"
            pfx = compat / "pfx"
            game_in_drive_c = pfx / "drive_c" / "Program Files (x86)" / "Sphere" / "ヨスガノソラ"
            game_in_drive_c.mkdir(parents=True)
            (game_in_drive_c / "yosuga.exe").write_bytes(b"MZ")
            (pfx / "dosdevices").mkdir(parents=True)
            os.symlink("../drive_c", pfx / "dosdevices" / "c:")
            # Noise system dir should be ignored during smart scan
            (pfx / "drive_c" / "windows" / "system32").mkdir(parents=True)
            (pfx / "drive_c" / "windows" / "system32" / "notepad.exe").write_bytes(b"MZ")

            # 1. dosdevices/c: -> drive_c normalization
            wrong_path = pfx / "dosdevices" / "c:" / "Program Files (x86)" / "Sphere" / "ヨスガノソラ"
            self.assertEqual(normalize_drive_c_path(wrong_path), game_in_drive_c)

            # 2. windows_path_to_unix prefers pfx/drive_c over dosdevices/c:
            unix_exe = windows_path_to_unix(pfx, r"C:\Program Files (x86)\Sphere\ヨスガノソラ\yosuga.exe")
            self.assertEqual(unix_exe, game_in_drive_c / "yosuga.exe")
            self.assertNotIn("dosdevices", str(unix_exe))

            # 3. locate_proton_game_dir finds via old_install_rel
            found_rel = locate_proton_game_dir(
                compat,
                old_install_rel="Program Files (x86)/Sphere/ヨスガノソラ",
            )
            self.assertEqual(found_rel, game_in_drive_c)

            # 4. locate_proton_game_dir finds via smart drive_c scan when metadata is absent
            found_scan = locate_proton_game_dir(compat, game_name="ヨスガノソラ")
            self.assertEqual(found_scan, game_in_drive_c)

    def test_merge_reg_files_and_proton_perf_env_defaults(self) -> None:
        from galgame_manager.core.proton import ProtonRunner

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            r1 = write_utf16le_reg(build_dpi_reg_text(144), root / "dpi.reg")
            r2 = write_utf16le_reg(build_cdrom_reg_text(["d", "e"]), root / "cdrom.reg")
            r3 = root / "sjis.reg"
            r3.write_bytes(
                'REGEDIT4\r\n\r\n[HKEY_CURRENT_USER\\Software\\Sphere]\r\n"Title"="ヨスガノソラ"\r\n'.encode("cp932")
            )
            merged = merge_reg_files([r1, r2, r3], root / "combined.reg")
            text = merged.read_bytes().decode("utf-16")
            self.assertEqual(text.count("Windows Registry Editor Version 5.00"), 1)
            self.assertIn('"LogPixels"=dword:00000090', text)
            self.assertIn('"d:"="cdrom"', text)
            self.assertIn('"e:"="cdrom"', text)
            self.assertIn('"Title"="ヨスガノソラ"', text)

            proton_dir = root / "proton"
            proton_dir.mkdir()
            proton_script = proton_dir / "proton"
            proton_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            tool = ProtonTool("GE-Proton10-4", "GE-Proton10-4", proton_dir, proton_script)
            runner = ProtonRunner(steam_root=root / "Steam", backend=RunnerBackend.STEAM_PROTON)
            _, env = runner.build_command(tool, root / "compat", ["setup.exe"])
            self.assertEqual(env.get("WINEDEBUG"), "-all")
            self.assertEqual(env.get("DXVK_LOG_LEVEL"), "none")
            self.assertEqual(env.get("VKD3D_DEBUG"), "none")
            self.assertEqual(env.get("MANGOHUD"), "0")
            self.assertEqual(env.get("ENABLE_VKBASALT"), "0")

            _, env_override = runner.build_command(
                tool,
                root / "compat",
                ["setup.exe"],
                installer_mode=True,
                extra_env={"WINEDEBUG": "+loaddll"},
            )
            self.assertEqual(env_override.get("WINEDEBUG"), "+loaddll")
            self.assertEqual(env_override.get("PROTON_ENABLE_NVAPI"), "0")
            self.assertEqual(env_override.get("PROTON_DISABLE_LSTEAMCLIENT"), "1")
            self.assertEqual(env_override.get("PROTONFIXES_DISABLE"), "1")
            self.assertIn("winemenubuilder.exe=d", env_override.get("WINEDLLOVERRIDES", ""))
            self.assertIn("mscoree,mshtml=", env_override.get("WINEDLLOVERRIDES", ""))
            if os.path.exists("/dev/ntsync"):
                self.assertEqual(env_override.get("PROTON_USE_NTSYNC"), "1")

            # Native Wayland driver is automatically enabled on Wayland sessions during install
            old_wd = os.environ.get("WAYLAND_DISPLAY")
            os.environ["WAYLAND_DISPLAY"] = "wayland-0"
            try:
                _, env_wl = runner.build_command(tool, root / "compat", ["setup.exe"], installer_mode=True)
                self.assertEqual(env_wl.get("PROTON_ENABLE_WAYLAND"), "1")
            finally:
                if old_wd is None:
                    os.environ.pop("WAYLAND_DISPLAY", None)
                else:
                    os.environ["WAYLAND_DISPLAY"] = old_wd

            # Existing WINEDLLOVERRIDES is merged without losing user DLL overrides
            old_wdo = os.environ.get("WINEDLLOVERRIDES")
            os.environ["WINEDLLOVERRIDES"] = "quartz=n,b;mshtml=n"
            try:
                _, env_merged = runner.build_command(
                    tool,
                    root / "compat",
                    ["setup.exe"],
                    installer_mode=True,
                )
                merged_wdo = env_merged.get("WINEDLLOVERRIDES", "")
                self.assertIn("quartz=n,b", merged_wdo)
                self.assertIn("mshtml=n", merged_wdo)
                self.assertIn("winemenubuilder.exe=d", merged_wdo)
                self.assertIn("mscoree=", merged_wdo)
                self.assertNotIn("mscoree,mshtml=", merged_wdo)
            finally:
                if old_wdo is None:
                    os.environ.pop("WINEDLLOVERRIDES", None)
                else:
                    os.environ["WINEDLLOVERRIDES"] = old_wdo

    def test_decode_legacy_wine_escapes_preserves_windows_paths(self) -> None:
        from galgame_manager.core.prefix import decode_legacy_wine_escapes_in_reg

        reg = (
            "[Software\\XFace\\Game] 100\n"
            '"Dir"="C:\\\\XFace\\\\\\x3042\\x3044"\n'
            '"Ascii"="\\x0041"\n'
        )
        decoded = decode_legacy_wine_escapes_in_reg(reg)
        self.assertIn("[Software\\XFace\\Game]", decoded)
        self.assertIn("C:\\\\XFace\\\\あい", decoded)
        self.assertIn("\\x0041", decoded)


if __name__ == "__main__":
    unittest.main()
