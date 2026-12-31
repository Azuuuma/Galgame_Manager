"""Minimal pure-Python Windows Shell Link (.lnk) target path extractor.

Follows MS-SHLLINK enough to read LinkInfo (LocalBasePath / LocalBasePathUnicode)
and StringData (RELATIVE_PATH) from shortcuts created by Windows installers in
Wine/Proton prefixes.
"""

from __future__ import annotations

import struct
from pathlib import Path

LNK_HEADER_SIZE = 0x4C
LNK_CLSID = bytes.fromhex("0114020000000000c000000000000046")

FLAG_HAS_IDLIST = 0x0001
FLAG_HAS_LINK_INFO = 0x0002
FLAG_HAS_NAME = 0x0004
FLAG_HAS_RELATIVE_PATH = 0x0008
FLAG_HAS_WORKING_DIR = 0x0010
FLAG_IS_UNICODE = 0x0080

LINKINFO_VOLUME_ID_AND_LOCAL_BASE_PATH = 0x0001


def _read_cstr(data: bytes, offset: int, limit: int | None = None) -> str:
    end_limit = len(data) if limit is None else min(len(data), limit)
    if offset < 0 or offset >= end_limit:
        return ""
    end = data.find(b"\x00", offset, end_limit)
    if end == -1:
        end = end_limit
    raw = data[offset:end]
    for enc in ("cp932", "utf-8", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return ""


def _read_cstr_utf16le(data: bytes, offset: int, limit: int | None = None) -> str:
    end_limit = len(data) if limit is None else min(len(data), limit)
    if offset < 0 or offset >= end_limit:
        return ""
    pos = offset
    while pos + 1 < end_limit:
        if data[pos] == 0 and data[pos + 1] == 0:
            break
        pos += 2
    return data[offset:pos].decode("utf-16-le", errors="ignore")


def _join_win_path(base: str, suffix: str) -> str:
    b = base.strip()
    s = suffix.strip()
    if not b:
        return s
    if not s:
        return b
    if b.endswith("\\") or s.startswith("\\"):
        return b + s
    return f"{b}\\{s}"


def _read_counted_string(data: bytes, pos: int, is_unicode: bool) -> tuple[str, int]:
    if pos + 2 > len(data):
        return "", len(data)
    (count,) = struct.unpack_from("<H", data, pos)
    pos += 2
    if is_unicode:
        byte_len = count * 2
        text = data[pos : pos + byte_len].decode("utf-16-le", errors="ignore")
    else:
        byte_len = count
        raw = data[pos : pos + byte_len]
        text = raw.decode("cp932", errors="replace")
    return text, pos + byte_len


def parse_lnk_target(lnk_path: Path) -> str | None:
    """Return the Windows target path inside a `.lnk` file, or None if unavailable."""
    try:
        data = lnk_path.read_bytes()
    except OSError:
        return None
    if len(data) < LNK_HEADER_SIZE:
        return None
    (hdr_size,) = struct.unpack_from("<I", data, 0)
    if hdr_size != LNK_HEADER_SIZE or data[4:20] != LNK_CLSID:
        return None

    (flags,) = struct.unpack_from("<I", data, 20)
    pos = LNK_HEADER_SIZE

    if flags & FLAG_HAS_IDLIST:
        if pos + 2 > len(data):
            return None
        (idlist_size,) = struct.unpack_from("<H", data, pos)
        pos += 2 + idlist_size

    local_base_path: str | None = None
    if flags & FLAG_HAS_LINK_INFO and pos + 28 <= len(data):
        (
            li_size,
            li_hdr_size,
            li_flags,
            _vol_id_off,
            local_base_off,
            _cnrl_off,
            common_suffix_off,
        ) = struct.unpack_from("<IIIIIII", data, pos)
        li_end = min(len(data), pos + max(li_size, 28))
        if li_flags & LINKINFO_VOLUME_ID_AND_LOCAL_BASE_PATH:
            base = ""
            suffix = ""
            if li_hdr_size >= 0x24 and pos + 36 <= li_end:
                (local_base_uni_off, common_suffix_uni_off) = struct.unpack_from(
                    "<II", data, pos + 28
                )
                if local_base_uni_off:
                    base = _read_cstr_utf16le(data, pos + local_base_uni_off, li_end)
                if common_suffix_uni_off:
                    suffix = _read_cstr_utf16le(data, pos + common_suffix_uni_off, li_end)
            if not base and local_base_off:
                base = _read_cstr(data, pos + local_base_off, li_end)
            if not suffix and common_suffix_off:
                suffix = _read_cstr(data, pos + common_suffix_off, li_end)
            combined = _join_win_path(base, suffix)
            if combined:
                local_base_path = combined
        pos += max(li_size, 28)

    if local_base_path:
        return local_base_path

    # Fallback: check StringData RELATIVE_PATH and WORKING_DIR
    is_unicode = bool(flags & FLAG_IS_UNICODE)
    if flags & FLAG_HAS_NAME:
        _, pos = _read_counted_string(data, pos, is_unicode)
    rel = ""
    if flags & FLAG_HAS_RELATIVE_PATH:
        rel, pos = _read_counted_string(data, pos, is_unicode)
    working_dir = ""
    if flags & FLAG_HAS_WORKING_DIR:
        working_dir, pos = _read_counted_string(data, pos, is_unicode)
    if rel:
        if len(rel) >= 2 and rel[1] == ":":
            return rel
        if working_dir and len(working_dir) >= 2 and working_dir[1] == ":":
            clean_rel = rel.lstrip("\\/")
            while clean_rel.startswith(".\\") or clean_rel.startswith("./"):
                clean_rel = clean_rel[2:]
            if not clean_rel.startswith(".."):
                return _join_win_path(working_dir, clean_rel)
        return rel
    return None
