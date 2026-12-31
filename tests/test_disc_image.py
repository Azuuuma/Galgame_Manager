"""Tests for disc image pairing, sector detection, label reading, and ISO conversion."""

from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from galgame_manager.core.disc_image import (
    ConversionCancelled,
    MDS_MAGIC,
    convert_to_iso,
    inspect_disc_image,
    normalize_disc_inputs,
    parse_mds,
)


def make_iso_sector(vd_type: int, ident: bytes, label: str = "", joliet: bool = False) -> bytes:
    sec = bytearray(2048)
    sec[0] = vd_type
    sec[1:6] = ident
    sec[6] = 1
    if vd_type == 1 and label:
        raw = label.encode("ascii")[:32].ljust(32, b" ")
        sec[40:72] = raw
    elif vd_type == 2 and joliet:
        sec[88:91] = b"%/@"
        raw = label.encode("utf-16-be")[:32].ljust(32, b"\x00")
        sec[40:72] = raw
    return bytes(sec)


def wrap_sectors(logical_sectors: dict[int, bytes], total_lba: int, sector_size: int, data_offset: int, pre_skip: int = 0) -> bytes:
    buf = bytearray(pre_skip + total_lba * sector_size)
    for lba, data in logical_sectors.items():
        assert len(data) == 2048
        pos = pre_skip + lba * sector_size + data_offset
        buf[pos : pos + 2048] = data
    return bytes(buf)


def make_mds(media_code: int = 0x10, sector_size: int = 2048) -> bytes:
    # Header (0x58) + 1 session (0x18) + 1 track (0x50)
    hdr = bytearray(0x58)
    hdr[0:16] = MDS_MAGIC
    hdr[16] = 1
    hdr[17] = 3
    struct.pack_into("<HH", hdr, 0x12, media_code, 1)
    struct.pack_into("<I", hdr, 0x50, 0x58)

    sess = bytearray(0x18)
    struct.pack_into("<BB", sess, 0x0A, 1, 0)  # num_all_blocks=1, num_nontrack=0
    struct.pack_into("<I", sess, 0x14, 0x58 + 0x18)

    track = bytearray(0x50)
    struct.pack_into("<H", track, 0x10, sector_size)
    return bytes(hdr + sess + track)


def make_udf_pvd(label: str, utf16: bool = True) -> bytes:
    sec = bytearray(2048)
    struct.pack_into("<H", sec, 0, 1)  # TagID = PVD
    dstr = bytearray(32)
    if utf16:
        enc = label.encode("utf-16-be")[:30]
        dstr[0] = 16
        dstr[1 : 1 + len(enc)] = enc
        dstr[31] = 1 + len(enc)
    else:
        enc = label.encode("latin-1")[:30]
        dstr[0] = 8
        dstr[1 : 1 + len(enc)] = enc
        dstr[31] = 1 + len(enc)
    sec[24:56] = dstr
    return bytes(sec)


def make_udf_avdp(vds_loc: int = 257, vds_len: int = 2048 * 4) -> bytes:
    sec = bytearray(2048)
    struct.pack_into("<H", sec, 0, 2)  # TagID = AVDP
    struct.pack_into("<II", sec, 16, vds_len, vds_loc)
    return bytes(sec)


class DiscImageTests(unittest.TestCase):
    def test_standard_iso_with_joliet_label(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "game.iso"
            sectors = {
                16: make_iso_sector(1, b"CD001", "GAME_ASCII"),
                17: make_iso_sector(2, b"CD001", "白色相簿2", joliet=True),
                18: make_iso_sector(255, b"CD001"),
            }
            p.write_bytes(wrap_sectors(sectors, 20, 2048, 0))
            img = inspect_disc_image([p])
            self.assertTrue(img.can_direct_mount)
            self.assertIsNotNone(img.layout)
            assert img.layout is not None
            self.assertEqual(img.layout.filesystem, "ISO9660")
            self.assertEqual(img.layout.sector_size, 2048)
            self.assertEqual(img.volume_label, "白色相簿2")

    def test_dvd_mdf_mds_udf_bridge_direct_mount(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            mds = d / "WA2_Disc1.mds"
            mdf = d / "WA2_Disc1.mdf"
            mds.write_bytes(make_mds(0x10, 2048))
            sectors = {
                16: make_iso_sector(1, b"CD001", "WA2_D1"),
                17: make_iso_sector(0, b"BEA01"),
                18: make_iso_sector(0, b"NSR02"),
                256: make_udf_avdp(257),
                257: make_udf_pvd("WA2_DISC1_UDF", utf16=True),
            }
            mdf.write_bytes(wrap_sectors(sectors, 260, 2048, 0))

            info = parse_mds(mds)
            self.assertIsNotNone(info)
            assert info is not None
            self.assertEqual(info.media_type, "DVD-ROM")
            self.assertEqual(info.sector_size, 2048)

            # Passing both .mds and .mdf deduplicates into 1 disc
            discs = normalize_disc_inputs([mds, mdf])
            self.assertEqual(len(discs), 1)
            disc = discs[0]
            self.assertTrue(disc.can_direct_mount)
            self.assertEqual(disc.descriptor_path, mds.resolve())
            assert disc.layout is not None
            self.assertEqual(disc.layout.filesystem, "ISO9660+UDF")
            self.assertEqual(disc.volume_label, "WA2_DISC1_UDF")

    def test_raw_2352_mdf_and_2448_mdf_conversion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            pvd = make_iso_sector(1, b"CD001", "OLD_CD_GAME")
            payload_sec = b"HELLO_GALGAME_DATA" + bytes(2048 - 18)
            for sec_size, off, ext_name in [(2352, 16, "m1.mdf"), (2448, 24, "m2.mdf")]:
                mdf = d / ext_name
                mds = mdf.with_suffix(".mds")
                mds.write_bytes(make_mds(0x00, sec_size))
                mdf.write_bytes(wrap_sectors({16: pvd, 19: payload_sec}, 22, sec_size, off))

                img = inspect_disc_image([mdf], mds)
                self.assertFalse(img.can_direct_mount)
                self.assertEqual(img.volume_label, "OLD_CD_GAME")
                assert img.layout is not None
                self.assertEqual(img.layout.sector_size, sec_size)
                self.assertEqual(img.layout.data_offset, off)

                out_iso = d / f"{mdf.stem}.iso"
                convert_to_iso(img, out_iso)
                raw_out = out_iso.read_bytes()
                self.assertEqual(len(raw_out), 22 * 2048)
                self.assertEqual(raw_out[16 * 2048 : 17 * 2048], pvd)
                self.assertEqual(raw_out[19 * 2048 : 20 * 2048], payload_sec)

    def test_split_mdf_md0_md1_and_folder_sorting(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            pvd1 = make_iso_sector(1, b"CD001", "WA2_D1")
            full1 = wrap_sectors({16: pvd1}, 24, 2048, 0)
            (d / "WA2_Disc1.mdf").write_bytes(full1[:15000])
            (d / "WA2_Disc1.md0").write_bytes(full1[15000:35000])
            (d / "WA2_Disc1.md1").write_bytes(full1[35000:])
            (d / "WA2_Disc1.mds").write_bytes(make_mds(0x10, 2048))

            pvd2 = make_iso_sector(1, b"CD001", "WA2_D2")
            (d / "WA2_Disc2.mdf").write_bytes(wrap_sectors({16: pvd2}, 20, 2048, 0))
            (d / "WA2_Disc2.mds").write_bytes(make_mds(0x10, 2048))

            discs = normalize_disc_inputs([d])
            self.assertEqual(len(discs), 2)
            self.assertEqual(discs[0].volume_label, "WA2_D1")
            self.assertTrue(discs[0].is_split)
            self.assertEqual(len(discs[0].data_files), 3)
            self.assertFalse(discs[0].can_direct_mount)

            stitched = d / "stitched.iso"
            convert_to_iso(discs[0], stitched)
            self.assertEqual(stitched.read_bytes(), full1)

            self.assertEqual(discs[1].volume_label, "WA2_D2")
            self.assertTrue(discs[1].can_direct_mount)

    def test_cue_bin_and_nrg_dao_and_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            bin_file = d / "track 01.bin"
            cue_file = d / "game.cue"
            pvd = make_iso_sector(1, b"CD001", "CUE_LABEL")
            bin_file.write_bytes(wrap_sectors({16: pvd}, 20, 2352, 16))
            cue_file.write_text('FILE "track 01.bin" BINARY\n  TRACK 01 MODE1/2352\n', encoding="utf-8")
            discs = normalize_disc_inputs([cue_file])
            self.assertEqual(len(discs), 1)
            self.assertEqual(discs[0].primary_path, bin_file.resolve())
            self.assertEqual(discs[0].volume_label, "CUE_LABEL")

            out_iso = d / "cancel.iso"
            with self.assertRaises(ConversionCancelled):
                convert_to_iso(discs[0], out_iso, is_cancelled=lambda: True)
            self.assertFalse(out_iso.exists())
            self.assertFalse(out_iso.with_suffix(".iso.part").exists())

            nrg = d / "old.nrg"
            nrg.write_bytes(wrap_sectors({16: make_iso_sector(1, b"CD001", "NRG_VOL")}, 18, 2048, 0, pre_skip=150 * 2048))
            nrg_img = inspect_disc_image([nrg])
            self.assertFalse(nrg_img.can_direct_mount)
            self.assertEqual(nrg_img.volume_label, "NRG_VOL")
            assert nrg_img.layout is not None
            self.assertEqual(nrg_img.layout.pre_skip, 150 * 2048)

    def test_local_exe_installer_folder_unwrapping_direct_exe_and_mixed_dir(self) -> None:
        from galgame_manager.core.metadata import extract_disc_folder_name
        from galgame_manager.core.mounter import DiscMountManager, find_installer_candidates

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()

            # 1. Single-child wrapper folder containing Autorun.inf + setup.exe + Input/payload
            outer = root / "[230224][1178933][枕] サクラノ刻 DL版 (files)"
            inner = outer / "サクラノ刻"
            payload = inner / "Input"
            payload.mkdir(parents=True)
            (inner / "Autorun.inf").write_text("[Autorun]\r\nopen=setup.exe\r\n", encoding="utf-8")
            (inner / "setup.exe").write_bytes(b"MZ" + b"\x00" * 2048)
            (payload / "sakuranotoki.exe").write_bytes(b"MZ" + b"\x00" * 4096)
            (payload / "sakuranotoki.pfs").write_bytes(b"PFS" + b"\x00" * 1024)

            discs = normalize_disc_inputs([outer])
            self.assertEqual(len(discs), 1)
            d0 = discs[0]
            self.assertTrue(d0.is_local_dir)
            self.assertTrue(d0.can_direct_mount)
            self.assertEqual(d0.format_tag, "EXE")
            self.assertEqual(d0.primary_path, inner)
            self.assertEqual(d0.volume_label, "サクラノ刻")
            self.assertGreater(d0.total_size, 7000)

            self.assertEqual(extract_disc_folder_name(d0.primary_path), "サクラノ刻")

            work = root / "work"
            mgr = DiscMountManager(work)
            mounted = mgr.mount_all(discs)
            self.assertEqual(len(mounted), 1)
            self.assertEqual(mounted[0].backend_used, "dir")
            self.assertEqual(mounted[0].mount_point, inner)
            cands = find_installer_candidates(mounted[0].slot_dir, preferred_installer=d0.preferred_installer)
            self.assertGreaterEqual(len(cands), 1)
            self.assertEqual(cands[0].relative_path.lower(), "setup.exe")
            self.assertEqual(cands[0].source, "autorun.inf")
            # Cleanup removes temporary work dir without touching user's original EXE folder
            self.assertEqual(mgr.cleanup(), [])
            self.assertFalse(work.exists())
            self.assertTrue((inner / "setup.exe").is_file())
            self.assertTrue((payload / "sakuranotoki.pfs").is_file())

            # 2. Direct .exe file selection prioritizes the chosen executable
            (inner / "custom_inst.exe").write_bytes(b"MZ" + b"\x00" * 1024)
            direct_discs = normalize_disc_inputs([inner / "custom_inst.exe"])
            self.assertEqual(len(direct_discs), 1)
            self.assertTrue(direct_discs[0].is_local_dir)
            self.assertEqual(direct_discs[0].preferred_installer, "custom_inst.exe")
            direct_cands = find_installer_candidates(inner, preferred_installer=direct_discs[0].preferred_installer)
            self.assertEqual(direct_cands[0].relative_path, "custom_inst.exe")
            self.assertEqual(direct_cands[0].source, "selected_exe")

            # 3. Folder containing both an ISO image and a stray EXE is treated strictly as disc image
            mixed = root / "mixed_disc"
            mixed.mkdir()
            (mixed / "game.iso").write_bytes(wrap_sectors({16: make_iso_sector(1, b"CD001", "MIXED")}, 20, 2048, 0))
            (mixed / "crack.exe").write_bytes(b"MZ" + b"\x00" * 512)
            mixed_discs = normalize_disc_inputs([mixed])
            self.assertEqual(len(mixed_discs), 1)
            self.assertFalse(mixed_discs[0].is_local_dir)


if __name__ == "__main__":
    unittest.main()
