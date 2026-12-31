"""Silent rootless userspace FUSE mounter for ISO9660, Joliet, and UDF disc images.

Uses Linux `/dev/fuse` + `fusermount3` (or `fusermount`) directly via the stable
kernel FUSE ABI 7.28+ / 7.31 protocol -- zero external dependencies, zero root privileges,
zero loop devices, and zero KDE Plasma / UDisks2 "Disks & Devices" popups.
"""

from __future__ import annotations

import array
import calendar
import errno
import os
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

from .utils import find_binary

# --- FUSE ABI 7.23 / 7.28+ constants & structs (Linux x86_64/arm64) ---

FUSE_KERNEL_VERSION = 7
FUSE_KERNEL_MINOR_VERSION = 31

FUSE_LOOKUP = 1
FUSE_FORGET = 2
FUSE_GETATTR = 3
FUSE_OPEN = 14
FUSE_READ = 15
FUSE_STATFS = 17
FUSE_RELEASE = 18
FUSE_GETXATTR = 22
FUSE_LISTXATTR = 23
FUSE_FLUSH = 25
FUSE_INIT = 26
FUSE_OPENDIR = 27
FUSE_READDIR = 28
FUSE_RELEASEDIR = 29
FUSE_ACCESS = 34
FUSE_DESTROY = 38
FUSE_BATCH_FORGET = 42

FOPEN_KEEP_CACHE = 1 << 1
FUSE_ASYNC_READ = 1 << 0
FUSE_MAX_PAGES = 1 << 22

FUSE_MAX_READ_PAGES = 256  # 256 * 4 KiB = 1 MiB per single FUSE_READ
FUSE_MAX_READAHEAD = 4 * 1024 * 1024  # 4 MiB kernel readahead
FUSE_CACHE_CHUNK_SHIFT = 22  # 4 MiB aligned backing-image cache blocks
FUSE_CACHE_MAX_CHUNKS = 16  # 64 MiB bounded LRU cache

DT_DIR = 4
DT_REG = 8

FUSE_IN_HEADER = struct.Struct("<IIQQIIII")  # 40 bytes
FUSE_OUT_HEADER = struct.Struct("<IiQ")  # 16 bytes
FUSE_INIT_IN = struct.Struct("<IIII")  # 16 bytes
FUSE_INIT_OUT = struct.Struct("<IIIIHHIIHH8I")  # 64 bytes (ABI 7.23 / 7.28+ max_pages)
FUSE_ATTR = struct.Struct("<6Q10I")  # 88 bytes
FUSE_ENTRY_OUT_HEAD = struct.Struct("<4Q2I")  # 40 bytes (+ 88 = 128)
FUSE_ATTR_OUT_HEAD = struct.Struct("<QII")  # 16 bytes (+ 88 = 104)
FUSE_OPEN_OUT = struct.Struct("<QII")  # 16 bytes
FUSE_READ_IN = struct.Struct("<QQI")  # prefix 20 bytes
FUSE_DIRENT = struct.Struct("<QQII")  # 24 bytes
FUSE_KSTATFS = struct.Struct("<5Q10I")  # 80 bytes
FUSE_ACCESS_IN = struct.Struct("<II")  # 8 bytes

SECTOR_SIZE = 2048


# --- Virtual filesystem model ---


@dataclass(slots=True)
class VfsNode:
    ino: int
    name: str
    is_dir: bool
    parent_ino: int = 1
    size: int = 0
    mtime: int = 0
    # List of (image_byte_offset, byte_length). image_byte_offset == -1 means zero-filled sparse.
    extents: list[tuple[int, int]] = field(default_factory=list)
    inline_data: bytes | None = None
    children: dict[str, int] = field(default_factory=dict)  # child_name -> child_ino
    children_list: list[tuple[str, int, int]] = field(default_factory=list)  # [(name, ino, dt_type)]


@dataclass(slots=True)
class ParsedDiscFS:
    fs_type: str  # "UDF" | "JOLIET" | "ISO9660"
    volume_label: str
    nodes: dict[int, VfsNode]
    total_size: int


# --- Low-level reader helpers ---


def _pread_exact(fd: int, offset: int, length: int) -> bytes:
    if offset < 0 or length <= 0:
        return b""
    chunks: list[bytes] = []
    pos = offset
    rem = length
    while rem > 0:
        data = os.pread(fd, rem, pos)
        if not data:
            break
        chunks.append(data)
        pos += len(data)
        rem -= len(data)
    return b"".join(chunks)


def _decode_osta_chars(data: bytes) -> str:
    if not data:
        return ""
    comp = data[0]
    payload = data[1:]
    if comp == 8:
        return payload.decode("latin-1").rstrip("\x00")
    if comp == 16:
        even = len(payload) - (len(payload) % 2)
        return payload[:even].decode("utf-16-be", errors="replace").rstrip("\x00")
    if comp in (254, 255):
        return ""
    return data.rstrip(b"\x00").decode("utf-8", errors="replace")


def _decode_dstring(buf: bytes) -> str:
    if not buf:
        return ""
    length = buf[-1]
    if length == 0 or length > len(buf) - 1:
        return ""
    return _decode_osta_chars(buf[:length]).strip()


def _parse_udf_timestamp(buf: bytes) -> int:
    if len(buf) < 12:
        return 0
    try:
        tz_type, year, month, day, hour, minute, second = struct.unpack_from("<HHBBBBB", buf, 0)
        if not (1970 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31):
            return 0
        ts = calendar.timegm((year, month, day, hour, minute, second, 0, 0, 0))
        tz_kind = (tz_type >> 12) & 0xF
        tz_min = tz_type & 0x0FFF
        if tz_kind == 1 and tz_min != 2047:
            if tz_min & 0x0800:
                tz_min -= 0x1000
            ts -= tz_min * 60
        return max(0, int(ts))
    except Exception:
        return 0


def _parse_iso_timestamp(buf: bytes) -> int:
    if len(buf) < 7:
        return 0
    try:
        year = 1900 + buf[0]
        month, day, hour, minute, second = buf[1], buf[2], buf[3], buf[4], buf[5]
        tz = struct.unpack_from("<b", buf, 6)[0]
        if not (1970 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31):
            return 0
        ts = calendar.timegm((year, month, day, hour, minute, second, 0, 0, 0))
        return max(0, int(ts - tz * 900))
    except Exception:
        return 0


# --- UDF parser (ECMA-167 / OSTA UDF 1.02 - 2.60) ---


class _UdfParser:
    def __init__(self, fd: int, file_size: int) -> None:
        self.fd = fd
        self.file_size = file_size
        self.block_size = SECTOR_SIZE
        # partition_number -> (start_lba, length_sectors)
        self.partitions: dict[int, tuple[int, int]] = {}
        # partition_ref -> (kind, part_num, meta_lbn, meta_mirror_lbn)
        self.part_maps: list[tuple[str, int, int, int]] = []
        # Resolved metadata partition extents: list of (phys_byte_off, byte_len)
        self.meta_extents: list[tuple[int, int]] = []
        self.nodes: dict[int, VfsNode] = {}
        self._next_ino = 2
        self._icb_to_ino: dict[tuple[int, int], int] = {}

    def _read_sector(self, lba: int, count: int = 1) -> bytes:
        return _pread_exact(self.fd, lba * SECTOR_SIZE, count * SECTOR_SIZE)

    @staticmethod
    def _tag_id(buf: bytes) -> int:
        if len(buf) < 16:
            return 0
        (tag_id,) = struct.unpack_from("<H", buf, 0)
        # Verify descriptor tag checksum (sum of bytes 0..3 and 5..15 mod 256 == byte 4)
        chk = (sum(buf[0:4]) + sum(buf[5:16])) & 0xFF
        if chk != buf[4]:
            return 0
        return tag_id

    def _find_avdp(self) -> tuple[int, int] | None:
        total_sectors = self.file_size // SECTOR_SIZE
        candidates = [256]
        if total_sectors > 1:
            candidates.append(total_sectors - 1)
        if total_sectors > 257:
            candidates.append(total_sectors - 257)
        for sec in candidates:
            buf = self._read_sector(sec)
            if self._tag_id(buf) == 2:
                main_len, main_loc = struct.unpack_from("<II", buf, 16)
                if main_len >= SECTOR_SIZE and main_loc > 0:
                    return main_loc, main_len
                res_len, res_loc = struct.unpack_from("<II", buf, 24)
                if res_len >= SECTOR_SIZE and res_loc > 0:
                    return res_loc, res_len
        return None

    def _map_lbn_to_extents(
        self,
        part_ref: int,
        lbn: int,
        byte_len: int,
    ) -> list[tuple[int, int]]:
        if byte_len <= 0:
            return []
        if part_ref >= len(self.part_maps):
            raise ValueError(f"UDF invalid partition reference {part_ref}")
        kind, part_num, _meta_lbn, _mirror = self.part_maps[part_ref]
        if kind == "metadata":
            return self._slice_extents(self.meta_extents, lbn * self.block_size, byte_len)
        if part_num not in self.partitions:
            raise ValueError(f"UDF partition {part_num} not found")
        p_start, _p_len = self.partitions[part_num]
        phys_off = p_start * SECTOR_SIZE + lbn * self.block_size
        return [(phys_off, byte_len)]

    @staticmethod
    def _slice_extents(
        extents: list[tuple[int, int]],
        start: int,
        length: int,
    ) -> list[tuple[int, int]]:
        out: list[tuple[int, int]] = []
        pos = 0
        rem = length
        for ext_off, ext_len in extents:
            if rem <= 0:
                break
            if pos + ext_len <= start:
                pos += ext_len
                continue
            delta = max(0, start - pos)
            take = min(rem, ext_len - delta)
            if ext_off < 0:
                out.append((-1, take))
            else:
                out.append((ext_off + delta, take))
            pos += ext_len
            rem -= take
        return out

    def _read_extents(self, extents: list[tuple[int, int]], max_bytes: int | None = None) -> bytes:
        chunks: list[bytes] = []
        rem = max_bytes
        for off, length in extents:
            take = length if rem is None else min(length, rem)
            if take <= 0:
                break
            if off < 0:
                chunks.append(b"\x00" * take)
            else:
                chunks.append(_pread_exact(self.fd, off, take))
            if rem is not None:
                rem -= take
        return b"".join(chunks)

    def _read_block(self, part_ref: int, lbn: int, length: int | None = None) -> bytes:
        exts = self._map_lbn_to_extents(part_ref, lbn, length or self.block_size)
        return self._read_extents(exts)

    def _parse_fe(
        self,
        part_ref: int,
        lbn: int,
    ) -> tuple[int, int, int, list[tuple[int, int]], bytes | None]:
        """Parse File Entry (261) or Extended File Entry (266).

        Returns `(file_type, info_length, mtime, extents, inline_data)`.
        """
        buf = self._read_block(part_ref, lbn, self.block_size)
        tag = self._tag_id(buf)
        if tag == 261:
            if len(buf) < 176:
                raise ValueError(f"Truncated UDF FE at ({part_ref},{lbn})")
            info_len = struct.unpack_from("<Q", buf, 56)[0]
            mtime = _parse_udf_timestamp(buf[80:92])
            l_ea, l_ad = struct.unpack_from("<II", buf, 168)
            ad_start = 176 + l_ea
        elif tag == 266:
            if len(buf) < 216:
                raise ValueError(f"Truncated UDF EFE at ({part_ref},{lbn})")
            info_len = struct.unpack_from("<Q", buf, 56)[0]
            mtime = _parse_udf_timestamp(buf[96:108])
            l_ea, l_ad = struct.unpack_from("<II", buf, 208)
            ad_start = 216 + l_ea
        else:
            raise ValueError(f"Expected UDF FE/EFE tag at ({part_ref},{lbn}), got {tag}")

        file_type = buf[27]
        icb_flags = struct.unpack_from("<H", buf, 34)[0]
        ad_type = icb_flags & 0x7
        ad_bytes = buf[ad_start : ad_start + l_ad]

        if ad_type == 3:
            return file_type, info_len, mtime, [], ad_bytes[:info_len]

        extents: list[tuple[int, int]] = []
        self._collect_ads(ad_bytes, ad_type, part_ref, extents, depth=0)

        # Clamp total extent bytes to info_len (UDF pads last block in ADs) and
        # zero-fill trailing unallocated bytes for sparse ECMA-167/UDF files.
        clamped: list[tuple[int, int]] = []
        rem = info_len
        for off, length in extents:
            if rem <= 0:
                break
            take = min(length, rem)
            clamped.append((off, take))
            rem -= take
        if rem > 0:
            clamped.append((-1, rem))
        return file_type, info_len, mtime, clamped, None

    def _collect_ads(
        self,
        ad_bytes: bytes,
        ad_type: int,
        default_part_ref: int,
        out: list[tuple[int, int]],
        *,
        depth: int,
    ) -> None:
        if depth > 64:
            return
        if ad_type not in (0, 1, 2):
            raise ValueError(f"Unsupported UDF allocation descriptor type {ad_type}")
        step = (8, 16, 20)[ad_type]
        pos = 0
        while pos + step <= len(ad_bytes):
            if ad_type == 0:
                raw_len, loc = struct.unpack_from("<II", ad_bytes, pos)
                pref = default_part_ref
            elif ad_type == 1:
                raw_len, loc, pref = struct.unpack_from("<IIH", ad_bytes, pos)
            else:
                raw_len, _rec_len, _info_len, loc, pref = struct.unpack_from("<IIIIH", ad_bytes, pos)
            pos += step
            ext_type = (raw_len >> 30) & 0x3
            ext_len = raw_len & 0x3FFFFFFF
            if ext_len == 0:
                break
            if ext_type == 3:
                aed = self._read_block(pref, loc, max(self.block_size, ext_len))
                if self._tag_id(aed) == 258:
                    (next_len,) = struct.unpack_from("<I", aed, 20)
                    self._collect_ads(aed[24 : 24 + next_len], ad_type, pref, out, depth=depth + 1)
                break
            if ext_type in (1, 2):
                out.append((-1, ext_len))
            else:
                out.extend(self._map_lbn_to_extents(pref, loc, ext_len))

    def _populate_dir(self, dir_ino: int, part_ref: int, lbn: int, depth: int = 0) -> None:
        if depth > 64:
            return
        file_type, info_len, mtime, extents, inline = self._parse_fe(part_ref, lbn)
        if file_type != 4:
            return
        dir_node = self.nodes[dir_ino]
        dir_node.mtime = mtime
        stream = inline if inline is not None else self._read_extents(extents, info_len)

        pos = 0
        n = len(stream)
        while pos + 38 <= n:
            if self._tag_id(stream[pos : pos + 16]) != 257:
                break
            chars = stream[pos + 18]
            l_fi = stream[pos + 19]
            _icb_len, child_lbn, child_pref = struct.unpack_from("<IIH", stream, pos + 20)
            (l_iu,) = struct.unpack_from("<H", stream, pos + 36)
            fid_size = ((38 + l_iu + l_fi) + 3) & ~3
            if pos + fid_size > n:
                break
            fi_raw = stream[pos + 38 + l_iu : pos + 38 + l_iu + l_fi]
            pos += fid_size

            # Skip deleted (0x04) and parent (0x08) FIDs
            if chars & 0x04 or chars & 0x08:
                continue
            name = _decode_osta_chars(fi_raw)
            if not name or "/" in name or name in (".", "..") or name in dir_node.children:
                continue

            key = (child_pref, child_lbn)
            if key in self._icb_to_ino:
                child_ino = self._icb_to_ino[key]
                child_node = self.nodes[child_ino]
                dt = DT_DIR if child_node.is_dir else DT_REG
                dir_node.children[name] = child_ino
                dir_node.children_list.append((name, child_ino, dt))
                continue

            is_dir = bool(chars & 0x02)
            child_ino = self._next_ino
            self._next_ino += 1
            self._icb_to_ino[key] = child_ino

            if is_dir:
                node = VfsNode(ino=child_ino, name=name, is_dir=True, parent_ino=dir_ino)
                self.nodes[child_ino] = node
                dir_node.children[name] = child_ino
                dir_node.children_list.append((name, child_ino, DT_DIR))
                self._populate_dir(child_ino, child_pref, child_lbn, depth=depth + 1)
            else:
                c_type, c_len, c_mtime, c_exts, c_inline = self._parse_fe(child_pref, child_lbn)
                if c_type == 4:
                    node = VfsNode(ino=child_ino, name=name, is_dir=True, parent_ino=dir_ino, mtime=c_mtime)
                    self.nodes[child_ino] = node
                    dir_node.children[name] = child_ino
                    dir_node.children_list.append((name, child_ino, DT_DIR))
                    self._populate_dir(child_ino, child_pref, child_lbn, depth=depth + 1)
                else:
                    node = VfsNode(
                        ino=child_ino,
                        name=name,
                        is_dir=False,
                        parent_ino=dir_ino,
                        size=c_len,
                        mtime=c_mtime,
                        extents=c_exts,
                        inline_data=c_inline,
                    )
                    self.nodes[child_ino] = node
                    dir_node.children[name] = child_ino
                    dir_node.children_list.append((name, child_ino, DT_REG))

    def parse(self) -> ParsedDiscFS | None:
        avdp = self._find_avdp()
        if avdp is None:
            return None
        vds_loc, vds_len = avdp
        vds_sectors = max(1, min(64, vds_len // SECTOR_SIZE))

        fsd_lbn: int | None = None
        fsd_pref: int | None = None
        pvd_label = ""
        lvd_label = ""

        for i in range(vds_sectors):
            sec = self._read_sector(vds_loc + i)
            tag = self._tag_id(sec)
            if tag == 0 or tag == 8:
                break
            if tag == 1:
                pvd_label = _decode_dstring(sec[24:56])
            elif tag == 5:
                (part_num,) = struct.unpack_from("<H", sec, 22)
                part_start, part_len = struct.unpack_from("<II", sec, 188)
                self.partitions[part_num] = (part_start, part_len)
            elif tag == 6:
                lvd_label = _decode_dstring(sec[84:212])
                (blk_sz,) = struct.unpack_from("<I", sec, 212)
                if blk_sz in (512, 1024, 2048, 4096):
                    self.block_size = blk_sz
                _fsd_len, fsd_lbn, fsd_pref = struct.unpack_from("<IIH", sec, 248)
                map_table_len, num_maps = struct.unpack_from("<II", sec, 264)
                m_off = 440
                self.part_maps.clear()
                for _ in range(num_maps):
                    if m_off + 2 > len(sec) or m_off >= 440 + map_table_len:
                        break
                    m_type = sec[m_off]
                    m_len = sec[m_off + 1]
                    if m_len == 0 or m_off + m_len > len(sec):
                        break
                    if m_type == 1 and m_len >= 6:
                        (pnum,) = struct.unpack_from("<H", sec, m_off + 4)
                        self.part_maps.append(("physical", pnum, 0, 0))
                    elif m_type == 2 and m_len >= 64:
                        ident = sec[m_off + 4 : m_off + 28]
                        (pnum,) = struct.unpack_from("<H", sec, m_off + 38)
                        if b"*UDF Metadata Partition" in ident:
                            meta_loc, meta_mirror = struct.unpack_from("<II", sec, m_off + 40)
                            self.part_maps.append(("metadata", pnum, meta_loc, meta_mirror))
                        else:
                            self.part_maps.append(("physical", pnum, 0, 0))
                    m_off += m_len

        if fsd_lbn is None or fsd_pref is None or not self.partitions or not self.part_maps:
            return None

        # Resolve UDF 2.50+ metadata partition if present
        for kind, pnum, meta_lbn, meta_mirror in self.part_maps:
            if kind != "metadata":
                continue
            phys_ref = next(
                (i for i, (k, pn, _, _) in enumerate(self.part_maps) if k == "physical" and pn == pnum),
                None,
            )
            if phys_ref is None:
                return None
            for cand_lbn in (meta_lbn, meta_mirror):
                if cand_lbn == 0xFFFFFFFF:
                    continue
                try:
                    _ft, _mlen, _mt, m_exts, _minl = self._parse_fe(phys_ref, cand_lbn)
                    if m_exts:
                        self.meta_extents = m_exts
                        break
                except Exception:
                    continue
            if not self.meta_extents:
                return None

        fsd = self._read_block(fsd_pref, fsd_lbn, self.block_size)
        if self._tag_id(fsd) != 256:
            return None
        _root_len, root_lbn, root_pref = struct.unpack_from("<IIH", fsd, 400)

        root_node = VfsNode(ino=1, name="", is_dir=True)
        self.nodes = {1: root_node}
        self._icb_to_ino[(root_pref, root_lbn)] = 1
        self._populate_dir(1, root_pref, root_lbn)
        if not root_node.children:
            return None

        return ParsedDiscFS(
            fs_type="UDF",
            volume_label=lvd_label or pvd_label,
            nodes=self.nodes,
            total_size=self.file_size,
        )


# --- ISO9660 + Joliet parser ---


class _Iso9660Parser:
    def __init__(self, fd: int, file_size: int) -> None:
        self.fd = fd
        self.file_size = file_size
        self.nodes: dict[int, VfsNode] = {}
        self._next_ino = 2

    def _read_sector(self, lba: int) -> bytes:
        return _pread_exact(self.fd, lba * SECTOR_SIZE, SECTOR_SIZE)

    def _parse_tree(self, root_rec: bytes, *, joliet: bool) -> dict[int, VfsNode]:
        self.nodes = {}
        self._next_ino = 2
        root_lba = struct.unpack_from("<I", root_rec, 2)[0]
        root_len = struct.unpack_from("<I", root_rec, 10)[0]
        root_mtime = _parse_iso_timestamp(root_rec[18:25])
        root_node = VfsNode(ino=1, name="", is_dir=True, mtime=root_mtime)
        self.nodes[1] = root_node
        self._read_dir(1, root_lba, root_len, joliet=joliet, depth=0)
        return self.nodes

    def _read_dir(self, dir_ino: int, lba: int, length: int, *, joliet: bool, depth: int) -> None:
        if depth > 64 or length <= 0:
            return
        raw = _pread_exact(self.fd, lba * SECTOR_SIZE, length)
        dir_node = self.nodes[dir_ino]
        pos = 0
        n = len(raw)

        # Group multi-extent records (ISO9660 Level 3 for >4GB files)
        pending_file: tuple[str, int, list[tuple[int, int]]] | None = None

        def flush_pending() -> None:
            nonlocal pending_file
            if pending_file is None:
                return
            fname, fmtime, fexts = pending_file
            pending_file = None
            if fname in dir_node.children:
                return
            ino = self._next_ino
            self._next_ino += 1
            total = sum(sz for _, sz in fexts)
            self.nodes[ino] = VfsNode(
                ino=ino,
                name=fname,
                is_dir=False,
                parent_ino=dir_ino,
                size=total,
                mtime=fmtime,
                extents=fexts,
            )
            dir_node.children[fname] = ino
            dir_node.children_list.append((fname, ino, DT_REG))

        while pos < n:
            rec_len = raw[pos]
            if rec_len == 0:
                next_sec = ((pos // SECTOR_SIZE) + 1) * SECTOR_SIZE
                if next_sec >= n:
                    break
                pos = next_sec
                continue
            if pos + rec_len > n or rec_len < 34:
                break

            rec = raw[pos : pos + rec_len]
            pos += rec_len

            ext_lba = struct.unpack_from("<I", rec, 2)[0]
            ext_len = struct.unpack_from("<I", rec, 10)[0]
            mtime = _parse_iso_timestamp(rec[18:25])
            flags = rec[25]
            name_len = rec[32]
            if 33 + name_len > rec_len:
                break
            raw_name = rec[33 : 33 + name_len]
            if raw_name in (b"\x00", b"\x01"):
                continue

            if joliet:
                even = len(raw_name) - (len(raw_name) % 2)
                name = raw_name[:even].decode("utf-16-be", errors="replace")
            else:
                try:
                    name = raw_name.decode("cp932")
                except UnicodeDecodeError:
                    name = raw_name.decode("latin-1")

            if ";" in name:
                name = name.rsplit(";", 1)[0]
            if not joliet and name.endswith("."):
                name = name[:-1]
            name = name.strip("\x00")
            if not name or "/" in name or name in (".", ".."):
                continue

            is_dir = bool(flags & 0x02)
            is_multi = bool(flags & 0x80)

            if is_dir:
                flush_pending()
                if name in dir_node.children:
                    continue
                ino = self._next_ino
                self._next_ino += 1
                self.nodes[ino] = VfsNode(ino=ino, name=name, is_dir=True, parent_ino=dir_ino, mtime=mtime)
                dir_node.children[name] = ino
                dir_node.children_list.append((name, ino, DT_DIR))
                self._read_dir(ino, ext_lba, ext_len, joliet=joliet, depth=depth + 1)
            else:
                if pending_file is not None and pending_file[0] == name:
                    pending_file[2].append((ext_lba * SECTOR_SIZE, ext_len))
                else:
                    flush_pending()
                    pending_file = (name, mtime, [(ext_lba * SECTOR_SIZE, ext_len)])
                if not is_multi:
                    flush_pending()

        flush_pending()

    def parse(self) -> ParsedDiscFS | None:
        pvd_root: bytes | None = None
        pvd_label = ""
        joliet_root: bytes | None = None
        joliet_label = ""

        for lba in range(16, 48):
            sec = self._read_sector(lba)
            if len(sec) < SECTOR_SIZE or sec[1:6] != b"CD001":
                break
            vd_type = sec[0]
            if vd_type == 255:
                break
            if vd_type == 1 and pvd_root is None:
                pvd_root = sec[156:190]
                try:
                    pvd_label = sec[40:72].decode("cp932").strip(" \x00")
                except UnicodeDecodeError:
                    pvd_label = sec[40:72].decode("latin-1").strip(" \x00")
            elif vd_type == 2 and joliet_root is None:
                esc = sec[88:91]
                if esc in (b"%/@", b"%/C", b"%/E"):
                    joliet_root = sec[156:190]
                    joliet_label = sec[40:72].decode("utf-16-be", errors="ignore").strip(" \x00")

        if joliet_root is not None:
            nodes = self._parse_tree(joliet_root, joliet=True)
            if nodes[1].children:
                return ParsedDiscFS(
                    fs_type="JOLIET",
                    volume_label=joliet_label or pvd_label,
                    nodes=nodes,
                    total_size=self.file_size,
                )
        if pvd_root is not None:
            nodes = self._parse_tree(pvd_root, joliet=False)
            if nodes[1].children:
                return ParsedDiscFS(
                    fs_type="ISO9660",
                    volume_label=pvd_label,
                    nodes=nodes,
                    total_size=self.file_size,
                )
        return None


def parse_disc_image_fs(iso_path: Path) -> ParsedDiscFS:
    """Parse a 2048-byte-sector ISO/UDF image into an in-memory read-only VFS."""
    fd = os.open(str(iso_path), os.O_RDONLY)
    try:
        file_size = os.fstat(fd).st_size
        udf_err: Exception | None = None
        try:
            udf_fs = _UdfParser(fd, file_size).parse()
            if udf_fs is not None:
                return udf_fs
        except Exception as exc:
            udf_err = exc

        iso_fs = _Iso9660Parser(fd, file_size).parse()
        if iso_fs is not None:
            return iso_fs

        if udf_err is not None:
            raise RuntimeError(f"UDF/ISO parse failed: {udf_err}") from udf_err
        raise RuntimeError(f"Unsupported or empty ISO/UDF image: {iso_path.name}")
    finally:
        os.close(fd)


# --- FUSE server implementation ---


def find_fusermount() -> Path | None:
    return find_binary(("fusermount3", "fusermount"))


def unmount_fuse_path(mount_point: Path, *, lazy: bool = False) -> bool:
    fm = find_fusermount()
    if fm is None:
        return False
    args = [str(fm), "-uz" if lazy else "-u", str(mount_point)]
    res = subprocess.run(args, capture_output=True, text=True)
    if res.returncode == 0:
        return True
    if not lazy:
        res2 = subprocess.run([str(fm), "-uz", str(mount_point)], capture_output=True, text=True)
        return res2.returncode == 0
    return False


class _ChunkCache:
    """Thread-safe bounded LRU block cache for aligned backing-image reads.

    Eliminates small-read syscall amplification and allows single-extent FUSE_READ
    replies to return zero-copy `memoryview` slices directly into `os.writev`.
    """

    def __init__(
        self,
        img_fd: int,
        *,
        chunk_shift: int = FUSE_CACHE_CHUNK_SHIFT,
        max_chunks: int = FUSE_CACHE_MAX_CHUNKS,
    ) -> None:
        self.img_fd = img_fd
        self.chunk_shift = chunk_shift
        self.chunk_size = 1 << chunk_shift
        self.chunk_mask = self.chunk_size - 1
        self.max_chunks = max(2, max_chunks)
        self._lock = threading.Lock()
        self._chunks: OrderedDict[int, memoryview] = OrderedDict()
        self._inflight: dict[int, threading.Event] = {}

    def _get_chunk(self, chunk_idx: int) -> memoryview:
        while True:
            with self._lock:
                mv = self._chunks.get(chunk_idx)
                if mv is not None:
                    self._chunks.move_to_end(chunk_idx)
                    return mv
                ev = self._inflight.get(chunk_idx)
                if ev is None:
                    ev = threading.Event()
                    self._inflight[chunk_idx] = ev
                    owner = True
                else:
                    owner = False

            if not owner:
                ev.wait()
                continue

            try:
                raw = _pread_exact(self.img_fd, chunk_idx << self.chunk_shift, self.chunk_size)
                mv = memoryview(raw)
                with self._lock:
                    self._chunks[chunk_idx] = mv
                    self._chunks.move_to_end(chunk_idx)
                    while len(self._chunks) > self.max_chunks:
                        self._chunks.popitem(last=False)
                return mv
            finally:
                with self._lock:
                    done_ev = self._inflight.pop(chunk_idx, None)
                    if done_ev is not None:
                        done_ev.set()

    def read_slice(self, phys_off: int, length: int) -> bytes | memoryview:
        """Read `length` bytes from `phys_off`, returning a zero-copy `memoryview` when possible."""
        if length <= 0:
            return b""
        idx = phys_off >> self.chunk_shift
        inner = phys_off & self.chunk_mask
        if inner + length <= self.chunk_size:
            chunk = self._get_chunk(idx)
            avail = len(chunk) - inner
            if avail >= length:
                return chunk[inner : inner + length]
            if avail > 0:
                return bytes(chunk[inner:]) + (b"\x00" * (length - avail))
            return b"\x00" * length

        parts: list[bytes | memoryview] = []
        rem = length
        cur_idx = idx
        cur_inner = inner
        while rem > 0:
            chunk = self._get_chunk(cur_idx)
            take = min(rem, self.chunk_size - cur_inner)
            avail = len(chunk) - cur_inner
            if avail >= take:
                parts.append(chunk[cur_inner : cur_inner + take])
            elif avail > 0:
                parts.append(chunk[cur_inner:])
                parts.append(b"\x00" * (take - avail))
            else:
                parts.append(b"\x00" * take)
            rem -= take
            cur_idx += 1
            cur_inner = 0
        return b"".join(parts)


class _FuseIsoServer:
    def __init__(self, fuse_fd: int, img_fd: int, vfs: ParsedDiscFS) -> None:
        self.fuse_fd = fuse_fd
        self.vfs = vfs
        self.uid = os.getuid()
        self.gid = os.getgid()
        self.stop_event = threading.Event()
        self._dir_entries_cache: dict[int, list[tuple[int, str, int]]] = {}
        self._attr_cache: dict[int, bytes] = {}
        self._entry_cache: dict[int, bytes] = {}
        self._getattr_cache: dict[int, bytes] = {}
        self._chunk_cache = _ChunkCache(img_fd)
        self._has_writev = hasattr(os, "writev")

    def _pack_attr(self, node: VfsNode) -> bytes:
        cached = self._attr_cache.get(node.ino)
        if cached is not None:
            return cached
        if node.is_dir:
            mode = stat.S_IFDIR | 0o555
            nlink = 2 + sum(1 for _, c_ino, _ in node.children_list if self.vfs.nodes[c_ino].is_dir)
            size = 2048
        else:
            mode = stat.S_IFREG | 0o444
            nlink = 1
            size = node.size
        blocks = (size + 511) // 512
        ts = node.mtime
        packed = FUSE_ATTR.pack(
            node.ino,
            size,
            blocks,
            ts,
            ts,
            ts,
            0,
            0,
            0,
            mode,
            nlink,
            self.uid,
            self.gid,
            0,
            4096,
            0,
        )
        self._attr_cache[node.ino] = packed
        return packed

    def _reply(self, unique: int, error: int, payload: bytes | memoryview = b"") -> None:
        total_len = FUSE_OUT_HEADER.size + len(payload)
        hdr = FUSE_OUT_HEADER.pack(total_len, error, unique)
        try:
            if payload and self._has_writev:
                os.writev(self.fuse_fd, (hdr, payload))
            elif payload:
                os.write(self.fuse_fd, hdr + bytes(payload))
            else:
                os.write(self.fuse_fd, hdr)
        except OSError:
            pass

    def _read_node_bytes(self, node: VfsNode, offset: int, size: int) -> bytes | memoryview:
        if offset >= node.size or size <= 0:
            return b""
        want = min(size, node.size - offset)
        if node.inline_data is not None:
            return memoryview(node.inline_data)[offset : offset + want]

        extents = node.extents
        # Fast path: single contiguous extent (99.9% of files on ISO9660/Joliet/UDF discs).
        if len(extents) == 1:
            ext_off, ext_len = extents[0]
            if offset < ext_len:
                take = min(want, ext_len - offset)
                if ext_off < 0:
                    return b"\x00" * take
                return self._chunk_cache.read_slice(ext_off + offset, take)
            return b""

        parts: list[bytes | memoryview] = []
        pos = 0
        rem = want
        for ext_off, ext_len in extents:
            if rem <= 0:
                break
            if pos + ext_len <= offset:
                pos += ext_len
                continue
            delta = max(0, offset - pos)
            take = min(rem, ext_len - delta)
            if ext_off < 0:
                parts.append(b"\x00" * take)
            else:
                parts.append(self._chunk_cache.read_slice(ext_off + delta, take))
            pos += ext_len
            rem -= take
        if not parts:
            return b""
        return parts[0] if len(parts) == 1 else b"".join(parts)

    def _dir_entries(self, node: VfsNode) -> list[tuple[int, str, int]]:
        cached = self._dir_entries_cache.get(node.ino)
        if cached is not None:
            return cached
        entries: list[tuple[int, str, int]] = [
            (node.ino, ".", DT_DIR),
            (node.parent_ino, "..", DT_DIR),
        ]
        for cname, c_ino, dt in node.children_list:
            entries.append((c_ino, cname, dt))
        self._dir_entries_cache[node.ino] = entries
        return entries

    def _handle_request(self, buf: bytes) -> None:
        hdr_size = FUSE_IN_HEADER.size
        if len(buf) < hdr_size:
            return
        _req_len, opcode, unique, nodeid, _uid, _gid, _pid, _pad = FUSE_IN_HEADER.unpack_from(buf, 0)

        if opcode in (FUSE_FORGET, FUSE_BATCH_FORGET):
            return

        if opcode == FUSE_READ:
            if len(buf) < hdr_size + FUSE_READ_IN.size:
                self._reply(unique, -errno.EINVAL)
                return
            node = self.vfs.nodes.get(nodeid)
            if node is None:
                self._reply(unique, -errno.ENOENT)
                return
            _fh, offset, size = FUSE_READ_IN.unpack_from(buf, hdr_size)
            data = self._read_node_bytes(node, offset, size)
            self._reply(unique, 0, data)
            return

        if opcode == FUSE_INIT:
            if len(buf) < hdr_size + FUSE_INIT_IN.size:
                self._reply(unique, -errno.EINVAL)
                return
            _major, minor, max_ra, in_flags = FUSE_INIT_IN.unpack_from(buf, hdr_size)
            neg_minor = min(minor, FUSE_KERNEL_MINOR_VERSION)
            out_flags = in_flags & FUSE_ASYNC_READ
            max_pages = 0
            if neg_minor >= 28 and (in_flags & FUSE_MAX_PAGES):
                out_flags |= FUSE_MAX_PAGES
                max_pages = FUSE_MAX_READ_PAGES
            out = FUSE_INIT_OUT.pack(
                FUSE_KERNEL_VERSION,
                neg_minor,
                min(max_ra, FUSE_MAX_READAHEAD),
                out_flags,
                64,  # max_background
                48,  # congestion_threshold
                131072,  # max_write
                1,  # time_gran
                max_pages,
                0,  # map_alignment
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
            )
            self._reply(unique, 0, out)
            return

        if opcode == FUSE_DESTROY:
            self._reply(unique, 0)
            self.stop_event.set()
            return

        if opcode == FUSE_STATFS:
            total_blocks = max(1, (self.vfs.total_size + 2047) // 2048)
            out = FUSE_KSTATFS.pack(
                total_blocks,
                0,
                0,
                len(self.vfs.nodes),
                0,
                2048,
                255,
                2048,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
            )
            self._reply(unique, 0, out)
            return

        node = self.vfs.nodes.get(nodeid)
        if node is None:
            self._reply(unique, -errno.ENOENT)
            return

        if opcode == FUSE_GETATTR:
            out = self._getattr_cache.get(node.ino)
            if out is None:
                out = FUSE_ATTR_OUT_HEAD.pack(3600, 0, 0) + self._pack_attr(node)
                self._getattr_cache[node.ino] = out
            self._reply(unique, 0, out)
            return

        if opcode == FUSE_LOOKUP:
            if not node.is_dir:
                self._reply(unique, -errno.ENOTDIR)
                return
            nul = buf.find(b"\x00", hdr_size)
            raw_name = buf[hdr_size:nul] if nul != -1 else buf[hdr_size:]
            name = raw_name.decode("utf-8", errors="surrogateescape")
            child_ino = node.children.get(name)
            if child_ino is None:
                self._reply(unique, -errno.ENOENT)
                return
            entry = self._entry_cache.get(child_ino)
            if entry is None:
                child = self.vfs.nodes[child_ino]
                entry = FUSE_ENTRY_OUT_HEAD.pack(child.ino, 1, 3600, 3600, 0, 0) + self._pack_attr(child)
                self._entry_cache[child_ino] = entry
            self._reply(unique, 0, entry)
            return

        if opcode == FUSE_OPEN:
            if node.is_dir:
                self._reply(unique, -errno.EISDIR)
                return
            self._reply(unique, 0, FUSE_OPEN_OUT.pack(node.ino, FOPEN_KEEP_CACHE, 0))
            return

        if opcode == FUSE_OPENDIR:
            if not node.is_dir:
                self._reply(unique, -errno.ENOTDIR)
                return
            self._reply(unique, 0, FUSE_OPEN_OUT.pack(node.ino, FOPEN_KEEP_CACHE, 0))
            return

        if opcode == FUSE_READDIR:
            if len(buf) < hdr_size + FUSE_READ_IN.size:
                self._reply(unique, -errno.EINVAL)
                return
            _fh, offset, size = FUSE_READ_IN.unpack_from(buf, hdr_size)
            entries = self._dir_entries(node)
            out = bytearray()
            idx = int(offset)
            while idx < len(entries):
                e_ino, e_name, e_type = entries[idx]
                name_bytes = e_name.encode("utf-8", errors="surrogateescape")
                rec_len = (FUSE_DIRENT.size + len(name_bytes) + 7) & ~7
                if len(out) + rec_len > size:
                    break
                out.extend(FUSE_DIRENT.pack(e_ino, idx + 1, len(name_bytes), e_type))
                out.extend(name_bytes)
                pad = rec_len - FUSE_DIRENT.size - len(name_bytes)
                if pad:
                    out.extend(b"\x00" * pad)
                idx += 1
            self._reply(unique, 0, bytes(out))
            return

        if opcode in (FUSE_RELEASE, FUSE_RELEASEDIR, FUSE_FLUSH):
            self._reply(unique, 0)
            return

        if opcode == FUSE_ACCESS:
            if len(buf) >= hdr_size + FUSE_ACCESS_IN.size:
                mask, _ = FUSE_ACCESS_IN.unpack_from(buf, hdr_size)
                if mask & os.W_OK:
                    self._reply(unique, -errno.EACCES)
                    return
            self._reply(unique, 0)
            return

        if opcode in (FUSE_GETXATTR, FUSE_LISTXATTR):
            self._reply(unique, -errno.ENODATA)
            return

        self._reply(unique, -errno.ENOSYS)

    def _worker_loop(self) -> None:
        buf_size = FUSE_MAX_READ_PAGES * 4096 + 4096
        while not self.stop_event.is_set():
            try:
                buf = os.read(self.fuse_fd, buf_size)
            except OSError as exc:
                if exc.errno in (errno.EINTR, errno.EAGAIN):
                    continue
                if exc.errno in (errno.ENODEV, errno.EBADF):
                    self.stop_event.set()
                    break
                continue
            if not buf:
                self.stop_event.set()
                break
            try:
                self._handle_request(buf)
            except Exception:
                try:
                    _len, _op, unique = struct.unpack_from("<IIQ", buf, 0)
                    self._reply(unique, -errno.EIO)
                except Exception:
                    pass

    def serve(self, *, num_workers: int = 4) -> None:
        threads = [
            threading.Thread(target=self._worker_loop, daemon=True)
            for _ in range(max(1, num_workers - 1))
        ]
        for t in threads:
            t.start()
        try:
            self._worker_loop()
        finally:
            self.stop_event.set()
            for t in threads:
                t.join(timeout=1.0)


def _open_fuse_fd(mount_point: Path) -> int:
    fm = find_fusermount()
    if fm is None:
        raise RuntimeError("fusermount3 / fusermount not found")
    mount_point.mkdir(parents=True, exist_ok=True)
    s1, s2 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        os.set_inheritable(s2.fileno(), True)
        env = os.environ.copy()
        env["_FUSE_COMMFD"] = str(s2.fileno())
        opts = "ro,nosuid,nodev,fsname=galgame_iso,subtype=iso9660"
        proc = subprocess.run(
            [str(fm), "-o", opts, "--", str(mount_point)],
            env=env,
            pass_fds=(s2.fileno(),),
            capture_output=True,
            text=True,
        )
        s2.close()
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or "fusermount failed")

        s1.settimeout(5.0)
        fds = array.array("i")
        _msg, ancdata, _flags, _addr = s1.recvmsg(16, socket.CMSG_SPACE(fds.itemsize))
        for cmsg_level, cmsg_type, cmsg_data in ancdata:
            if cmsg_level == socket.SOL_SOCKET and cmsg_type == socket.SCM_RIGHTS:
                fds.frombytes(cmsg_data[: len(cmsg_data) - (len(cmsg_data) % fds.itemsize)])
        if not fds:
            raise RuntimeError("fusermount did not return /dev/fuse fd")
        return fds[0]
    finally:
        try:
            s1.close()
        except OSError:
            pass
        try:
            s2.close()
        except OSError:
            pass


def _run_daemon_cli(iso_path: Path, mount_point: Path) -> int:
    """Entry point when launched as `python -m galgame_manager.core.fuse_iso`."""
    vfs = parse_disc_image_fs(iso_path)
    fuse_fd = _open_fuse_fd(mount_point)
    try:
        img_fd = os.open(str(iso_path), os.O_RDONLY)
    except BaseException:
        try:
            os.close(fuse_fd)
        except OSError:
            pass
        unmount_fuse_path(mount_point, lazy=True)
        raise
    if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_SEQUENTIAL"):
        try:
            os.posix_fadvise(img_fd, 0, 0, os.POSIX_FADV_SEQUENTIAL)
        except OSError:
            pass
    server = _FuseIsoServer(fuse_fd, img_fd, vfs)

    def _on_signal(_sig: int, _frame: object) -> None:
        server.stop_event.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    def _watch_stop_unmount() -> None:
        server.stop_event.wait()
        unmount_fuse_path(mount_point, lazy=True)

    threading.Thread(target=_watch_stop_unmount, daemon=True).start()

    # Watch stdin pipe: if parent exits or crashes, automatically unmount and quit.
    def _watch_parent() -> None:
        try:
            while True:
                chunk = os.read(0, 64)
                if not chunk:
                    break
        except OSError:
            pass
        server.stop_event.set()

    threading.Thread(target=_watch_parent, daemon=True).start()

    # Signal readiness to parent via stdout (single line with FS type & volume label).
    sys.stdout.write(f"READY\t{vfs.fs_type}\t{vfs.volume_label}\n")
    sys.stdout.flush()

    try:
        server.serve(num_workers=8)
    finally:
        try:
            os.close(fuse_fd)
        except OSError:
            pass
        try:
            os.close(img_fd)
        except OSError:
            pass
    return 0


def mount_iso_fuse(
    iso_path: Path,
    mount_point: Path,
    *,
    timeout: float = 10.0,
) -> tuple[subprocess.Popen[str], str, str]:
    """Start a background silent FUSE mount process for `iso_path` at `mount_point`.

    Returns `(process, fs_type, volume_label)`. Caller must keep `process.stdin`
    open for the lifetime of the mount; closing it or calling `unmount_fuse_path`
    cleanly tears down the mount.
    """
    if find_fusermount() is None:
        raise RuntimeError("fusermount3 / fusermount not available")

    mount_point.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, "--fuse-iso", str(iso_path), str(mount_point)]
    else:
        pkg_root = str(Path(__file__).resolve().parents[2])
        existing_pp = env.get("PYTHONPATH", "")
        if pkg_root not in existing_pp.split(os.pathsep):
            env["PYTHONPATH"] = f"{pkg_root}{os.pathsep}{existing_pp}" if existing_pp else pkg_root
        cmd = [sys.executable, "-m", "galgame_manager.core.fuse_iso", str(iso_path), str(mount_point)]

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )

    ready_line = ""
    err_lines: list[str] = []

    def _read_ready() -> None:
        nonlocal ready_line
        if proc.stdout is not None:
            ready_line = proc.stdout.readline()

    t = threading.Thread(target=_read_ready, daemon=True)
    t.start()
    t.join(timeout=timeout)

    if not ready_line.startswith("READY\t"):
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
        t.join(timeout=0.5)
        if proc.stderr is not None:
            try:
                stderr_txt = proc.stderr.read()
                if stderr_txt and stderr_txt.strip():
                    err_lines.append(stderr_txt.strip())
            except OSError:
                pass
            finally:
                try:
                    proc.stderr.close()
                except OSError:
                    pass
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        unmount_fuse_path(mount_point, lazy=True)
        detail = "; ".join(err_lines) or f"FUSE mount timed out or failed ({ready_line.strip()})"
        raise RuntimeError(detail)

    if proc.stdout is not None:
        try:
            proc.stdout.close()
        except OSError:
            pass
    if proc.stderr is not None:
        try:
            proc.stderr.close()
        except OSError:
            pass

    parts = ready_line.rstrip("\r\n").split("\t", 2)
    fs_type = parts[1] if len(parts) > 1 else "ISO9660"
    vol_label = parts[2] if len(parts) > 2 else ""

    # Brief wait until kernel reflects the mounted directory
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            if any(mount_point.iterdir()):
                break
        except OSError:
            pass
        time.sleep(0.02)

    return proc, fs_type, vol_label


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.stderr.write("Usage: python -m galgame_manager.core.fuse_iso <iso_path> <mount_point>\n")
        raise SystemExit(2)
    try:
        raise SystemExit(_run_daemon_cli(Path(sys.argv[1]), Path(sys.argv[2])))
    except Exception as exc:
        sys.stderr.write(f"{exc}\n")
        sys.stderr.flush()
        raise SystemExit(1)
