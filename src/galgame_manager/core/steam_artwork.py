"""Automatic Steam custom grid artwork fetcher, local logo/EXE icon extractor, and writer.

Implements a 3-tier cascading artwork pipeline that always selects the highest
available resolution without downscaling:
  1. SteamGridDB API v2 (optional user API key): grids (portrait & wide), heroes,
     transparent logos, and icons sorted by pixel area.
  2. Official Steam Store CDN (zero-config): `_2x` high-DPI assets first, resolved
     via VNDB release external links or Steam Store search.
  3. VNDB + local game folder fallbacks:
     - Portrait cover: full-resolution VNDB cover from official title search.
     - Hero & wide cover: highest-resolution safe VNDB screenshot (or VNDB cover).
     - Logo: highest-resolution `logo*` image in the installed game folder, falling
       back to local `.ico` or the highest-resolution icon embedded in the game's `.exe`.
     - Icon: highest-resolution icon extracted from the game's `.exe` or local `.ico`,
       falling back to the resolved portrait cover when no local icon is found.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import struct
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from ..config import __version__, data_dir, default_steam_root
from ..i18n import get_language, settings_path, tr
from .metadata import (
    COVER_SOURCE_VNDB,
    HttpOpener,
    TitleMatch,
    VNDB_RELEASE_API_URL,
    VndbScreenshot,
    cover_cache_path,
    crop_image_to_portrait_bytes,
    detect_official_title,
    fetch_cover_image,
    inspect_image_header,
    normalize_cover_source,
    normalize_title_text,
)
from .models import ManagedGame
from .steam import (
    SteamShortcutInfo,
    apply_locale_to_launch_options,
    detect_launch_options_locale,
    discover_steam_user_ids,
    is_steam_running,
    read_steam_shortcuts,
    relaunch_steam,
    shutdown_steam,
    steam_restart_guard,
    update_steam_shortcut_fields,
)
from .utils import (
    atomic_write_bytes,
    close_http_error,
    is_subpath,
    load_json_dict,
    safe_resolve,
    update_json_setting,
)

STEAMGRIDDB_API_BASE = "https://www.steamgriddb.com/api/v2"
STEAM_STORE_SEARCH_URL = "https://store.steampowered.com/api/storesearch/"
STEAM_CDN_BASES = (
    "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps",
    "https://cdn.cloudflare.steamstatic.com/steam/apps",
)

_STEAM_URL_APPID_RE = re.compile(r"store\.steampowered\.com/app/(\d+)", re.IGNORECASE)
_LOCAL_LOGO_SKIP_RE = re.compile(
    r"(?:unins|dxsetup|directx|vcredist|redist|setup|install|siglus|krkr|kirikiri|bgi|unity)",
    re.IGNORECASE,
)

# PE resource type IDs
_RT_ICON = 3
_RT_GROUP_ICON = 14

LogCallback = Callable[[str], None]


@dataclass(slots=True)
class ArtworkAsset:
    """Raw image bytes, file extension (`png` or `jpg`), and detected resolution."""

    data: bytes
    ext: str  # "png" | "jpg"
    width: int = 0
    height: int = 0
    source: str = ""

    @property
    def pixel_area(self) -> int:
        return max(0, self.width) * max(0, self.height)


@dataclass(slots=True)
class SteamArtworkBundle:
    """Resolved artwork assets for all five Steam custom library slots."""

    portrait: ArtworkAsset | None = None
    hero: ArtworkAsset | None = None
    logo: ArtworkAsset | None = None
    wide: ArtworkAsset | None = None
    icon: ArtworkAsset | None = None

    def missing_slots(self) -> set[str]:
        missing: set[str] = set()
        for slot in ("portrait", "hero", "logo", "wide", "icon"):
            if getattr(self, slot) is None:
                missing.add(slot)
        return missing


# --- Settings persistence for optional SteamGridDB API key ---


def get_steamgriddb_api_key() -> str:
    """Return the saved SteamGridDB API key (or `STEAMGRIDDB_API_KEY` env override)."""
    raw = load_json_dict(settings_path())
    saved = str(raw.get("steamgriddb_api_key") or "").strip()
    if saved:
        return saved
    return os.environ.get("STEAMGRIDDB_API_KEY", "").strip()


def set_steamgriddb_api_key(api_key: str) -> str:
    """Persist (or clear when empty) the user's optional SteamGridDB API key."""
    cleaned = (api_key or "").strip()
    update_json_setting(settings_path(), "steamgriddb_api_key", cleaned or None)
    return cleaned


# --- Pure-Python image format detection, PNG encoding, ICO & PE EXE icon extraction ---


def detect_image_info(data: bytes) -> tuple[str, int, int] | None:
    """Inspect image bytes and return `(ext, width, height)` for PNG/JPEG/BMP/ICO."""
    info = inspect_image_header(data)
    if info is not None and info[0] in ("png", "jpg", "bmp", "ico"):
        return info
    return None


def _png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + chunk_type + payload + struct.pack(">I", crc)


def encode_rgba_png(width: int, height: int, rgba_rows: list[bytes]) -> bytes:
    """Encode top-to-bottom RGBA scanlines (`width * 4` bytes each) into a valid PNG."""
    raw = b"".join(b"\x00" + row for row in rgba_rows)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(raw, 6)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def _dib_to_rgba_png(
    dib: bytes,
    *,
    has_and_mask: bool,
    pixel_offset_override: int | None = None,
) -> tuple[bytes, int, int] | None:
    """Convert an uncompressed Windows DIB (ICO/RT_ICON or BMP payload) to RGBA PNG."""
    if len(dib) < 40:
        return None
    bi_size = struct.unpack_from("<I", dib, 0)[0]
    if bi_size < 40 or bi_size > len(dib):
        return None
    bi_width, bi_height = struct.unpack_from("<ii", dib, 4)
    bi_bpp = struct.unpack_from("<H", dib, 14)[0]
    bi_comp = struct.unpack_from("<I", dib, 16)[0]
    bi_clr_used = struct.unpack_from("<I", dib, 32)[0]
    if bi_comp not in (0, 3) or bi_bpp not in (1, 4, 8, 24, 32):
        return None

    w = abs(bi_width)
    raw_h = abs(bi_height)
    h = (raw_h // 2) if has_and_mask else raw_h
    if w <= 0 or h <= 0 or w > 4096 or h > 4096:
        return None
    bottom_up = bi_height > 0

    palette: list[tuple[int, int, int]] = []
    pal_bytes = 0
    if bi_bpp <= 8:
        num_colors = bi_clr_used if bi_clr_used > 0 else (1 << bi_bpp)
        pal_bytes = num_colors * 4
        if bi_size + pal_bytes > len(dib):
            return None
        for idx in range(num_colors):
            b, g, r, _ = struct.unpack_from("<BBBB", dib, bi_size + idx * 4)
            palette.append((r, g, b))
    elif bi_comp == 3 and bi_size == 40:
        # BI_BITFIELDS masks (12 bytes) follow a 40-byte BITMAPINFOHEADER
        pal_bytes = 12

    xor_off = pixel_offset_override if pixel_offset_override is not None else (bi_size + pal_bytes)
    xor_stride = ((w * bi_bpp + 31) // 32) * 4
    if xor_off + xor_stride * h > len(dib):
        return None

    and_off = xor_off + xor_stride * h
    and_stride = ((w + 31) // 32) * 4
    use_and = has_and_mask and (and_off + and_stride * h <= len(dib))

    # For 32bpp icons, detect whether a real alpha channel is present or all alpha bytes are zero.
    use_32bpp_alpha = False
    if bi_bpp == 32:
        for row_idx in range(h):
            base = xor_off + row_idx * xor_stride
            for x in range(w):
                if dib[base + x * 4 + 3] != 0:
                    use_32bpp_alpha = True
                    break
            if use_32bpp_alpha:
                break

    rgba_rows: list[bytes] = []
    for y_out in range(h):
        y_src = (h - 1 - y_out) if bottom_up else y_out
        xor_row = xor_off + y_src * xor_stride
        and_row = and_off + y_src * and_stride
        row_buf = bytearray(w * 4)
        for x in range(w):
            masked = False
            if use_and:
                masked = bool((dib[and_row + (x >> 3)] >> (7 - (x & 7))) & 1)
            if bi_bpp == 32:
                b = dib[xor_row + x * 4]
                g = dib[xor_row + x * 4 + 1]
                r = dib[xor_row + x * 4 + 2]
                a = dib[xor_row + x * 4 + 3] if use_32bpp_alpha else (0 if masked else 255)
            elif bi_bpp == 24:
                b = dib[xor_row + x * 3]
                g = dib[xor_row + x * 3 + 1]
                r = dib[xor_row + x * 3 + 2]
                a = 0 if masked else 255
            elif bi_bpp == 8:
                cidx = dib[xor_row + x]
                r, g, b = palette[cidx] if cidx < len(palette) else (0, 0, 0)
                a = 0 if masked else 255
            elif bi_bpp == 4:
                byte_val = dib[xor_row + (x >> 1)]
                cidx = (byte_val >> 4) if (x & 1) == 0 else (byte_val & 0x0F)
                r, g, b = palette[cidx] if cidx < len(palette) else (0, 0, 0)
                a = 0 if masked else 255
            else:  # 1bpp
                cidx = (dib[xor_row + (x >> 3)] >> (7 - (x & 7))) & 1
                r, g, b = palette[cidx] if cidx < len(palette) else (0, 0, 0)
                a = 0 if masked else 255
            dst = x * 4
            row_buf[dst] = r
            row_buf[dst + 1] = g
            row_buf[dst + 2] = b
            row_buf[dst + 3] = a
        rgba_rows.append(bytes(row_buf))

    return encode_rgba_png(w, h, rgba_rows), w, h


def bmp_bytes_to_png(data: bytes) -> tuple[bytes, int, int] | None:
    """Convert standalone `.bmp` bytes into an RGBA PNG `(png_bytes, width, height)`."""
    if len(data) < 54 or data[:2] != b"BM":
        return None
    pixel_off = struct.unpack_from("<I", data, 10)[0]
    if pixel_off < 54 or pixel_off > len(data):
        return None
    return _dib_to_rgba_png(data[14:], has_and_mask=False, pixel_offset_override=pixel_off - 14)


def _icon_frame_to_png(payload: bytes) -> tuple[bytes, int, int] | None:
    """Decode a single ICO / RT_ICON frame (embedded PNG or DIB) to `(png_bytes, w, h)`."""
    if len(payload) >= 24 and payload[:8] == b"\x89PNG\r\n\x1a\n":
        info = detect_image_info(payload)
        if info is not None and info[0] == "png":
            return payload, info[1], info[2]
        return None
    return _dib_to_rgba_png(payload, has_and_mask=True)


def extract_ico_best_png(data: bytes) -> tuple[bytes, int, int] | None:
    """Extract the highest-resolution frame from `.ico` bytes as RGBA PNG."""
    if len(data) < 22 or data[:4] != b"\x00\x00\x01\x00":
        return None
    count = struct.unpack_from("<H", data, 4)[0]
    entries: list[tuple[int, int, int, int]] = []
    for idx in range(min(count, 64)):
        off = 6 + idx * 16
        if off + 16 > len(data):
            break
        w = data[off] or 256
        h = data[off + 1] or 256
        bpp = struct.unpack_from("<H", data, off + 6)[0]
        size, img_off = struct.unpack_from("<II", data, off + 8)
        if img_off + size <= len(data) and size > 0:
            entries.append((w * h, bpp, img_off, size))
    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for _area, _bpp, img_off, size in entries:
        decoded = _icon_frame_to_png(data[img_off : img_off + size])
        if decoded is not None:
            return decoded
    return None


def _parse_pe_rsrc_icons(exe_path: Path, *, max_rsrc_bytes: int = 32 * 1024 * 1024) -> list[tuple[int, int, bytes]]:
    """Read icon frames from a Windows PE executable's resource section without loading the full file."""
    try:
        file_size = exe_path.stat().st_size
        if file_size < 128:
            return []
        with exe_path.open("rb") as f:
            dos = f.read(64)
            if len(dos) < 64 or dos[:2] != b"MZ":
                return []
            pe_off = struct.unpack_from("<I", dos, 0x3C)[0]
            if pe_off + 24 > file_size:
                return []
            f.seek(pe_off)
            pe_hdr = f.read(24)
            if len(pe_hdr) < 24 or pe_hdr[:4] != b"PE\x00\x00":
                return []
            num_sections = struct.unpack_from("<H", pe_hdr, 6)[0]
            opt_size = struct.unpack_from("<H", pe_hdr, 20)[0]
            if num_sections == 0 or num_sections > 96 or opt_size < 96:
                return []
            opt_and_secs = f.read(opt_size + num_sections * 40)
            if len(opt_and_secs) < opt_size + num_sections * 40:
                return []

            opt_magic = struct.unpack_from("<H", opt_and_secs, 0)[0]
            if opt_magic == 0x10B and opt_size >= 120:  # PE32
                dd_count = struct.unpack_from("<I", opt_and_secs, 92)[0]
                dd_base = 96
            elif opt_magic == 0x20B and opt_size >= 136:  # PE32+
                dd_count = struct.unpack_from("<I", opt_and_secs, 108)[0]
                dd_base = 112
            else:
                return []
            if dd_count < 3:
                return []
            rsrc_rva, rsrc_dir_size = struct.unpack_from("<II", opt_and_secs, dd_base + 16)
            if rsrc_rva == 0 or rsrc_dir_size == 0:
                return []

            sections: list[tuple[int, int, int, int]] = []
            rsrc_sec: tuple[int, int, int, int] | None = None
            for i in range(num_sections):
                soff = opt_size + i * 40
                vsize, va, raw_size, raw_ptr = struct.unpack_from("<IIII", opt_and_secs, soff + 8)
                sec = (va, max(vsize, raw_size), raw_ptr, raw_size)
                sections.append(sec)
                if va <= rsrc_rva < va + max(vsize, raw_size):
                    rsrc_sec = sec
            if rsrc_sec is None:
                return []

            sec_va, _sec_span, sec_raw_ptr, sec_raw_size = rsrc_sec
            rsrc_file_off = sec_raw_ptr + (rsrc_rva - sec_va)
            read_len = min(sec_raw_size - (rsrc_rva - sec_va), max(rsrc_dir_size, sec_raw_size), max_rsrc_bytes)
            if read_len <= 16 or rsrc_file_off >= file_size:
                return []
            f.seek(rsrc_file_off)
            rsrc = f.read(read_len)

            def _read_rva(rva: int, size: int) -> bytes | None:
                if size <= 0 or size > 8 * 1024 * 1024:
                    return None
                if rsrc_rva <= rva and (rva - rsrc_rva) + size <= len(rsrc):
                    rel = rva - rsrc_rva
                    return rsrc[rel : rel + size]
                for va, span, rptr, rsize in sections:
                    if va <= rva < va + span and (rva - va) + size <= rsize:
                        f.seek(rptr + (rva - va))
                        blob = f.read(size)
                        return blob if len(blob) == size else None
                return None

            def _iter_dir(dir_off: int) -> list[tuple[int, bool, int]]:
                if dir_off < 0 or dir_off + 16 > len(rsrc):
                    return []
                named, by_id = struct.unpack_from("<HH", rsrc, dir_off + 12)
                total = min(named + by_id, 512)
                items: list[tuple[int, bool, int]] = []
                for idx in range(total):
                    eoff = dir_off + 16 + idx * 8
                    if eoff + 8 > len(rsrc):
                        break
                    name_or_id, data_off = struct.unpack_from("<II", rsrc, eoff)
                    is_subdir = bool(data_off & 0x80000000)
                    items.append((name_or_id, is_subdir, data_off & 0x7FFFFFFF))
                return items

            def _first_leaf_bytes(node_off: int) -> bytes | None:
                for _lang_id, is_sub, child_off in _iter_dir(node_off):
                    if is_sub:
                        continue
                    if child_off + 16 <= len(rsrc):
                        data_rva, data_size = struct.unpack_from("<II", rsrc, child_off)
                        return _read_rva(data_rva, data_size)
                return None

            icons_by_id: dict[int, bytes] = {}
            group_blobs: list[tuple[int, bytes]] = []
            for type_id, is_sub, child_off in _iter_dir(0):
                if not is_sub or (type_id & 0x80000000):
                    continue
                if type_id == _RT_ICON:
                    for icon_id, sub2, off2 in _iter_dir(child_off):
                        if sub2 and not (icon_id & 0x80000000):
                            blob = _first_leaf_bytes(off2)
                            if blob:
                                icons_by_id[icon_id] = blob
                elif type_id == _RT_GROUP_ICON:
                    for grp_id, sub2, off2 in _iter_dir(child_off):
                        if sub2:
                            blob = _first_leaf_bytes(off2)
                            if blob:
                                # Named groups sort after numeric ID 1 (the main app icon).
                                sort_k = (1, 0) if (grp_id & 0x80000000) else (0, grp_id)
                                group_blobs.append((sort_k[0] * 1_000_000 + sort_k[1], blob))

            candidates: list[tuple[int, int, bytes]] = []
            group_blobs.sort(key=lambda pair: pair[0])
            for grp_rank, (_gid, gblob) in enumerate(group_blobs):
                if len(gblob) < 6:
                    continue
                _reserved, res_type, count = struct.unpack_from("<HHH", gblob, 0)
                if res_type != 1:
                    continue
                for idx in range(min(count, 64)):
                    eoff = 6 + idx * 14
                    if eoff + 14 > len(gblob):
                        break
                    w = gblob[eoff] or 256
                    h = gblob[eoff + 1] or 256
                    bpp = struct.unpack_from("<H", gblob, eoff + 6)[0]
                    nid = struct.unpack_from("<H", gblob, eoff + 12)[0]
                    payload = icons_by_id.get(nid)
                    if payload:
                        # Prefer highest resolution; break ties in favor of main group (grp_rank == 0) and bpp.
                        area = w * h
                        tie = (1000 if grp_rank == 0 else 0) + bpp
                        candidates.append((area, tie, payload))
            if not candidates and icons_by_id:
                for payload in icons_by_id.values():
                    candidates.append((0, 0, payload))
            candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
            return candidates
    except OSError:
        return []


def extract_exe_best_icon_png(exe_path: Path) -> tuple[bytes, int, int] | None:
    """Extract the highest-resolution embedded icon from a Windows `.exe` as RGBA PNG."""
    if not exe_path.is_file():
        return None
    best: tuple[bytes, int, int] | None = None
    for _est_area, _tie, payload in _parse_pe_rsrc_icons(exe_path):
        decoded = _icon_frame_to_png(payload)
        if decoded is None:
            continue
        if best is None or (decoded[1] * decoded[2]) > (best[1] * best[2]):
            best = decoded
            if decoded[1] >= 256 and decoded[2] >= 256:
                break
    return best


def _bytes_to_artwork_asset(raw: bytes, source: str) -> ArtworkAsset | None:
    """Convert raw PNG/JPEG/BMP/ICO bytes into a Steam-compatible `ArtworkAsset`."""
    info = detect_image_info(raw)
    if info is None:
        return None
    ext, w, h = info
    if ext in ("png", "jpg"):
        return ArtworkAsset(data=raw, ext=ext, width=w, height=h, source=source)
    if ext == "bmp":
        converted = bmp_bytes_to_png(raw)
        if converted is not None:
            return ArtworkAsset(data=converted[0], ext="png", width=converted[1], height=converted[2], source=source)
        return None
    if ext == "ico":
        converted = extract_ico_best_png(raw)
        if converted is not None:
            return ArtworkAsset(data=converted[0], ext="png", width=converted[1], height=converted[2], source=source)
        return None
    return None


def _load_local_image_as_asset(path: Path, source: str) -> ArtworkAsset | None:
    """Load a local PNG/JPEG/BMP/ICO file into a Steam-compatible `ArtworkAsset`."""
    try:
        size = path.stat().st_size
        if size <= 0 or size > 20 * 1024 * 1024:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    return _bytes_to_artwork_asset(raw, source)


def _iter_shallow_files(root: Path, *, max_depth: int = 2, max_files: int = 600) -> list[Path]:
    """Return files up to `max_depth` levels under `root` in breadth-first order."""
    if not root.is_dir():
        return []
    found: list[Path] = []
    queue: list[tuple[Path, int]] = [(root, 0)]
    while queue and len(found) < max_files:
        cur, depth = queue.pop(0)
        try:
            entries = sorted(cur.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith("."):
                continue
            try:
                if entry.is_file():
                    found.append(entry)
                    if len(found) >= max_files:
                        break
                elif entry.is_dir() and depth < max_depth:
                    queue.append((entry, depth + 1))
            except OSError:
                continue
    return found


def find_local_game_icon(game_dir: Path | None, exe_path: Path | None = None) -> ArtworkAsset | None:
    """Extract the highest-resolution game icon from the installed `.exe` or local `.ico` files."""
    candidates: list[ArtworkAsset] = []
    if exe_path is not None and exe_path.is_file():
        res = extract_exe_best_icon_png(exe_path)
        if res is not None:
            candidates.append(ArtworkAsset(data=res[0], ext="png", width=res[1], height=res[2], source="local_exe_icon"))

    if game_dir is not None and game_dir.is_dir():
        exe_stem = exe_path.stem.lower() if exe_path is not None else ""
        ico_files: list[Path] = []
        extra_exes: list[Path] = []
        for p in _iter_shallow_files(game_dir, max_depth=1, max_files=300):
            suf = p.suffix.lower()
            if suf == ".ico" and not _LOCAL_LOGO_SKIP_RE.search(p.stem):
                ico_files.append(p)
            elif suf == ".exe" and (exe_path is None or p.resolve() != exe_path.resolve()):
                if not _LOCAL_LOGO_SKIP_RE.search(p.stem):
                    extra_exes.append(p)

        ico_files.sort(key=lambda p: (0 if p.stem.lower() == exe_stem else 1, p.name.lower()))
        for ico in ico_files[:10]:
            asset = _load_local_image_as_asset(ico, "local_ico")
            if asset is not None:
                candidates.append(asset)
        if not candidates:
            for ex in extra_exes[:5]:
                res = extract_exe_best_icon_png(ex)
                if res is not None:
                    candidates.append(
                        ArtworkAsset(data=res[0], ext="png", width=res[1], height=res[2], source="local_exe_icon")
                    )

    if not candidates:
        return None
    candidates.sort(key=lambda a: (a.pixel_area, 1 if a.source == "local_exe_icon" else 0), reverse=True)
    return candidates[0]


def find_local_game_logo(game_dir: Path | None, exe_path: Path | None = None) -> ArtworkAsset | None:
    """Find the highest-resolution logo in the installed game folder, falling back to `.ico`/`.exe` icon."""
    if game_dir is not None and game_dir.is_dir():
        logo_candidates: list[tuple[int, int, ArtworkAsset]] = []
        for p in _iter_shallow_files(game_dir, max_depth=2, max_files=600):
            suf = p.suffix.lower()
            if suf not in (".png", ".jpg", ".jpeg", ".bmp", ".ico"):
                continue
            stem_low = p.stem.lower()
            if "logo" not in stem_low or _LOCAL_LOGO_SKIP_RE.search(stem_low):
                continue
            asset = _load_local_image_as_asset(p, "local_logo")
            if asset is None or (asset.width > 0 and asset.height > 0 and (asset.width < 32 or asset.height < 16)):
                continue
            # Prefer transparent-capable PNGs and highest resolution.
            ext_rank = 1 if asset.ext == "png" else 0
            logo_candidates.append((asset.pixel_area, ext_rank, asset))
        if logo_candidates:
            logo_candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
            return logo_candidates[0][2]

    icon_asset = find_local_game_icon(game_dir, exe_path)
    if icon_asset is not None:
        return ArtworkAsset(
            data=icon_asset.data,
            ext=icon_asset.ext,
            width=icon_asset.width,
            height=icon_asset.height,
            source=f"{icon_asset.source}_as_logo",
        )
    return None


# --- HTTP helpers & title similarity ---


def _http_get_bytes(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 8.0,
    max_bytes: int = 25 * 1024 * 1024,
    opener: HttpOpener | None = None,
) -> bytes | None:
    clean_url = url.strip()
    if not clean_url.startswith(("https://", "http://")):
        return None
    req_headers = {
        "User-Agent": f"Galgame_Manager/{__version__}",
        "Accept": "*/*",
    }
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(clean_url, headers=req_headers, method="GET")
    try:
        ctx = opener(req, timeout) if opener is not None else urllib.request.urlopen(req, timeout=timeout)
        with ctx as resp:
            data = resp.read(max_bytes + 1)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        close_http_error(exc)
        return None
    if not data or len(data) > max_bytes:
        return None
    return data


def _http_get_json(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 6.0,
    opener: HttpOpener | None = None,
) -> Any:
    raw = _http_get_bytes(
        url,
        headers={"Accept": "application/json", **(headers or {})},
        timeout=timeout,
        max_bytes=4 * 1024 * 1024,
        opener=opener,
    )
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None


def _download_image_asset(
    url: str,
    source: str,
    *,
    timeout: float = 10.0,
    opener: HttpOpener | None = None,
) -> ArtworkAsset | None:
    raw = _http_get_bytes(
        url,
        headers={"Accept": "image/png,image/jpeg,image/*;q=0.8"},
        timeout=timeout,
        opener=opener,
    )
    if not raw:
        return None
    return _bytes_to_artwork_asset(raw, source)


def _title_similarity(query: str, candidate: str) -> float:
    qn = normalize_title_text(query)
    cn = normalize_title_text(candidate)
    if not qn or not cn:
        return 0.0
    if qn == cn:
        return 1.0
    if qn in cn or cn in qn:
        ratio = min(len(qn), len(cn)) / max(len(qn), len(cn))
        return 0.72 + 0.25 * ratio
    return SequenceMatcher(None, qn, cn).ratio() * 0.92


# --- Official Steam Store AppID discovery & high-res Steam CDN fetcher ---


def lookup_steam_appid_from_vndb(
    vndb_id: str,
    *,
    timeout: float = 5.0,
    opener: HttpOpener | None = None,
) -> int | None:
    """Query VNDB Kana `/release` for an official Steam store release linked to `vndb_id`."""
    vid = (vndb_id or "").strip()
    if not vid:
        return None
    payload = json.dumps(
        {
            "filters": ["and", ["vn", "=", ["id", "=", vid]], ["extlink", "=", "steam"]],
            "fields": "extlinks{url,id,name}",
            "results": 10,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        VNDB_RELEASE_API_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"Galgame_Manager/{__version__}",
        },
        method="POST",
    )
    try:
        ctx = opener(req, timeout) if opener is not None else urllib.request.urlopen(req, timeout=timeout)
        with ctx as resp:
            raw = resp.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
        data = json.loads(raw)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        close_http_error(exc)
        return None

    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        return None
    for rel in results:
        if not isinstance(rel, dict):
            continue
        links = rel.get("extlinks")
        if not isinstance(links, list):
            continue
        for lnk in links:
            if not isinstance(lnk, dict):
                continue
            name = str(lnk.get("name") or "").lower()
            lid = str(lnk.get("id") or "").strip()
            url = str(lnk.get("url") or "").strip()
            if name == "steam" and lid.isdigit():
                return int(lid)
            m = _STEAM_URL_APPID_RE.search(url)
            if m:
                return int(m.group(1))
    return None


def search_steam_store_appid(
    titles: list[str],
    *,
    lang: str | None = None,
    timeout: float = 5.0,
    opener: HttpOpener | None = None,
) -> int | None:
    """Search Steam Store's public API and return a verified Steam AppID if strongly matched."""
    clean_titles = [t.strip() for t in titles if t and t.strip()]
    if not clean_titles:
        return None

    code = (lang or "").strip().lower()
    if code == "zh":
        locales: tuple[tuple[str, str], ...] = (("schinese", "CN"), ("japanese", "JP"), ("english", "US"))
    elif code == "en":
        locales = (("english", "US"), ("japanese", "JP"))
    else:
        locales = (("japanese", "JP"), ("english", "US"))

    best_appid: int | None = None
    best_score = 0.0
    tried: set[str] = set()
    for title in clean_titles[:3]:
        norm = normalize_title_text(title)
        if not norm or norm in tried:
            continue
        tried.add(norm)
        for s_lang, cc in locales:
            qs = urllib.parse.urlencode({"term": title, "l": s_lang, "cc": cc})
            data = _http_get_json(f"{STEAM_STORE_SEARCH_URL}?{qs}", timeout=timeout, opener=opener)
            items = data.get("items") if isinstance(data, dict) else None
            if not isinstance(items, list):
                continue
            for item in items[:6]:
                if not isinstance(item, dict):
                    continue
                if item.get("type") not in (None, "app"):
                    continue
                aid = item.get("id")
                name = str(item.get("name") or "").strip()
                if not isinstance(aid, int) or aid <= 0 or not name:
                    continue
                score = max(_title_similarity(t, name) for t in clean_titles)
                if score > best_score:
                    best_score = score
                    best_appid = aid
            if best_score >= 0.95:
                return best_appid
    return best_appid if best_score >= 0.78 else None


def _steam_cdn_slot_filenames(lang: str | None) -> list[tuple[str, tuple[str, ...]]]:
    code = (lang or "").strip().lower()
    if code == "zh":
        return [
            (
                "portrait",
                (
                    "library_600x900_schinese_2x.jpg",
                    "library_600x900_schinese.jpg",
                    "library_600x900_tchinese_2x.jpg",
                    "library_600x900_2x.jpg",
                    "library_600x900.jpg",
                ),
            ),
            (
                "hero",
                (
                    "library_hero_schinese_2x.jpg",
                    "library_hero_schinese.jpg",
                    "library_hero_2x.jpg",
                    "library_hero.jpg",
                ),
            ),
            (
                "logo",
                (
                    "logo_schinese_2x.png",
                    "logo_schinese.png",
                    "logo_2x.png",
                    "logo.png",
                ),
            ),
            (
                "wide",
                (
                    "library_header_schinese_2x.jpg",
                    "header_schinese.jpg",
                    "library_header_2x.jpg",
                    "header_2x.jpg",
                    "capsule_616x353.jpg",
                    "header.jpg",
                ),
            ),
        ]
    if code == "ja":
        return [
            (
                "portrait",
                (
                    "library_600x900_japanese_2x.jpg",
                    "library_600x900_japanese.jpg",
                    "library_600x900_2x.jpg",
                    "library_600x900.jpg",
                ),
            ),
            (
                "hero",
                (
                    "library_hero_japanese_2x.jpg",
                    "library_hero_japanese.jpg",
                    "library_hero_2x.jpg",
                    "library_hero.jpg",
                ),
            ),
            (
                "logo",
                (
                    "logo_japanese_2x.png",
                    "logo_japanese.png",
                    "logo_2x.png",
                    "logo.png",
                ),
            ),
            (
                "wide",
                (
                    "library_header_japanese_2x.jpg",
                    "header_japanese.jpg",
                    "library_header_2x.jpg",
                    "header_2x.jpg",
                    "capsule_616x353.jpg",
                    "header.jpg",
                ),
            ),
        ]
    return [
        ("portrait", ("library_600x900_2x.jpg", "library_600x900.jpg")),
        ("hero", ("library_hero_2x.jpg", "library_hero.jpg")),
        ("logo", ("logo_2x.png", "logo.png")),
        ("wide", ("library_header_2x.jpg", "header_2x.jpg", "capsule_616x353.jpg", "header.jpg")),
    ]


def fetch_steam_cdn_artwork(
    steam_store_appid: int,
    bundle: SteamArtworkBundle,
    *,
    lang: str | None = None,
    timeout: float = 8.0,
    opener: HttpOpener | None = None,
) -> None:
    """Populate missing slots in `bundle` using highest-resolution localized `_2x` Steam CDN assets."""
    if steam_store_appid <= 0:
        return

    for slot, filenames in _steam_cdn_slot_filenames(lang):
        if getattr(bundle, slot) is not None:
            continue
        for fname in filenames:
            asset: ArtworkAsset | None = None
            for base in STEAM_CDN_BASES:
                url = f"{base}/{steam_store_appid}/{fname}"
                cand = _download_image_asset(url, f"steam_cdn:{fname}", timeout=timeout, opener=opener)
                if cand is not None:
                    # Strictly enforce vertical portrait geometry for the portrait slot
                    if slot == "portrait" and cand.width > 0 and cand.height > 0 and cand.height <= cand.width:
                        continue
                    asset = cand
                    break
            if asset is not None:
                setattr(bundle, slot, asset)
                break


# --- SteamGridDB API v2 fetcher (optional API key, highest resolution first) ---


def _sgdb_get(
    path: str,
    api_key: str,
    *,
    timeout: float = 6.0,
    opener: HttpOpener | None = None,
) -> Any:
    data = _http_get_json(
        f"{STEAMGRIDDB_API_BASE}{path}",
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=timeout,
        opener=opener,
    )
    if not isinstance(data, dict) or not data.get("success"):
        return None
    return data.get("data")


def _sgdb_resolve_game_id(
    api_key: str,
    titles: list[str],
    *,
    steam_store_appid: int | None = None,
    timeout: float = 6.0,
    opener: HttpOpener | None = None,
) -> int | None:
    if steam_store_appid is not None and steam_store_appid > 0:
        game = _sgdb_get(f"/games/steam/{steam_store_appid}", api_key, timeout=timeout, opener=opener)
        if isinstance(game, dict) and isinstance(game.get("id"), int):
            return game["id"]

    clean_titles = [t.strip() for t in titles if t and t.strip()]
    best_id: int | None = None
    best_score = 0.0
    tried: set[str] = set()
    for title in clean_titles[:3]:
        norm = normalize_title_text(title)
        if not norm or norm in tried:
            continue
        tried.add(norm)
        encoded = urllib.parse.quote(title, safe="")
        results = _sgdb_get(f"/search/autocomplete/{encoded}", api_key, timeout=timeout, opener=opener)
        if not isinstance(results, list):
            continue
        for entry in results[:8]:
            if not isinstance(entry, dict):
                continue
            gid = entry.get("id")
            name = str(entry.get("name") or "").strip()
            if not isinstance(gid, int) or gid <= 0 or not name:
                continue
            score = max(_title_similarity(t, name) for t in clean_titles)
            if score > best_score:
                best_score = score
                best_id = gid
        if best_score >= 0.95:
            return best_id
    return best_id if best_score >= 0.72 else None


_SGDB_LANG_ALIASES: dict[str, frozenset[str]] = {
    "zh": frozenset({"zh", "zh-cn", "zh-hans", "zh-tw", "zh-hant", "schinese", "tchinese", "chinese"}),
    "ja": frozenset({"ja", "jp", "japanese"}),
    "en": frozenset({"en", "en-us", "english"}),
}


def _safe_int(val: Any) -> int:
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return 0


def _sgdb_pick_highest_res(
    items: list[dict[str, Any]],
    *,
    orientation: str | None = None,  # "portrait" | "wide" | None
    prefer_png: bool = False,
    preferred_lang: str | None = None,
) -> list[dict[str, Any]]:
    """Sort SteamGridDB asset records by language match & highest resolution, preferring clean static art."""
    filtered: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        mime = str(item.get("mime") or "").lower()
        if mime == "image/webp":
            # Steam grid only natively displays PNG/JPEG reliably.
            continue
        w = _safe_int(item.get("width"))
        h = _safe_int(item.get("height"))
        if orientation == "portrait" and not (h > w and w > 0):
            continue
        if orientation == "wide" and not (w > h and h > 0):
            continue
        filtered.append(item)

    lang_set = _SGDB_LANG_ALIASES.get((preferred_lang or "").strip().lower(), frozenset())

    def _rank_key(item: dict[str, Any]) -> tuple[int, int, int, int, int, int]:
        w = _safe_int(item.get("width"))
        h = _safe_int(item.get("height"))
        area = max(0, w) * max(0, h)
        safe = 1 if (not item.get("nsfw") and not item.get("epilepsy") and not item.get("humor")) else 0
        item_lang = str(item.get("language") or "").strip().lower()
        lang_bonus = 1 if (lang_set and item_lang in lang_set) else 0
        png_bonus = 1 if (prefer_png and str(item.get("mime") or "").lower() == "image/png") else 0
        score = _safe_int(item.get("score"))
        return (safe, lang_bonus, png_bonus, area, score, w)

    filtered.sort(key=_rank_key, reverse=True)
    return filtered


def _sgdb_fetch_slot(
    candidates: list[dict[str, Any]],
    source_tag: str,
    *,
    require_portrait: bool = False,
    timeout: float = 10.0,
    opener: HttpOpener | None = None,
) -> ArtworkAsset | None:
    for item in candidates[:4]:
        url = str(item.get("url") or "").strip()
        asset = _download_image_asset(url, source_tag, timeout=timeout, opener=opener)
        if asset is None:
            continue
        if require_portrait and asset.width > 0 and asset.height > 0 and asset.height <= asset.width:
            continue
        return asset
    return None


def fetch_steamgriddb_artwork(
    api_key: str,
    titles: list[str],
    bundle: SteamArtworkBundle,
    *,
    steam_store_appid: int | None = None,
    lang: str | None = None,
    timeout: float = 8.0,
    opener: HttpOpener | None = None,
) -> bool:
    """Populate `bundle` with highest-resolution SteamGridDB assets. Returns True if game matched."""
    key = (api_key or "").strip()
    if not key:
        return False
    game_id = _sgdb_resolve_game_id(
        key,
        titles,
        steam_store_appid=steam_store_appid,
        timeout=timeout,
        opener=opener,
    )
    if game_id is None:
        return False

    # Query all available static PNG/JPEG grids without dimension caps so 2K/4K assets rank first.
    grids = _sgdb_get(
        f"/grids/game/{game_id}?types=static&mimes=image/png,image/jpeg",
        key,
        timeout=timeout,
        opener=opener,
    )
    if isinstance(grids, list):
        if bundle.portrait is None:
            cands = _sgdb_pick_highest_res(grids, orientation="portrait", preferred_lang=lang)
            bundle.portrait = _sgdb_fetch_slot(
                cands, "steamgriddb", require_portrait=True, timeout=timeout, opener=opener
            )
        if bundle.wide is None:
            cands = _sgdb_pick_highest_res(grids, orientation="wide", preferred_lang=lang)
            bundle.wide = _sgdb_fetch_slot(cands, "steamgriddb", timeout=timeout, opener=opener)

    # Dimension-filtered fallback if the general query omitted portrait or wide grids.
    if bundle.portrait is None:
        p_grids = _sgdb_get(
            f"/grids/game/{game_id}?types=static&mimes=image/png,image/jpeg&dimensions=600x900,660x930,342x482",
            key,
            timeout=timeout,
            opener=opener,
        )
        if isinstance(p_grids, list):
            cands = _sgdb_pick_highest_res(p_grids, orientation="portrait", preferred_lang=lang)
            bundle.portrait = _sgdb_fetch_slot(
                cands, "steamgriddb", require_portrait=True, timeout=timeout, opener=opener
            )
    if bundle.wide is None:
        w_grids = _sgdb_get(
            f"/grids/game/{game_id}?types=static&mimes=image/png,image/jpeg&dimensions=920x430,460x215",
            key,
            timeout=timeout,
            opener=opener,
        )
        if isinstance(w_grids, list):
            cands = _sgdb_pick_highest_res(w_grids, orientation="wide", preferred_lang=lang)
            bundle.wide = _sgdb_fetch_slot(cands, "steamgriddb", timeout=timeout, opener=opener)

    if bundle.hero is None:
        heroes = _sgdb_get(
            f"/heroes/game/{game_id}?types=static&mimes=image/png,image/jpeg",
            key,
            timeout=timeout,
            opener=opener,
        )
        if isinstance(heroes, list):
            cands = _sgdb_pick_highest_res(heroes, preferred_lang=lang)
            bundle.hero = _sgdb_fetch_slot(cands, "steamgriddb", timeout=timeout, opener=opener)

    if bundle.logo is None:
        logos = _sgdb_get(
            f"/logos/game/{game_id}?types=static&mimes=image/png",
            key,
            timeout=timeout,
            opener=opener,
        )
        if isinstance(logos, list):
            cands = _sgdb_pick_highest_res(logos, prefer_png=True, preferred_lang=lang)
            bundle.logo = _sgdb_fetch_slot(cands, "steamgriddb", timeout=timeout, opener=opener)

    if bundle.icon is None:
        icons = _sgdb_get(f"/icons/game/{game_id}?types=static", key, timeout=timeout, opener=opener)
        if isinstance(icons, list):
            cands = _sgdb_pick_highest_res(icons, prefer_png=True, preferred_lang=lang)
            bundle.icon = _sgdb_fetch_slot(cands, "steamgriddb", timeout=timeout, opener=opener)

    return True


# --- VNDB + Local Game Folder Fallback ---


def _ensure_portrait_asset(asset: ArtworkAsset) -> ArtworkAsset:
    """Attempt to convert `asset` to vertical portrait (`height > width`), falling back to original if unavailable."""
    if asset.width > 0 and asset.height > 0 and asset.height > asset.width:
        return asset
    cropped = crop_image_to_portrait_bytes(asset.data)
    if cropped:
        converted = _bytes_to_artwork_asset(cropped, f"{asset.source}_portrait_crop")
        if converted is not None:
            return converted
    return asset


def _pick_safe_vndb_screenshots(screenshots: list[VndbScreenshot]) -> list[VndbScreenshot]:
    safe = [s for s in screenshots if s.sexual <= 0.5 and s.violence <= 0.5]
    if not safe:
        safe = [s for s in screenshots if s.sexual <= 1.0 and s.violence <= 1.0]
    if not safe:
        safe = list(screenshots)
    safe.sort(key=lambda s: s.pixel_area, reverse=True)
    return safe


def _resolve_portrait_from_match(
    match: TitleMatch,
    *,
    timeout: float,
    opener: HttpOpener | None,
) -> tuple[ArtworkAsset | None, ArtworkAsset | None]:
    """Check VNDB cover URLs; return `(portrait_asset, best_landscape_fallback)`."""
    best_landscape: ArtworkAsset | None = None
    for url in match.ordered_cover_urls():
        cached = cover_cache_path(url)
        asset: ArtworkAsset | None = None
        if opener is None and cached.is_file():
            asset = _load_local_image_as_asset(cached, "cached_cover")
        if asset is None:
            raw = fetch_cover_image(url, timeout=timeout, opener=opener)
            if raw:
                asset = _bytes_to_artwork_asset(raw, "vndb_cover")
        if asset is None:
            continue
        if asset.height > asset.width and asset.width > 0:
            return asset, best_landscape
        if best_landscape is None or asset.pixel_area > best_landscape.pixel_area:
            best_landscape = asset
    return None, best_landscape


def fetch_steam_artwork(
    display_name: str,
    *,
    game_dir: Path | None = None,
    exe_path: Path | None = None,
    title_match: TitleMatch | None = None,
    cover_portrait_path: Path | None = None,
    prefer_online_portrait: bool = False,
    skip_vndb_lookup: bool = False,
    lang: str | None = None,
    steamgriddb_api_key: str | None = None,
    timeout: float = 8.0,
    opener: HttpOpener | None = None,
    log: LogCallback | None = None,
) -> SteamArtworkBundle:
    """Resolve highest-resolution Steam artwork across SteamGridDB, Steam CDN, VNDB, and local assets."""
    emit = log or (lambda _m: None)
    bundle = SteamArtworkBundle()
    match = title_match
    eff_lang = (lang or get_language() or "zh").strip().lower()

    # Build deduplicated title search candidates prioritizing the active language.
    titles: list[str] = []

    def _add_title(val: str) -> None:
        c = (val or "").strip()
        if c and c not in titles:
            titles.append(c)

    if match is not None:
        _add_title(match.title_for(eff_lang))
        _add_title(match.official_title)
        _add_title(match.romanized)
        for v in match.titles.values():
            _add_title(v)
    _add_title(display_name)

    # Ensure we have VNDB metadata if not already provided.
    if match is None and not skip_vndb_lookup and display_name.strip():
        try:
            matches, _ = detect_official_title(
                [display_name.strip()],
                lang=eff_lang,
                source=COVER_SOURCE_VNDB,
                timeout=min(timeout, 5.0),
                opener=opener,
            )
            if matches and matches[0].score >= 0.72:
                match = matches[0]
                preferred: list[str] = []
                for cand in (
                    match.title_for(eff_lang),
                    match.official_title,
                    match.romanized,
                    *match.titles.values(),
                ):
                    c = (cand or "").strip()
                    if c and c not in preferred:
                        preferred.append(c)
                titles = preferred + [t for t in titles if t not in preferred]
        except Exception:
            pass

    # Discover official Steam Store AppID (used by both SteamGridDB exact lookup and Steam CDN).
    steam_store_appid: int | None = None
    if match is not None and match.vndb_id:
        steam_store_appid = lookup_steam_appid_from_vndb(
            match.vndb_id, timeout=min(timeout, 5.0), opener=opener
        )
    if steam_store_appid is None and titles:
        steam_store_appid = search_steam_store_appid(
            titles, lang=eff_lang, timeout=min(timeout, 5.0), opener=opener
        )

    # Tier 1: Optional SteamGridDB API v2 (highest-resolution community artwork, language preferred).
    sgdb_key = (steamgriddb_api_key if steamgriddb_api_key is not None else get_steamgriddb_api_key()).strip()
    if sgdb_key:
        try:
            if fetch_steamgriddb_artwork(
                sgdb_key,
                titles,
                bundle,
                steam_store_appid=steam_store_appid,
                lang=eff_lang,
                timeout=timeout,
                opener=opener,
            ):
                emit("Steam artwork: fetched high-resolution assets from SteamGridDB")
        except Exception:
            pass

    # Tier 2: Official Steam Store CDN (localized `_schinese`/`_japanese` `_2x` assets first).
    if steam_store_appid is not None and bundle.missing_slots():
        try:
            fetch_steam_cdn_artwork(
                steam_store_appid, bundle, lang=eff_lang, timeout=timeout, opener=opener
            )
        except Exception:
            pass

    # Tier 3a: Forced vertical portrait cover from VNDB and local cache.
    landscape_cover_fallback: ArtworkAsset | None = None
    if bundle.portrait is None:
        cached_local_asset: ArtworkAsset | None = None
        if cover_portrait_path is not None and cover_portrait_path.is_file():
            cached_local_asset = _load_local_image_as_asset(cover_portrait_path, "cached_cover")

        if (
            not prefer_online_portrait
            and cached_local_asset is not None
            and cached_local_asset.height > cached_local_asset.width
        ):
            bundle.portrait = cached_local_asset
        elif match is not None:
            p_asset, l_fb = _resolve_portrait_from_match(
                match, timeout=timeout, opener=opener
            )
            landscape_cover_fallback = l_fb
            if p_asset is not None:
                bundle.portrait = p_asset

        if bundle.portrait is None and cached_local_asset is not None:
            if cached_local_asset.height > cached_local_asset.width:
                bundle.portrait = cached_local_asset
            elif landscape_cover_fallback is None:
                landscape_cover_fallback = cached_local_asset

        if bundle.portrait is None and landscape_cover_fallback is not None:
            bundle.portrait = _ensure_portrait_asset(landscape_cover_fallback)

    # Tier 3b: Highest-resolution safe landscape VNDB screenshots for Hero & Wide cover.
    if (bundle.hero is None or bundle.wide is None) and match is not None and match.screenshots:
        safe_shots = _pick_safe_vndb_screenshots(match.screenshots)
        downloaded_shots: list[ArtworkAsset] = []
        for shot in safe_shots[:5]:
            asset = _download_image_asset(shot.url, "vndb_screenshot", timeout=timeout, opener=opener)
            if asset is not None:
                downloaded_shots.append(asset)
                if len(downloaded_shots) >= 2:
                    break
        if downloaded_shots:
            if bundle.hero is None:
                bundle.hero = downloaded_shots[0]
            if bundle.wide is None:
                bundle.wide = downloaded_shots[1] if len(downloaded_shots) > 1 else downloaded_shots[0]

    if bundle.hero is None and landscape_cover_fallback is not None:
        bundle.hero = landscape_cover_fallback
    if bundle.wide is None and landscape_cover_fallback is not None:
        bundle.wide = landscape_cover_fallback
    if bundle.hero is None and bundle.portrait is not None:
        bundle.hero = bundle.portrait
    if bundle.wide is None and bundle.portrait is not None:
        bundle.wide = bundle.portrait

    # Tier 3c: Local game folder logo (explicit `logo*` image -> `.ico` -> `.exe` icon).
    if bundle.logo is None:
        bundle.logo = find_local_game_logo(game_dir, exe_path)

    # Tier 3d: Local game `.exe` / `.ico` icon (reusing icon fallback from logo when available).
    if bundle.icon is None:
        if bundle.logo is not None and bundle.logo.source.endswith("_as_logo"):
            bundle.icon = ArtworkAsset(
                data=bundle.logo.data,
                ext=bundle.logo.ext,
                width=bundle.logo.width,
                height=bundle.logo.height,
                source=bundle.logo.source.removesuffix("_as_logo"),
            )
        else:
            bundle.icon = find_local_game_icon(game_dir, exe_path) or bundle.portrait

    return bundle


# --- Atomic Steam userdata/<uid>/config/grid writer ---

_SLOT_FILENAMES: dict[str, Callable[[int, str], str]] = {
    "portrait": lambda aid, ext: f"{aid}p.{ext}",
    "hero": lambda aid, ext: f"{aid}_hero.{ext}",
    "logo": lambda aid, ext: f"{aid}_logo.{ext}",
    "wide": lambda aid, ext: f"{aid}.{ext}",
    "icon": lambda aid, ext: f"{aid}_icon.{ext}",
}


def install_steam_grid_artwork(
    appid: int,
    bundle: SteamArtworkBundle,
    *,
    steam_root: Path | None = None,
    user_id: str | None = None,
) -> dict[str, Path]:
    """Write resolved artwork assets into Steam's `userdata/<uid>/config/grid/` directory."""
    root = (steam_root or default_steam_root()).expanduser()
    uid = user_id
    if not uid:
        uids = discover_steam_user_ids(root)
        if not uids:
            return {}
        uid = uids[0]

    grid_dir = root / "userdata" / uid / "config" / "grid"
    grid_dir.mkdir(parents=True, exist_ok=True)
    unsigned_appid = appid & 0xFFFFFFFF

    written: dict[str, Path] = {}
    for slot, fmt_fn in _SLOT_FILENAMES.items():
        asset: ArtworkAsset | None = getattr(bundle, slot)
        if asset is None or not asset.data or asset.ext not in ("png", "jpg"):
            continue
        target = grid_dir / fmt_fn(unsigned_appid, asset.ext)
        # Remove any stale image for the same slot with a different extension.
        for other_ext in ("png", "jpg", "jpeg", "webp"):
            if other_ext == asset.ext:
                continue
            stale = grid_dir / fmt_fn(unsigned_appid, other_ext)
            if stale.is_file():
                try:
                    stale.unlink()
                except OSError:
                    pass
        atomic_write_bytes(target, asset.data)
        written[slot] = target
    return written


def install_local_cover_to_steam_grid(
    appid: int,
    image_path: Path,
    *,
    steam_root: Path | None = None,
    user_id: str | None = None,
) -> Path | None:
    """Sync a user-selected local cover image into Steam's custom portrait grid without restarting Steam."""
    asset = _load_local_image_as_asset(image_path, source="local_cover")
    if asset is None:
        return None
    written = install_steam_grid_artwork(
        appid,
        SteamArtworkBundle(portrait=asset),
        steam_root=steam_root,
        user_id=user_id,
    )
    return written.get("portrait")


@dataclass(slots=True)
class SteamArtworkUpdateResult:
    """Outcome of updating Steam shortcut target, launch locale, and/or custom artwork."""

    appid: int | None
    user_id: str = ""
    written: dict[str, Path] = field(default_factory=dict)
    icon_updated: bool = False
    exe_path: str = ""
    exe_updated: bool = False
    launch_locale: str | None = None
    launch_options_updated: bool = False
    restarted_steam: bool = False
    portrait_cache_path: str = ""
    lang: str = ""
    matched_title_match: TitleMatch | None = None
    error: str = ""


def _resolve_game_shortcut_info(
    game: ManagedGame,
    *,
    steam_root: Path | None = None,
) -> tuple[int | None, str, SteamShortcutInfo | None]:
    """Resolve `(appid, user_id, shortcut_info)` for an installed managed game in a single VDF pass."""
    root = (steam_root or default_steam_root()).expanduser()
    shortcuts = read_steam_shortcuts(root)
    target_appid = (game.steam_appid & 0xFFFFFFFF) if game.steam_appid is not None else None
    target_exe = safe_resolve(Path(game.exe_path)) if game.exe_path else None
    target_dir = safe_resolve(Path(game.game_dir)) if game.game_dir else None
    target_name = (game.name or "").strip().lower()

    if target_appid is not None:
        for sc in shortcuts:
            if sc.appid == target_appid:
                return sc.appid, sc.user_id, sc

    if target_exe is not None:
        for sc in shortcuts:
            if safe_resolve(sc.exe_path) == target_exe:
                return sc.appid, sc.user_id, sc

    if target_dir is not None:
        for sc in shortcuts:
            sc_exe = safe_resolve(sc.exe_path)
            sc_start = safe_resolve(sc.start_dir) if sc.start_dir is not None else None
            if is_subpath(sc_exe, target_dir) or (sc_start is not None and is_subpath(sc_start, target_dir)):
                return sc.appid, sc.user_id, sc

    if target_name:
        for sc in shortcuts:
            if sc.app_name.strip().lower() == target_name:
                return sc.appid, sc.user_id, sc

    if target_appid is not None:
        uids = discover_steam_user_ids(root)
        if uids:
            return target_appid, uids[0], None
    return None, "", None


def read_game_steam_launch_locale(
    game: ManagedGame,
    *,
    steam_root: Path | None = None,
) -> str:
    """Return active UTF-8 locale (`zh_CN.UTF-8`, `ja_JP.UTF-8`, or `en_US.UTF-8`) from a game's Steam shortcut."""
    _appid, _uid, existing_sc = _resolve_game_shortcut_info(game, steam_root=steam_root)
    if existing_sc is None:
        return ""
    return detect_launch_options_locale(existing_sc.launch_options)


def read_game_steam_shortcut_state(
    game: ManagedGame,
    *,
    steam_root: Path | None = None,
) -> tuple[Path | None, str]:
    """Return `(exe_path, launch_locale)` currently configured in Steam for `game`."""
    _appid, _uid, existing_sc = _resolve_game_shortcut_info(game, steam_root=steam_root)
    if existing_sc is None:
        return None, ""
    exe_p = safe_resolve(existing_sc.exe_path) if existing_sc.exe_path else None
    locale_val = detect_launch_options_locale(existing_sc.launch_options)
    return exe_p, locale_val


def update_managed_game_steam_artwork(
    game: ManagedGame,
    *,
    new_exe_path: Path | None = None,
    launch_locale: str | None = None,
    lang: str | None = None,
    steam_root: Path | None = None,
    restart_steam: bool = True,
    opener: HttpOpener | None = None,
    log: LogCallback | None = None,
) -> SteamArtworkUpdateResult:
    """Optionally update a non-Steam shortcut's target `.exe` / locale options and apply artwork."""
    emit = log or (lambda _m: None)
    root = (steam_root or default_steam_root()).expanduser()
    eff_lang = (lang or get_language() or "zh").strip().lower()

    appid, uid, existing_sc = _resolve_game_shortcut_info(game, steam_root=root)
    if appid is None:
        return SteamArtworkUpdateResult(
            appid=None,
            error=tr("lib_steam_art_no_shortcut", name=game.name),
        )

    chosen_exe: Path | None = None
    needs_exe_update = False
    library_exe_changed = False
    new_launch_opts: str | None = None
    needs_launch_opts_update = False

    if new_exe_path is not None or launch_locale is not None:
        if new_exe_path is not None:
            chosen_exe = safe_resolve(new_exe_path)
            if not chosen_exe.is_file():
                return SteamArtworkUpdateResult(
                    appid=appid,
                    user_id=uid,
                    error=tr("dlg_invalid_exe_path"),
                )
        if existing_sc is None:
            return SteamArtworkUpdateResult(
                appid=None,
                error=tr("lib_steam_art_no_shortcut", name=game.name),
            )
        if chosen_exe is not None:
            needs_exe_update = safe_resolve(existing_sc.exe_path) != chosen_exe
            library_exe_changed = (not game.exe_path) or (safe_resolve(Path(game.exe_path)) != chosen_exe)
        if launch_locale is not None:
            new_launch_opts = apply_locale_to_launch_options(existing_sc.launch_options, launch_locale)
            needs_launch_opts_update = new_launch_opts != existing_sc.launch_options

    game_dir = Path(game.game_dir) if game.game_dir else None
    exe_path = chosen_exe or (Path(game.exe_path) if game.exe_path else None)
    cover_str = game.cover_for(eff_lang) or game.cover_portrait
    cover_path = Path(cover_str) if cover_str else None

    # Lookup VNDB metadata in active language first so both Steam & app stay in sync.
    matched_meta: TitleMatch | None = None
    if game.name and game.name.strip():
        queries = [game.name.strip()]
        loc_title = game.title_for(eff_lang)
        if loc_title and loc_title not in queries:
            queries.append(loc_title)
        try:
            matches, _ = detect_official_title(
                queries,
                lang=eff_lang,
                source=normalize_cover_source(game.cover_source),
                timeout=5.0,
                opener=opener,
            )
            if matches and matches[0].score >= 0.72:
                matched_meta = matches[0]
        except Exception:
            matched_meta = None

    # Fetch online & local assets BEFORE closing Steam to keep Steam downtime minimal.
    bundle = fetch_steam_artwork(
        game.name,
        game_dir=game_dir,
        exe_path=exe_path,
        title_match=matched_meta,
        cover_portrait_path=cover_path,
        prefer_online_portrait=True,
        skip_vndb_lookup=bool(game.name and game.name.strip()),
        lang=eff_lang,
        opener=opener,
        log=emit,
    )
    has_artwork = len(bundle.missing_slots()) < 5
    if not has_artwork and not needs_exe_update and not library_exe_changed and not needs_launch_opts_update:
        return SteamArtworkUpdateResult(
            appid=appid,
            user_id=uid,
            error=tr("lib_steam_art_none_found"),
        )

    needs_steam_write = has_artwork or needs_exe_update or needs_launch_opts_update
    written: dict[str, Path] = {}
    icon_updated = False
    exe_changed_in_vdf = False
    launch_opts_changed_in_vdf = False
    with steam_restart_guard(
        root,
        restart_steam=bool(restart_steam and needs_steam_write),
        log=emit,
        is_running_fn=is_steam_running,
        shutdown_fn=shutdown_steam,
        relaunch_fn=relaunch_steam,
    ) as steam_guard:
        if has_artwork:
            written = install_steam_grid_artwork(
                appid,
                bundle,
                steam_root=root,
                user_id=uid or None,
            )
            if written:
                emit(
                    tr(
                        "log_steam_artwork_saved",
                        count=len(written),
                        slots=", ".join(sorted(written)),
                    )
                )
        if needs_exe_update or needs_launch_opts_update or written.get("icon") is not None:
            found, exe_changed_in_vdf, _icon_changed, launch_opts_changed_in_vdf = update_steam_shortcut_fields(
                appid,
                exe_path=chosen_exe if needs_exe_update else None,
                icon_path=written.get("icon"),
                launch_options=new_launch_opts if needs_launch_opts_update else None,
                steam_root=root,
                user_id=uid or None,
            )
            if exe_changed_in_vdf and chosen_exe is not None:
                emit(tr("log_steam_exe_updated", exe=chosen_exe))
            if launch_opts_changed_in_vdf:
                emit(tr("log_steam_launch_opts_updated", opts=new_launch_opts or "-"))
            if written.get("icon") is not None:
                icon_updated = found
    restarted_steam = steam_guard.restarted

    portrait_cache = ""
    if bundle.portrait is not None and bundle.portrait.data:
        try:
            digest = hashlib.sha256(f"{game.game_id}:{appid}:{eff_lang}".encode("utf-8")).hexdigest()[:24]
            dst = data_dir() / "covers" / f"{digest}.{bundle.portrait.ext}"
            atomic_write_bytes(dst, bundle.portrait.data)
            portrait_cache = str(dst)
        except OSError:
            portrait_cache = ""

    return SteamArtworkUpdateResult(
        appid=appid,
        user_id=uid,
        written=written,
        icon_updated=icon_updated,
        exe_path=str(chosen_exe) if chosen_exe is not None else "",
        exe_updated=bool(exe_changed_in_vdf or library_exe_changed),
        launch_locale=launch_locale,
        launch_options_updated=launch_opts_changed_in_vdf,
        restarted_steam=restarted_steam,
        portrait_cache_path=portrait_cache,
        lang=eff_lang,
        matched_title_match=matched_meta,
    )
