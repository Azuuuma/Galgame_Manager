"""Wine/Proton prefix management, atomic drive swapping, fonts, registry, and diffing."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import struct
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..config import cache_dir
from ..i18n import tr
from .lnk_parser import parse_lnk_target
from .models import ExecutableCandidate
from .utils import atomic_symlink, atomic_write_bytes, decode_text_bytes

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

FS_IOC_GETFLAGS = 0x80086601
FS_IOC_SETFLAGS = 0x40086602
FS_CASEFOLD_FL = 0x40000000


def enable_casefold(directory: Path) -> bool:
    """Enable ext4/f2fs kernel case-insensitive directory hashing (`+F`) on an empty directory.

    Requires no root on SteamOS ext4 and is inherited automatically by child directories,
    preventing O(N^2) Wine readdir scans in folders with thousands of game assets.
    Silently returns False on filesystems or platforms that do not support casefold.
    """
    if fcntl is None or not sys.platform.startswith("linux") or struct.calcsize("L") != 8:
        return False
    try:
        directory.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(directory), os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return False
    try:
        buf = bytearray(8)
        fcntl.ioctl(fd, FS_IOC_GETFLAGS, buf, True)
        flags = struct.unpack("L", buf[: struct.calcsize("L")])[0]
        if flags & FS_CASEFOLD_FL:
            return True
        new_buf = bytearray(8)
        struct.pack_into("L", new_buf, 0, flags | FS_CASEFOLD_FL)
        fcntl.ioctl(fd, FS_IOC_SETFLAGS, new_buf, True)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


LogCallback = Callable[[str], None]

PROTECTED_WIN_DIRS = {
    "program files",
    "program files (x86)",
    "programdata",
    "users",
    "windows",
    "common files",
    "public",
    "steamuser",
    "appdata",
    "local",
    "roaming",
    "temp",
}
NESTED_EXE_SUBDIRS = {"bin", "bin32", "bin64", "system", "exe", "game", "data"}

REG_HEADER_RE = re.compile(r"^\[(.+?)\](?:\s+\d+)?(?:\s+#time=[0-9a-fA-F]+)?$")
DRIVE_LETTER_RE = re.compile(r"^([A-Za-z]):[\\/](.*)$")

IGNORED_EXE_RE = re.compile(
    r"(unins\d*|uninstall|uninst|setup|install|dxsetup|vcredist|redist|"
    r"crashpad|crashreport|config|manual|readme|updater|update|register|"
    r"activation|support|directx|dotnet|vc_redist|isxdl|_isdel)",
    re.IGNORECASE,
)

# Common Japanese fonts preinstalled on Linux / SteamOS (Arch / KDE) or bundled.
JP_FONT_SEARCH_DIRS = [
    Path("/usr/share/fonts"),
    Path("/usr/local/share/fonts"),
    Path.home() / ".local/share/fonts",
]

JP_FONT_CANDIDATES: list[tuple[str, str]] = [
    # (filename substring lowercase, logical Windows font face name)
    ("notosanscjk-regular.ttc", "Noto Sans CJK JP"),
    ("notoserifcjk-regular.ttc", "Noto Serif CJK JP"),
    ("notosanscjkjp-regular.otf", "Noto Sans CJK JP"),
    ("notoserifcjkjp-regular.otf", "Noto Serif CJK JP"),
    ("notosansjp-regular.otf", "Noto Sans JP"),
    ("notosansjp-regular.ttf", "Noto Sans JP"),
    ("notosansjp[wght].ttf", "Noto Sans JP"),
    ("ipaexg.ttf", "IPAexGothic"),
    ("ipaexm.ttf", "IPAexMincho"),
    ("ipag.ttf", "IPAGothic"),
    ("ipam.ttf", "IPAMincho"),
    ("vl-gothic-regular.ttf", "VL Gothic"),
    ("takao-pgothic.ttf", "TakaoPGothic"),
    ("ume-pgo4.ttf", "Ume P Gothic"),
    ("ume-gbs4.ttf", "Ume Gothic"),
    ("wqy-zenhei.ttc", "WenQuanYi Zen Hei"),
    ("wqy-microhei.ttc", "WenQuanYi Micro Hei"),
    ("droidsansfallbackfull.ttf", "Droid Sans Fallback"),
]


def resolve_wineprefix(compat_dir: Path) -> Path:
    """Return the actual Wine prefix directory (containing drive_c/dosdevices).

    Steam Proton uses `<compat_dir>/pfx`. `umu-run` uses `<compat_dir>` and
    creates a `<compat_dir>/pfx -> .` symlink. Checking `pfx` first keeps both
    layouts unified.
    """
    compat_dir = compat_dir.expanduser().resolve()
    pfx = compat_dir / "pfx"
    if pfx.exists() or pfx.is_symlink():
        return pfx
    if (compat_dir / "drive_c").exists() or (compat_dir / "system.reg").exists():
        return compat_dir
    return pfx


def set_wine_drive_symlink(pfx: Path, drive_letter: str, target_dir: Path) -> Path:
    """Map `<drive_letter>:` inside `pfx/dosdevices` and drop any stale `<letter>::`."""
    letter = drive_letter.lower().rstrip(":")
    dosdevices = pfx / "dosdevices"
    dosdevices.mkdir(parents=True, exist_ok=True)
    dev_link = dosdevices / f"{letter}::"
    if dev_link.exists() or dev_link.is_symlink():
        dev_link.unlink(missing_ok=True)
    link_path = dosdevices / f"{letter}:"
    atomic_symlink(target_dir, link_path)
    return link_path


def clear_wine_drive_symlink(pfx: Path, drive_letter: str) -> None:
    letter = drive_letter.lower().rstrip(":")
    dosdevices = pfx / "dosdevices"
    for suffix in (":", "::"):
        p = dosdevices / f"{letter}{suffix}"
        if p.exists() or p.is_symlink():
            p.unlink(missing_ok=True)


NOISY_REG_PREFIXES = (
    "volatile environment",
    "control panel\\desktop",
    "control panel\\colors",
    "control panel\\cursors",
    "control panel\\international",
    "software\\wine",
    "software\\microsoft\\cryptography",
    "software\\microsoft\\windows\\currentversion\\explorer\\userassist",
    "software\\microsoft\\windows\\currentversion\\explorer\\recentdocs",
    "software\\microsoft\\windows\\currentversion\\explorer\\shell folders",
    "software\\microsoft\\windows\\currentversion\\explorer\\user shell folders",
    "software\\microsoft\\windows nt\\currentversion\\appcompatflags",
    "software\\microsoft\\windows nt\\currentversion\\fontlink",
    "software\\microsoft\\windows nt\\currentversion\\fontsubstitutes",
    "software\\microsoft\\windows nt\\currentversion\\fonts",
    "system\\currentcontrolset\\control\\session manager",
    "system\\currentcontrolset\\control\\nls",
    "system\\currentcontrolset\\control\\print",
    "system\\currentcontrolset\\hardware profiles",
    "system\\currentcontrolset\\services\\mountmgr",
    "system\\controlset001\\control\\devicecontainers",
    "system\\controlset001\\control\\deviceclasses",
    "system\\controlset001\\control\\class",
    "system\\controlset001\\enum",
)

IGNORED_USER_DIRS = {
    "temp",
    "desktop",
    "start menu",
    "recent",
    "cache",
    "cookies",
    "templates",
    "nethood",
    "printhood",
    "sendto",
}


def read_prefix_dpi(pfx: Path) -> int:
    """Read current HKCU\\Control Panel\\Desktop\\LogPixels from `user.reg` (default 96)."""
    regs = parse_wine_reg(pfx / "user.reg")
    for sec, vals in regs.items():
        if sec.replace("\\\\", "\\").lower() == "control panel\\desktop":
            raw = vals.get('"LogPixels"', "")
            m = re.match(r"^dword:([0-9a-fA-F]+)$", raw.strip())
            if m:
                return max(96, min(int(m.group(1), 16), 480))
    return 96


def _unescape_wine_str_body(s: str) -> str:
    r"""Decode Wine registry string/section escape sequences (including `\xHHHH`) into Python text."""
    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n:
            nxt = s[i + 1]
            if nxt == "\\":
                out.append("\\")
                i += 2
            elif nxt == '"':
                out.append('"')
                i += 2
            elif nxt == "n":
                out.append("\n")
                i += 2
            elif nxt == "r":
                out.append("\r")
                i += 2
            elif nxt == "t":
                out.append("\t")
                i += 2
            elif nxt == "0":
                out.append("\x00")
                i += 2
            elif nxt in ("x", "u") and i + 6 <= n:
                try:
                    out.append(chr(int(s[i + 2 : i + 6], 16)))
                    i += 6
                    continue
                except ValueError:
                    out.append(nxt)
                    i += 2
            else:
                out.append(nxt)
                i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _unescape_wine_quoted(quoted: str) -> str:
    """Decode a Wine registry double-quoted string literal into Python text."""
    s = quoted.strip()
    if s.startswith('"') and s.endswith('"') and len(s) >= 2:
        s = s[1:-1]
    return _unescape_wine_str_body(s)


def escape_wine_reg_str(plain: str) -> str:
    """Encode Python text into Wine's native `system.reg`/`user.reg` string literal format."""
    out: list[str] = []
    for ch in plain:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ord(ch) > 0x7F:
            out.append(f"\\x{ord(ch):04x}")
        else:
            out.append(ch)
    return "".join(out)


_LEGACY_WINE_ESC_RE = re.compile(r"\\\\|\\x([0-9a-f]{4})")
_LEGACY_WINE_SEC_ESC_RE = re.compile(r"\\x([0-9a-f]{4})")


def _decode_wine_hex_match(m: re.Match[str]) -> str:
    hex_str = m.group(1)
    if not hex_str:
        return m.group(0)
    code = int(hex_str, 16)
    # Wine only emits lowercase \xHHHH escapes for non-ASCII (>= 0x80) or control (< 0x20) chars.
    if code >= 0x80 or code < 0x20:
        return chr(code)
    return m.group(0)


def decode_legacy_wine_escapes_in_reg(text: str) -> str:
    r"""Decode leftover Wine `\xHHHH` escapes inside a Windows `.reg` v5.00 text."""
    if "\\x" not in text:
        return text
    out_lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            out_lines.append(_LEGACY_WINE_SEC_ESC_RE.sub(_decode_wine_hex_match, line))
        else:
            out_lines.append(_LEGACY_WINE_ESC_RE.sub(_decode_wine_hex_match, line))
    suffix = "\r\n" if text.endswith("\r\n") else ("\n" if text.endswith("\n") else "")
    return "\r\n".join(out_lines) + suffix


def _encode_reg_hex_utf16le(tag: str, text: str, ensure_double_nul: bool = False) -> str:
    payload = text.encode("utf-16-le")
    if ensure_double_nul:
        while not payload.endswith(b"\x00\x00\x00\x00"):
            payload += b"\x00\x00"
    elif not payload.endswith(b"\x00\x00"):
        payload += b"\x00\x00"
    return f"{tag}:" + ",".join(f"{b:02x}" for b in payload)


def _replace_win_path_plain(text: str, old_win_dir: str, new_win_dir: str) -> tuple[str, int]:
    old_clean = old_win_dir.rstrip("\\/")
    new_clean = new_win_dir.rstrip("\\/")
    pattern = re.compile(re.escape(old_clean) + r'(?=\\|\x00|"|\r|\n|$)', re.IGNORECASE)
    return pattern.subn(lambda _m: new_clean, text)


def _encode_reg_sz_value(plain: str) -> str:
    if "\n" in plain or "\r" in plain:
        return _encode_reg_hex_utf16le("hex(1)", plain)
    esc = plain.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{esc}"'


def wine_value_to_standard_reg(
    raw_val: str,
    *,
    old_win_dir: str | None = None,
    new_win_dir: str | None = None,
) -> tuple[str, int]:
    r"""Convert a Wine `user.reg`/`system.reg` value into valid Windows regedit v5.00 syntax.

    Decodes Wine `\xHHHH` Unicode escapes in quoted strings so Windows `regedit.exe`
    imports Japanese/non-ASCII paths verbatim, and optionally rewrites
    `old_win_dir` -> `new_win_dir` (including inside `str(2):`/`str(7):`).
    """
    val = raw_val.strip()
    rewritten = 0
    m = re.match(r"^str\((\d+)\):(.*)$", val, re.DOTALL)
    if m:
        kind = m.group(1)
        plain = _unescape_wine_quoted(m.group(2))
        if old_win_dir and new_win_dir:
            plain, rewritten = _replace_win_path_plain(plain, old_win_dir, new_win_dir)
        if kind == "2":
            return _encode_reg_hex_utf16le("hex(2)", plain), rewritten
        if kind == "7":
            return _encode_reg_hex_utf16le("hex(7)", plain, ensure_double_nul=True), rewritten
        return _encode_reg_sz_value(plain), rewritten

    if val.startswith('"') and val.endswith('"') and len(val) >= 2:
        plain = _unescape_wine_quoted(val)
        if old_win_dir and new_win_dir:
            plain, rewritten = _replace_win_path_plain(plain, old_win_dir, new_win_dir)
        return _encode_reg_sz_value(plain), rewritten
    return val, rewritten


def _is_noisy_reg_section(win_section: str) -> bool:
    low = win_section.lower()
    for prefix in NOISY_REG_PREFIXES:
        if low == prefix or low.startswith(prefix + "\\"):
            return True
    return False


def build_dpi_reg_text(dpi: int, *, high_dpi_exes: list[str] | None = None) -> str:
    """Build a Windows .reg payload configuring crisp HiDPI scaling & ClearType in Wine.

    Sets `LogPixels`, enables ClearType font smoothing, and marks legacy DPI-unaware
    installers as `~ HIGHDPIAWARE` so Wine 9.17+/11 renders sharp native vector fonts
    instead of bilinear-upscaling a blurry 96 DPI bitmap.
    """
    clamped = max(96, min(int(dpi), 480))
    hex_val = f"{clamped:08x}"
    lines = [
        "Windows Registry Editor Version 5.00",
        "",
        r"[HKEY_CURRENT_USER\Control Panel\Desktop]",
        f'"LogPixels"=dword:{hex_val}',
        '"FontSmoothing"="2"',
        '"FontSmoothingType"=dword:00000002',
        '"FontSmoothingGamma"=dword:00000578',
        '"FontSmoothingOrientation"=dword:00000001',
        "",
        r"[HKEY_CURRENT_USER\Software\Wine\Fonts]",
        f'"LogPixels"=dword:{hex_val}',
        "",
        r"[HKEY_LOCAL_MACHINE\System\CurrentControlSet\Hardware Profiles\Current\Software\Fonts]",
        f'"LogPixels"=dword:{hex_val}',
        "",
    ]
    if clamped > 96:
        lines.append(r"[HKEY_CURRENT_USER\Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers]")
        lines.append('@="~ HIGHDPIAWARE"')
        seen: set[str] = set()
        for raw_exe in high_dpi_exes or []:
            win_exe = raw_exe.strip().replace("/", "\\")
            if not win_exe:
                continue
            low = win_exe.lower()
            if low in seen:
                continue
            seen.add(low)
            esc = win_exe.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'"{esc}"="~ HIGHDPIAWARE"')
        lines.append("")
    else:
        lines.append(r"[HKEY_CURRENT_USER\Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers]")
        lines.append("@=-")
        seen_rst: set[str] = set()
        for raw_exe in high_dpi_exes or []:
            win_exe = raw_exe.strip().replace("/", "\\")
            if not win_exe:
                continue
            low = win_exe.lower()
            if low in seen_rst:
                continue
            seen_rst.add(low)
            esc = win_exe.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'"{esc}"=-')
        lines.append("")
    return "\r\n".join(lines)


def build_cdrom_reg_text(drive_letters: list[str]) -> str:
    """Build a Windows .reg payload declaring drive letters as CD-ROM in Wine."""
    lines = [
        "Windows Registry Editor Version 5.00",
        "",
        r"[HKEY_LOCAL_MACHINE\Software\Wine\Drives]",
    ]
    for letter in drive_letters:
        clean = letter.lower().rstrip(":")
        lines.append(f'"{clean}:"="cdrom"')
    lines.append("")
    return "\r\n".join(lines)


def write_utf16le_reg(text: str, out_path: Path) -> Path:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
    atomic_write_bytes(out_path, b"\xff\xfe" + normalized.encode("utf-16-le"))
    return out_path


def merge_reg_files(reg_paths: list[Path], out_path: Path) -> Path:
    """Merge multiple `.reg` files into one UTF-16LE v5.00 `.reg` file.

    Combining DPI, font, CD-ROM, dotfiles, and user/game registry payloads
    allows a single `regedit.exe /S` container invocation instead of 3-5
    separate Proton cold starts.
    """
    bodies: list[str] = []
    for p in reg_paths:
        if not p.is_file():
            continue
        text = decode_text_bytes(p.read_bytes()) or ""
        lines = text.splitlines()
        cleaned: list[str] = []
        skipped_header = False
        for line in lines:
            s = line.strip()
            if not skipped_header and not s:
                continue
            if not skipped_header and (
                s.startswith("Windows Registry Editor Version 5.00") or s == "REGEDIT4"
            ):
                skipped_header = True
                continue
            skipped_header = True
            cleaned.append(line)
        body = "\r\n".join(cleaned).strip("\r\n")
        if body:
            bodies.append(body)

    merged = "Windows Registry Editor Version 5.00\r\n\r\n" + "\r\n\r\n".join(bodies) + "\r\n"
    return write_utf16le_reg(merged, out_path)


def normalize_reg_file(src_reg: Path, dst_reg: Path) -> Path:
    """Convert a .reg file (Shift-JIS / UTF-8 / UTF-16) into UTF-16LE with BOM."""
    text = decode_text_bytes(src_reg.read_bytes(), strict=True)
    if text is None:
        raise ValueError(tr("err_reg_decode", path=src_reg))

    stripped = text.lstrip()
    if stripped.startswith("REGEDIT4"):
        # Upgrade REGEDIT4 header to v5.00 so regedit accepts UTF-16LE.
        text = stripped.replace("REGEDIT4", "Windows Registry Editor Version 5.00", 1)
    elif not stripped.startswith("Windows Registry Editor Version 5.00"):
        text = "Windows Registry Editor Version 5.00\n\n" + text

    return write_utf16le_reg(text, dst_reg)


def discover_system_jp_fonts(extra_dirs: list[Path] | None = None) -> list[tuple[Path, str]]:
    """Find installed Japanese-capable fonts, ordered by visual preference."""
    dirs = [*(extra_dirs or []), *JP_FONT_SEARCH_DIRS]
    indexed: dict[str, Path] = {}
    for root in dirs:
        if not root.is_dir():
            continue
        for dirpath, _dirnames, filenames in os.walk(root):
            for fname in filenames:
                low = fname.lower()
                if low.endswith((".ttf", ".ttc", ".otf")) and low not in indexed:
                    indexed[low] = Path(dirpath) / fname

    matches: list[tuple[Path, str]] = []
    seen_faces: set[str] = set()
    for needle, face in JP_FONT_CANDIDATES:
        path = indexed.get(needle)
        if path is None:
            for fname, fpath in indexed.items():
                if needle in fname:
                    path = fpath
                    break
        if path is not None and face not in seen_faces:
            matches.append((path, face))
            seen_faces.add(face)
    return matches


def _encode_reg_multi_sz_hex(values: list[str]) -> str:
    """Encode strings as Windows Registry v5.00 UTF-16LE `REG_MULTI_SZ` (`hex(7):...`)."""
    return _encode_reg_hex_utf16le("hex(7)", "\x00".join(values), ensure_double_nul=True)


_CJK_UI_SHIM_VERSION = 1
_CJK_UI_REGULAR_SHIM_NAME = "galgame_cjk_ui_regular.ttc"
_CJK_UI_BOLD_SHIM_NAME = "galgame_cjk_ui_bold.ttc"
_VALID_SFNT_MAGICS = (b"\x00\x01\x00\x00", b"OTTO", b"true")
_SHIM_FONT_REVISION = 0x00640000  # v100.0: always beats Wine/Proton built-in Latin-only fonts


def _sfnt_table_checksum(raw: bytes) -> int:
    pad = (4 - (len(raw) % 4)) % 4
    if pad:
        raw = raw + (b"\x00" * pad)
    total = 0
    for (val,) in struct.iter_unpack(">I", raw):
        total = (total + val) & 0xFFFFFFFF
    return total


def _build_sfnt_name_table(
    family: str,
    subfamily: str,
    full_name: str,
    ps_name: str,
    unique_id: str,
    version_str: str,
) -> bytes:
    records_spec = (
        (0, "CJK UI Font Alias"),
        (1, family),
        (2, subfamily),
        (3, unique_id),
        (4, full_name),
        (5, version_str),
        (6, ps_name),
        (16, family),
        (17, subfamily),
    )
    entries: list[tuple[int, int, int, int, int, int]] = []
    str_blob = bytearray()
    for pid, eid, lid, enc in (
        (1, 0, 0, "ascii"),
        (3, 1, 0x0409, "utf-16-be"),
        (3, 1, 0x0411, "utf-16-be"),
    ):
        for nid, text in records_spec:
            raw = text.encode(enc, errors="replace")
            off = len(str_blob)
            str_blob.extend(raw)
            entries.append((pid, eid, lid, nid, len(raw), off))
    entries.sort(key=lambda e: (e[0], e[1], e[2], e[3]))
    header = struct.pack(">HHH", 0, len(entries), 6 + 12 * len(entries))
    rec_bytes = b"".join(struct.pack(">HHHHHH", *e) for e in entries)
    return header + rec_bytes + bytes(str_blob)


def _iter_ttc_face_offsets(data: bytes) -> list[int]:
    if len(data) < 12:
        return []
    magic = data[:4]
    if magic == b"ttcf":
        _, _maj, _min, num_faces = struct.unpack_from(">4sHHI", data, 0)
        if num_faces == 0 or len(data) < 12 + 4 * num_faces:
            return []
        return list(struct.unpack_from(f">{num_faces}I", data, 12))
    if magic in _VALID_SFNT_MAGICS:
        return [0]
    return []


def _read_sfnt_face_tables(data: bytes, face_offset: int) -> tuple[bytes, dict[bytes, bytes]] | None:
    if face_offset < 0 or face_offset + 12 > len(data):
        return None
    sfnt, num_tables = struct.unpack_from(">4sH", data, face_offset)
    if sfnt not in _VALID_SFNT_MAGICS or num_tables == 0:
        return None
    dir_end = face_offset + 12 + num_tables * 16
    if dir_end > len(data):
        return None
    tables: dict[bytes, bytes] = {}
    for idx in range(num_tables):
        tag, _chk, off, length = struct.unpack_from(">4sIII", data, face_offset + 12 + idx * 16)
        if off + length > len(data):
            return None
        tables[tag] = data[off : off + length]
    if b"head" not in tables or len(tables[b"head"]) < 20:
        return None
    return sfnt, tables


def _read_sfnt_family_name(name_table: bytes) -> str:
    if len(name_table) < 6:
        return ""
    _fmt, count, str_offset = struct.unpack_from(">HHH", name_table, 0)
    if 6 + count * 12 > len(name_table):
        return ""
    fallback = ""
    for idx in range(count):
        pid, eid, lid, nid, length, offset = struct.unpack_from(">HHHHHH", name_table, 6 + idx * 12)
        if nid not in (1, 16):
            continue
        start = str_offset + offset
        end = start + length
        if end > len(name_table):
            continue
        if pid == 3 and eid == 1 and lid == 0x0409:
            val = name_table[start:end].decode("utf-16-be", errors="ignore").strip()
            if nid == 1 and val:
                return val
            if val and not fallback:
                fallback = val
        elif pid == 1 and eid == 0 and lid == 0 and not fallback:
            val = name_table[start:end].decode("latin1", errors="ignore").strip()
            if val:
                fallback = val
    return fallback


def _find_ttc_face_index(data: bytes, target_family: str) -> int | None:
    offsets = _iter_ttc_face_offsets(data)
    target_low = target_family.strip().lower()
    if not target_low or not offsets:
        return None
    for idx, off in enumerate(offsets):
        parsed = _read_sfnt_face_tables(data, off)
        if parsed is None:
            continue
        _sfnt, tables = parsed
        name_tbl = tables.get(b"name")
        if name_tbl is None:
            continue
        if _read_sfnt_family_name(name_tbl).strip().lower() == target_low:
            return idx
    return None


def build_cjk_ui_alias_ttc(
    src_path: Path,
    out_path: Path,
    face_specs: list[tuple[int, str, str, float | None, float | None]],
) -> bool:
    """Build a compact OpenType/TrueType Collection (.ttc) aliasing Windows UI faces to a CJK font.

    Wine's `riched20.dll` + `usp10.dll` queries `GetGlyphIndicesW` directly on the selected
    base font (such as `Tahoma`, `Arial`, `Courier New`, `Microsoft Sans Serif`, or
    `Times New Roman`) without GDI `FontLink` fallback, so Latin-only Wine/Proton fonts
    render Japanese EULA/RichEdit text as missing-glyph boxes. Packing CJK-capable faces
    into a shared-table `.ttc` with a higher `head.fontRevision` lets Wine automatically
    select them over built-in Latin-only fonts without duplicating bulk glyph tables.
    """
    if not face_specs or not src_path.is_file():
        return False
    try:
        data = src_path.read_bytes()
    except OSError:
        return False

    offsets = _iter_ttc_face_offsets(data)
    if not offsets:
        return False

    src_cache: dict[int, tuple[bytes, dict[bytes, bytes]]] = {}
    faces: list[tuple[bytes, dict[bytes, bytes]]] = []
    for raw_idx, family, subfamily, asc_ratio, desc_ratio in face_specs:
        src_idx = max(0, min(raw_idx, len(offsets) - 1))
        if src_idx not in src_cache:
            parsed = _read_sfnt_face_tables(data, offsets[src_idx])
            if parsed is None:
                return False
            src_cache[src_idx] = parsed
        sfnt, base_tables = src_cache[src_idx]
        tables = dict(base_tables)

        head = bytearray(tables[b"head"])
        struct.pack_into(">I", head, 4, _SHIM_FONT_REVISION)
        struct.pack_into(">I", head, 8, 0)
        upem = struct.unpack_from(">H", head, 18)[0] or 1000
        tables[b"head"] = bytes(head)

        if asc_ratio is not None and desc_ratio is not None:
            win_a = max(1, round(upem * asc_ratio))
            win_d = max(1, round(upem * desc_ratio))
            if b"OS/2" in tables and len(tables[b"OS/2"]) >= 78:
                os2 = bytearray(tables[b"OS/2"])
                struct.pack_into(">HH", os2, 74, win_a, win_d)
                tables[b"OS/2"] = bytes(os2)
            if b"hhea" in tables and len(tables[b"hhea"]) >= 10:
                hhea = bytearray(tables[b"hhea"])
                struct.pack_into(">hhh", hhea, 4, win_a, -win_d, 0)
                tables[b"hhea"] = bytes(hhea)

        full_name = family if subfamily == "Regular" else f"{family} {subfamily}"
        ps_name = full_name.replace(" ", "-")
        tables[b"name"] = _build_sfnt_name_table(
            family=family,
            subfamily=subfamily,
            full_name=full_name,
            ps_name=ps_name,
            unique_id=f"{full_name};100.000;CJK",
            version_str="Version 100.000",
        )
        faces.append((sfnt, tables))

    ttc_hdr_size = 12 + 4 * len(faces)
    face_offsets: list[int] = []
    cur = ttc_hdr_size
    for _sfnt, tables in faces:
        face_offsets.append(cur)
        cur += 12 + 16 * len(tables)
    data_start = (cur + 3) & ~3

    unique_blobs: dict[tuple[bytes, bytes], tuple[int, int, int]] = {}
    blob_parts: list[bytes] = []
    cur_data = data_start
    face_dirs: list[bytes] = []

    for sfnt, tables in faces:
        sorted_tags = sorted(tables.keys())
        num_t = len(sorted_tags)
        entry_sel = 0
        max_pow2 = 1
        while max_pow2 * 2 <= num_t:
            max_pow2 *= 2
            entry_sel += 1
        search_range = max_pow2 * 16
        range_shift = num_t * 16 - search_range
        f_hdr = struct.pack(">4sHHHH", sfnt, num_t, search_range, entry_sel, range_shift)
        recs: list[bytes] = []
        for tag in sorted_tags:
            raw = tables[tag]
            key = (tag, raw)
            loc = unique_blobs.get(key)
            if loc is None:
                chk = _sfnt_table_checksum(raw)
                off = cur_data
                pad = (4 - (len(raw) % 4)) % 4
                blob_parts.append(raw + (b"\x00" * pad))
                cur_data += len(raw) + pad
                loc = (off, chk, len(raw))
                unique_blobs[key] = loc
            off, chk, ln = loc
            recs.append(struct.pack(">4sIII", tag, chk, off, ln))
        face_dirs.append(f_hdr + b"".join(recs))

    ttc_hdr = struct.pack(">4sHHI", b"ttcf", 1, 0, len(faces)) + struct.pack(
        f">{len(faces)}I", *face_offsets
    )
    pad_mid = b"\x00" * (data_start - cur)
    out_bytes = ttc_hdr + b"".join(face_dirs) + pad_mid + b"".join(blob_parts)
    try:
        atomic_write_bytes(out_path, out_bytes)
        return True
    except OSError:
        return False


def _copy_file_fast(src: Path, dst: Path) -> None:
    if dst.is_symlink():
        dst.unlink(missing_ok=True)
    cp_bin = shutil.which("cp")
    if cp_bin is not None:
        res = subprocess.run(
            [cp_bin, "-f", "--reflink=auto", str(src), str(dst)],
            capture_output=True,
        )
        if res.returncode == 0 and dst.is_file():
            return
    shutil.copy2(src, dst)


def _install_cjk_ui_font_shims(
    fonts_dir: Path,
    gothic_src: Path,
    gothic_face: str,
    mono_face: str,
    bold_src: Path | None,
) -> list[str]:
    """Generate/reuse cached CJK UI alias TTCs and install them into `fonts_dir`."""
    installed: list[str] = []
    shim_cache = cache_dir() / "cjk_font_shims"

    def _ensure_cached_shim(
        src_font: Path,
        target_name: str,
        subfamily: str,
        include_micross: bool,
    ) -> bool:
        try:
            st = src_font.stat()
        except OSError:
            return False
        sig = (
            f"v{_CJK_UI_SHIM_VERSION}|{src_font.resolve()}|{st.st_size}|{st.st_mtime_ns}"
            f"|{gothic_face}|{mono_face}|{subfamily}|{int(include_micross)}"
        )
        digest = hashlib.sha256(sig.encode("utf-8")).hexdigest()[:16]
        cached_path = shim_cache / f"{subfamily.lower()}_{digest}.ttc"
        if not cached_path.is_file() or cached_path.stat().st_size == 0:
            try:
                raw_data = src_font.read_bytes()
            except OSError:
                return False
            if not _iter_ttc_face_offsets(raw_data):
                return False
            prop_idx = _find_ttc_face_index(raw_data, gothic_face)
            if prop_idx is None:
                prop_idx = 0
            mono_idx = _find_ttc_face_index(raw_data, mono_face)
            if mono_idx is None:
                mono_idx = prop_idx

            specs: list[tuple[int, str, str, float | None, float | None]] = [
                (prop_idx, "Tahoma", subfamily, 2049 / 2048, 423 / 2048),
                (prop_idx, "Arial", subfamily, 1854 / 2048, 434 / 2048),
                (mono_idx, "Courier New", subfamily, 1705 / 2048, 615 / 2048),
                (prop_idx, "Times New Roman", subfamily, 1854 / 2048, 434 / 2048),
            ]
            if include_micross:
                specs.append((prop_idx, "Microsoft Sans Serif", subfamily, 2049 / 2048, 423 / 2048))
            if not build_cjk_ui_alias_ttc(src_font, cached_path, specs):
                return False

        dst = fonts_dir / target_name
        try:
            if dst.is_file() and not dst.is_symlink() and dst.stat().st_size == cached_path.stat().st_size:
                return True
            _copy_file_fast(cached_path, dst)
            return True
        except OSError:
            return False

    if _ensure_cached_shim(gothic_src, _CJK_UI_REGULAR_SHIM_NAME, "Regular", True):
        installed.append(_CJK_UI_REGULAR_SHIM_NAME)
    if bold_src is not None and bold_src.is_file():
        if _ensure_cached_shim(bold_src, _CJK_UI_BOLD_SHIM_NAME, "Bold", False):
            installed.append(_CJK_UI_BOLD_SHIM_NAME)
    return installed


def prepare_japanese_fonts(
    pfx: Path,
    reg_out_path: Path,
    *,
    extra_font_dirs: list[Path] | None = None,
    log: LogCallback | None = None,
) -> Path | None:
    """Copy Japanese fonts into `drive_c/windows/Fonts` and emit FontSubstitutes + FontLink .reg."""
    emit = log or (lambda _m: None)
    fonts = discover_system_jp_fonts(extra_font_dirs)
    if not fonts:
        emit(tr("log_no_jp_fonts"))
        return None

    fonts_dir = pfx / "drive_c" / "windows" / "Fonts"
    fonts_dir.mkdir(parents=True, exist_ok=True)
    existing_font_files = {p.name.lower() for p in fonts_dir.iterdir() if p.is_file()}
    has_msgothic = "msgothic.ttc" in existing_font_files

    gothic_face: str | None = None
    gothic_file: str | None = None
    gothic_src: Path | None = None
    gothic_bold_src: Path | None = None
    mincho_face: str | None = None
    mincho_file: str | None = None
    copied: list[str] = []

    for src_path, face in fonts[:3]:
        dst = fonts_dir / src_path.name
        if not dst.exists():
            try:
                shutil.copy2(src_path, dst)
            except OSError:
                continue
        copied.append(f"{src_path.name} ({face})")
        # Also copy companion Bold weight alongside Regular when available so Wine avoids faux-bold.
        found_bold_src: Path | None = None
        if "regular" in src_path.name.lower():
            bold_name = re.sub(r"regular", "Bold", src_path.name, flags=re.IGNORECASE)
            bold_src = src_path.with_name(bold_name)
            bold_dst = fonts_dir / bold_name
            if bold_src.is_file():
                found_bold_src = bold_src
                if not bold_dst.exists():
                    try:
                        shutil.copy2(bold_src, bold_dst)
                    except OSError:
                        pass
        low_face = face.lower()
        if mincho_face is None and ("serif" in low_face or "mincho" in low_face):
            mincho_face = face
            mincho_file = src_path.name
        if gothic_face is None and ("serif" not in low_face and "mincho" not in low_face):
            gothic_face = face
            gothic_file = src_path.name
            gothic_src = src_path
            gothic_bold_src = found_bold_src

    if not copied:
        return None

    gothic = gothic_face or fonts[0][1]
    gothic_fname = gothic_file or fonts[0][0].name
    mono = "Noto Sans Mono CJK JP" if gothic == "Noto Sans CJK JP" else gothic
    mincho = mincho_face or gothic
    mincho_fname = mincho_file or gothic_fname

    # Install compact CJK-capable UI font alias collections (Tahoma, Arial, Courier New,
    # Times New Roman, Microsoft Sans Serif) so Wine's `riched20.dll` + `usp10.dll`
    # RichEdit controls (which call `GetGlyphIndicesW` directly on the selected base font
    # without GDI FontLink fallback) render Japanese license/EULA text cleanly.
    _install_cjk_ui_font_shims(
        fonts_dir,
        gothic_src or fonts[0][0],
        gothic,
        mono,
        gothic_bold_src,
    )

    # Localized Japanese Windows font face names (escaped as ASCII Unicode literals).
    ms_gothic_jp = "\uff2d\uff33 \u30b4\u30b7\u30c3\u30af"
    ms_pgothic_jp = "\uff2d\uff33 \uff30\u30b4\u30b7\u30c3\u30af"
    ms_ui_gothic_jp = "\uff2d\uff33 \uff35\uff29 \u30b4\u30b7\u30c3\u30af"
    meiryo_jp = "\u30e1\u30a4\u30ea\u30aa"
    meiryo_ui_jp = "\u30e1\u30a4\u30ea\u30aa UI"
    yu_gothic_jp = "\u6e38\u30b4\u30b7\u30c3\u30af"
    yu_gothic_ui_jp = "\u6e38\u30b4\u30b7\u30c3\u30af UI"
    ms_mincho_jp = "\uff2d\uff33 \u660e\u671d"
    ms_pmincho_jp = "\uff2d\uff33 \uff30\u660e\u671d"
    yu_mincho_jp = "\u6e38\u660e\u671d"

    # IMPORTANT Wine `win32u` behavior:
    # 1. If a face is physically installed (Wine's built-in `tahoma.ttf`/`arial.ttf`/
    #    `cour.ttf`/`times.ttf`/`sserife.fon`/etc., Proton's `drive_c/windows/Fonts/*`,
    #    or Linux host fontconfig faces), Wine still selects the physical font AND
    #    explicitly IGNORES `FontLink\SystemLink` for any face listed in `FontSubstitutes`
    #    ("SystemLink entry for substituted font, ignoring"), causing all CJK glyphs to
    #    render as missing-glyph tofu boxes.
    # 2. If `msgothic.ttc` is installed (all modern Valve Proton / GE-Proton builds),
    #    substituting `MS UI Gothic` breaks Wine's built-in `MSGOTHIC.TTC,MS UI Gothic`
    #    SystemLink fallback ("Unable to find file MSGOTHIC.TTC family Noto Sans CJK JP").
    # Therefore:
    # - Physically installed faces MUST use `FontLink\SystemLink` (never `FontSubstitutes`
    #   or `Software\Wine\Fonts\Replacements`), and stale entries are actively deleted (`=-`)
    #   to heal existing prefixes.
    # - Only virtual aliases (`MS Shell Dlg`, `MS Shell Dlg 2`, `Helv`, `Helvetica`, `Tms Rmn`)
    #   and genuinely uninstalled Windows faces (`Segoe UI`, `Meiryo`, `Yu Gothic`,
    #   `MS Mincho`, `Verdana`, etc.) are mapped in `FontSubstitutes` & `Replacements`.
    installed_faces: set[str] = {
        "Tahoma",
        "Arial",
        "Courier New",
        "Times New Roman",
        "MS Sans Serif",
        "MS Serif",
        "Courier",
        "System",
        "Fixedsys",
        "Terminal",
        "DejaVu Sans",
        "DejaVu Serif",
        "DejaVu Sans Mono",
        "Liberation Sans",
        "Liberation Serif",
        "Liberation Mono",
        "Noto Sans",
        "Noto Serif",
        "Noto Mono",
    }
    optional_installed_files: dict[str, tuple[str, ...]] = {
        "micross.ttf": ("Microsoft Sans Serif",),
        "georgia.ttf": ("Georgia",),
        "lucon.ttf": ("Lucida Console",),
        "l_10646.ttf": ("Lucida Sans Unicode",),
        "segoeui.ttf": ("Segoe UI",),
        "verdana.ttf": ("Verdana",),
        "calibri.ttf": ("Calibri",),
        "cambria.ttc": ("Cambria",),
        "consola.ttf": ("Consolas",),
        "msgothic.ttc": (
            "MS Gothic",
            "MS PGothic",
            "MS UI Gothic",
            "@MS Gothic",
            "@MS PGothic",
            ms_gothic_jp,
            ms_pgothic_jp,
        ),
        "msmincho.ttc": (
            "MS Mincho",
            "MS PMincho",
            "@MS Mincho",
            "@MS PMincho",
            ms_mincho_jp,
            ms_pmincho_jp,
        ),
        "meiryo.ttc": ("Meiryo", "Meiryo UI", meiryo_jp, meiryo_ui_jp),
        "yugothm.ttc": ("Yu Gothic", "Yu Gothic UI", yu_gothic_jp, yu_gothic_ui_jp),
        "yugothr.ttc": ("Yu Gothic", "Yu Gothic UI", yu_gothic_jp, yu_gothic_ui_jp),
        "yumin.ttf": ("Yu Mincho", yu_mincho_jp),
    }
    for fname, faces in optional_installed_files.items():
        if fname in existing_font_files:
            installed_faces.update(faces)

    sans_faces = (
        "Tahoma",
        "Segoe UI",
        "Arial",
        "Helvetica",
        "Helv",
        "Microsoft Sans Serif",
        "MS Sans Serif",
        "MS Shell Dlg",
        "MS Shell Dlg 2",
        "System",
        "Lucida Sans Unicode",
        "Verdana",
        "Calibri",
        "Liberation Sans",
        "DejaVu Sans",
        "Noto Sans",
        "MS Gothic",
        "MS PGothic",
        "MS UI Gothic",
        "MSGothic",
        "MSPGothic",
        "Meiryo",
        "Meiryo UI",
        "Yu Gothic",
        "Yu Gothic UI",
        ms_gothic_jp,
        ms_pgothic_jp,
        ms_ui_gothic_jp,
        meiryo_jp,
        meiryo_ui_jp,
        yu_gothic_jp,
        yu_gothic_ui_jp,
    )
    mono_faces = (
        "Courier New",
        "Courier",
        "Consolas",
        "Lucida Console",
        "Fixedsys",
        "Terminal",
        "Liberation Mono",
        "DejaVu Sans Mono",
        "Noto Mono",
    )
    serif_faces = (
        "Times New Roman",
        "Cambria",
        "Georgia",
        "MS Serif",
        "Tms Rmn",
        "Liberation Serif",
        "DejaVu Serif",
        "Noto Serif",
        "MS Mincho",
        "MS PMincho",
        "MSMincho",
        "MSPMincho",
        "Yu Mincho",
        ms_mincho_jp,
        ms_pmincho_jp,
        yu_mincho_jp,
    )
    msgothic_alias_targets = (
        {
            "MSGothic": "MS Gothic",
            "MSPGothic": "MS PGothic",
            ms_ui_gothic_jp: "MS UI Gothic",
        }
        if has_msgothic
        else {}
    )
    candidate_face_maps: list[tuple[str, str]] = [
        *((face, msgothic_alias_targets.get(face, gothic)) for face in sans_faces),
        *((face, mono) for face in mono_faces),
        *((face, mincho) for face in serif_faces),
        ("@MS Gothic", f"@{gothic}"),
        ("@MS PGothic", f"@{gothic}"),
        ("@MS Mincho", f"@{mincho}"),
        ("@MS PMincho", f"@{mincho}"),
    ]
    all_face_maps = [(src, dst) for src, dst in candidate_face_maps if src not in installed_faces]
    stale_subst_faces = [src for src, _dst in candidate_face_maps if src in installed_faces]

    candidate_charset_maps: list[tuple[str, str]] = [
        ("Tahoma", gothic),
        ("Segoe UI", gothic),
        ("Arial", gothic),
        ("MS Sans Serif", gothic),
        ("Microsoft Sans Serif", gothic),
        ("Courier New", mono),
        ("Times New Roman", mincho),
        ("MS Gothic", gothic),
        ("MS PGothic", gothic),
        ("MS UI Gothic", gothic),
        ("MS Mincho", mincho),
        ("MS PMincho", mincho),
    ]
    charset_override_maps = [(src, dst) for src, dst in candidate_charset_maps if src not in installed_faces]
    stale_charset_faces = [src for src, _dst in candidate_charset_maps if src in installed_faces]

    link_entries = [f"{gothic_fname},{gothic}"]
    if has_msgothic:
        link_entries.append("MSGOTHIC.TTC,MS UI Gothic")
    if mincho_fname != gothic_fname or mincho != gothic:
        link_entries.append(f"{mincho_fname},{mincho}")
    link_hex = _encode_reg_multi_sz_hex(link_entries)
    linked_faces = tuple(
        face
        for face in (
            "Tahoma",
            "Arial",
            "Microsoft Sans Serif",
            "MS Sans Serif",
            "MS Serif",
            "Courier New",
            "Courier",
            "Lucida Console",
            "Times New Roman",
            "Georgia",
            "System",
            "Fixedsys",
            "Terminal",
            "DejaVu Sans",
            "DejaVu Serif",
            "DejaVu Sans Mono",
            "Liberation Sans",
            "Liberation Serif",
            "Liberation Mono",
            "Noto Sans",
            "Noto Serif",
            "Noto Mono",
            "Segoe UI",
            "Consolas",
            "Lucida Sans Unicode",
            "Verdana",
            "Calibri",
            "Cambria",
        )
        if face in installed_faces
    )

    font_reg_entries = [f'"{gothic} (TrueType)"="{gothic_fname}"']
    if mono != gothic:
        font_reg_entries.append(f'"{mono} (TrueType)"="{gothic_fname}"')
    if mincho != gothic:
        font_reg_entries.append(f'"{mincho} (TrueType)"="{mincho_fname}"')

    reg_lines = [
        "Windows Registry Editor Version 5.00",
        "",
        r"[HKEY_LOCAL_MACHINE\Software\Microsoft\Windows NT\CurrentVersion\Fonts]",
        *font_reg_entries,
        "",
        r"[HKEY_LOCAL_MACHINE\Software\Microsoft\Windows NT\CurrentVersion\FontSubstitutes]",
        *(f'"{src}"=-' for src in stale_subst_faces),
        *(f'"{src},0"=-' for src in stale_charset_faces),
        *(f'"{src},128"=-' for src in stale_charset_faces),
        *(f'"{src}"="{dst}"' for src, dst in all_face_maps),
        *(f'"{src},0"="{dst}"' for src, dst in charset_override_maps),
        *(f'"{src},128"="{dst}"' for src, dst in charset_override_maps),
        "",
        r"[HKEY_LOCAL_MACHINE\Software\Microsoft\Windows NT\CurrentVersion\FontLink\SystemLink]",
        *(f'"{face}"={link_hex}' for face in linked_faces),
        "",
        r"[HKEY_CURRENT_USER\Software\Wine\Fonts\Replacements]",
        *(f'"{src}"=-' for src in stale_subst_faces),
        *(f'"{src}"="{dst}"' for src, dst in all_face_maps),
        "",
        r"[HKEY_CURRENT_USER\Control Panel\Desktop]",
        '"FontSmoothing"="2"',
        '"FontSmoothingType"=dword:00000002',
        '"FontSmoothingGamma"=dword:00000578',
        '"FontSmoothingOrientation"=dword:00000001',
        "",
    ]
    write_utf16le_reg("\r\n".join(reg_lines), reg_out_path)
    emit(tr("log_jp_fonts_ok", fonts=", ".join(copied)))
    return reg_out_path


def parse_wine_reg(reg_path: Path) -> dict[str, dict[str, str]]:
    """Parse a Wine `user.reg` or `system.reg` file into `{section: {key: raw_value}}`."""
    sections: dict[str, dict[str, str]] = {}
    if not reg_path.is_file():
        return sections
    try:
        lines = reg_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return sections

    current: dict[str, str] | None = None
    buf = ""
    for line in lines:
        if buf:
            buf += "\n" + line
            if line.endswith("\\"):
                continue
            full = buf
            buf = ""
        else:
            if not line or line.startswith((";", "#", "WINE REGISTRY")):
                continue
            m = REG_HEADER_RE.match(line)
            if m:
                sec_name = m.group(1)
                current = sections.setdefault(sec_name, {})
                continue
            if line.endswith("\\"):
                buf = line
                continue
            full = line

        if current is None:
            continue
        if full.startswith("@="):
            current["@"] = full[2:]
        elif full.startswith('"'):
            # Scan past escaped quotes inside the value name.
            idx = 1
            while idx < len(full):
                if full[idx] == "\\" and idx + 1 < len(full):
                    idx += 2
                    continue
                if full[idx] == '"':
                    break
                idx += 1
            if idx + 1 < len(full) and full[idx + 1] == "=":
                key = full[: idx + 1]
                current[key] = full[idx + 2 :]
    return sections


@dataclass(slots=True)
class PrefixSnapshot:
    exes: set[Path]
    lnks: set[Path]
    user_reg: dict[str, dict[str, str]]
    system_reg: dict[str, dict[str, str]]
    dirs: set[Path] | None = None
    user_files: set[Path] | None = None


def _scan_user_profile_files(pfx: Path) -> set[Path]:
    profile = pfx / "drive_c" / "users" / "steamuser"
    files: set[Path] = set()
    if not profile.is_dir():
        return files
    for dirpath, dirnames, filenames in os.walk(profile):
        dp = Path(dirpath)
        dirnames[:] = [d for d in dirnames if d.lower() not in IGNORED_USER_DIRS]
        for fname in filenames:
            if fname.lower().endswith(".lnk"):
                continue
            files.add((dp / fname).resolve())
    return files


def copy_new_user_files(staging_pfx: Path, target_pfx: Path, before_files: set[Path] | None) -> int:
    """Copy non-shortcut files created inside `users/steamuser` during install."""
    src_profile = staging_pfx / "drive_c" / "users" / "steamuser"
    dst_profile = target_pfx / "drive_c" / "users" / "steamuser"
    if not src_profile.is_dir():
        return 0
    src_root = src_profile.resolve()
    before = before_files or set()
    after = _scan_user_profile_files(staging_pfx)
    copied = 0
    for fpath in sorted(after - before):
        try:
            rel = fpath.relative_to(src_root)
            dst = dst_profile / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(fpath, dst)
            copied += 1
        except (ValueError, OSError):
            continue
    return copied


def take_prefix_snapshot(pfx: Path) -> PrefixSnapshot:
    """Capture executable files, shortcuts, directories, user files, and Wine registries."""
    drive_c = pfx / "drive_c"
    exes: set[Path] = set()
    lnks: set[Path] = set()
    dirs: set[Path] = set()
    if drive_c.is_dir():
        for dirpath, dirnames, filenames in os.walk(drive_c):
            dp = Path(dirpath)
            rel = dp.relative_to(drive_c)
            # Skip huge Windows system directories to stay fast on Deck storage.
            if rel.parts and rel.parts[0].lower() == "windows":
                dirnames[:] = []
                continue
            dirs.add(dp.resolve())
            for fname in filenames:
                low = fname.lower()
                if low.endswith(".exe"):
                    exes.add((dp / fname).resolve())
                elif low.endswith(".lnk"):
                    lnks.add((dp / fname).resolve())
    return PrefixSnapshot(
        exes=exes,
        lnks=lnks,
        user_reg=parse_wine_reg(pfx / "user.reg"),
        system_reg=parse_wine_reg(pfx / "system.reg"),
        dirs=dirs,
        user_files=_scan_user_profile_files(pfx),
    )


def detect_installed_game_dir(
    drive_c: Path,
    selected_exe: Path,
    before: PrefixSnapshot | None,
) -> Path | None:
    """Find the install folder inside `drive_c` containing `selected_exe`.

    Returns `None` if `selected_exe` is outside `drive_c` or sits directly inside
    a protected system directory (such as `Program Files`).
    """
    dc = drive_c.resolve()
    exe = selected_exe.resolve()
    try:
        exe.relative_to(dc)
    except ValueError:
        return None

    candidate = exe.parent
    before_dirs = before.dirs if before and before.dirs is not None else set()

    if candidate.name.lower() in NESTED_EXE_SUBDIRS and candidate.parent != dc:
        parent = candidate.parent
        if parent.name.lower() not in PROTECTED_WIN_DIRS and parent not in before_dirs:
            candidate = parent

    if candidate == dc or candidate.name.lower() in PROTECTED_WIN_DIRS:
        return None
    return candidate


def unix_path_to_windows_c(drive_c: Path, path: Path) -> str | None:
    try:
        rel = path.resolve().relative_to(drive_c.resolve())
    except ValueError:
        return None
    return "C:\\" + "\\".join(rel.parts)


def unix_path_to_windows_z(path: Path) -> str:
    """Convert an absolute POSIX path to a Wine `Z:\\...` Windows path."""
    return "Z:\\" + str(path.expanduser().resolve()).lstrip("/").replace("/", "\\")


def _diff_reg_dict(
    before: dict[str, dict[str, str]],
    after: dict[str, dict[str, str]],
) -> dict[str, dict[str, str]]:
    delta: dict[str, dict[str, str]] = {}
    for sec, vals in after.items():
        old_vals = before.get(sec)
        if old_vals is None:
            if vals:
                delta[sec] = dict(vals)
            continue
        changed = {k: v for k, v in vals.items() if old_vals.get(k) != v}
        if changed:
            delta[sec] = changed
    return delta


def export_reg_diff(
    before: PrefixSnapshot,
    after: PrefixSnapshot,
    out_reg: Path,
    *,
    filter_noise: bool = True,
    old_win_dir: str | None = None,
    new_unix_dir: Path | None = None,
) -> int:
    """Export newly added/modified registry values to a standard UTF-16LE `.reg` file.

    Converts Wine-internal `str(1):`/`str(2):`/`str(7):` syntax to Windows regedit v5.00
    and skips volatile Wine-internal keys when `filter_noise=True`.
    Returns the number of exported values.
    """
    user_delta = _diff_reg_dict(before.user_reg, after.user_reg)
    sys_delta = _diff_reg_dict(before.system_reg, after.system_reg)
    new_win_dir = unix_path_to_windows_z(new_unix_dir) if new_unix_dir is not None else None

    lines = ["Windows Registry Editor Version 5.00", ""]
    count = 0

    def emit_hive(hive_prefix: str, delta: dict[str, dict[str, str]]) -> None:
        nonlocal count
        for sec, vals in sorted(delta.items()):
            win_sec = _unescape_wine_str_body(sec)
            if filter_noise and _is_noisy_reg_section(win_sec):
                continue
            lines.append(f"[{hive_prefix}\\{win_sec}]")
            for k, v in sorted(vals.items()):
                if k != "@" and k.startswith('"') and k.endswith('"') and len(k) >= 2:
                    std_k = '"' + _unescape_wine_quoted(k).replace("\\", "\\\\").replace('"', '\\"') + '"'
                else:
                    std_k = k
                std_v, _ = wine_value_to_standard_reg(
                    v, old_win_dir=old_win_dir, new_win_dir=new_win_dir
                )
                lines.append(f"{std_k}={std_v}")
                count += 1
            lines.append("")

    emit_hive("HKEY_CURRENT_USER", user_delta)
    emit_hive("HKEY_LOCAL_MACHINE", sys_delta)

    if count > 0:
        write_utf16le_reg("\r\n".join(lines), out_reg)
    return count


def verify_reg_imported(pfx: Path, reg_path: Path) -> tuple[int, int]:
    """Check how many sections from a UTF-16LE `.reg` file exist inside `pfx`.

    Returns `(matched_sections, total_sections)`.
    """
    if not reg_path.is_file():
        return 0, 0
    text = decode_legacy_wine_escapes_in_reg(decode_text_bytes(reg_path.read_bytes()) or "")

    expected: list[tuple[str, str]] = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("[HKEY_CURRENT_USER\\") and s.endswith("]"):
            expected.append(("hkcu", s[len("[HKEY_CURRENT_USER\\") : -1].lower()))
        elif s.startswith("[HKEY_LOCAL_MACHINE\\") and s.endswith("]"):
            expected.append(("hklm", s[len("[HKEY_LOCAL_MACHINE\\") : -1].lower()))
    if not expected:
        return 0, 0

    hkcu_keys = {_unescape_wine_str_body(k).lower() for k in parse_wine_reg(pfx / "user.reg")}
    hklm_keys = {_unescape_wine_str_body(k).lower() for k in parse_wine_reg(pfx / "system.reg")}
    matched = sum(1 for hive, key in expected if key in (hkcu_keys if hive == "hkcu" else hklm_keys))
    return matched, len(expected)


PROTON_SYSTEM_TOP_DIRS = {
    "windows",
    "winnt",
    "users",
    "programdata",
    "vrclient",
    "openxr",
    "proton_shortcuts",
    "steam",
    "temp",
    "tmp",
    "$recycle.bin",
    "system volume information",
    "installshield installation information",
}

PROTON_SYSTEM_SUBPATHS = (
    "program files/common files",
    "program files (x86)/common files",
    "program files/internet explorer",
    "program files (x86)/internet explorer",
    "program files/windows media player",
    "program files (x86)/windows media player",
    "program files/windows nt",
    "program files (x86)/windows nt",
    "program files/windows defender",
    "program files (x86)/windows defender",
    "program files/steam",
    "program files (x86)/steam",
    "program files/microsoft",
    "program files (x86)/microsoft",
    "program files/installshield installation information",
    "program files (x86)/installshield installation information",
)

_GAME_DATA_EXTS = {
    ".pck", ".dat", ".arc", ".xp3", ".pak", ".bin", ".g00", ".ypf",
    ".rio", ".scn", ".ysa", ".mpk", ".cpk", ".afs", ".rpa", ".nsa",
    ".sar", ".pac", ".vpk", ".kif", ".npa", ".dll",
}


def normalize_drive_c_path(path: Path) -> Path:
    """Rewrite `/dosdevices/c:` segments to `/drive_c` while preserving all other parts."""
    parts = list(path.parts)
    for idx in range(len(parts) - 1):
        if parts[idx].lower() == "dosdevices" and parts[idx + 1].lower() == "c:":
            return Path(*parts[:idx], "drive_c", *parts[idx + 2 :])
    return path


def _walk_ci_subpath(root: Path, rel: str) -> Path | None:
    cur = root
    for part in [p for p in rel.replace("\\", "/").split("/") if p and p not in (".", "..")]:
        if not cur.is_dir():
            return None
        exact = cur / part
        if exact.exists() or exact.is_symlink():
            cur = exact
            continue
        low = part.lower()
        try:
            match = next((c for c in cur.iterdir() if c.name.lower() == low), None)
        except OSError:
            return None
        if match is None:
            return None
        cur = match
    return cur if (cur.is_dir() or (cur.is_symlink() and cur.exists() and cur.is_dir())) else None


def is_ignored_drive_c_rel(rel: Path) -> bool:
    """Return True if a `drive_c`-relative path belongs to Wine/Proton/Windows system dirs."""
    if not rel.parts or rel == Path("."):
        return False
    first = rel.parts[0].lower()
    if first in PROTON_SYSTEM_TOP_DIRS:
        return True
    if len(rel.parts) >= 2:
        pair = f"{first}/{rel.parts[1].lower()}"
        if pair in PROTON_SYSTEM_SUBPATHS:
            return True
    return False


def locate_proton_game_dir(
    compat_dir: Path | str | None = None,
    *,
    steam_appid: int | None = None,
    old_install_rel: str = "",
    game_dir: Path | str | None = None,
    exe_path: Path | str | None = None,
    game_name: str = "",
    steam_root: Path | None = None,
) -> Path | None:
    """Locate the actual installed game directory inside `compatdata/<appid>/pfx/drive_c/`.

    Searches in priority order:
    1. Known `old_install_rel` under `pfx/drive_c`.
    2. Existing `game_dir` or `exe_path.parent` normalized into `pfx/drive_c`.
    3. Smart scan of `pfx/drive_c` scoring matching exe/folder name, symlinks, and game files.
    """
    compat: Path | None = None
    if compat_dir:
        c = Path(compat_dir).expanduser()
        if c.is_dir():
            compat = c
    if compat is None and steam_appid:
        from ..config import default_steam_root

        root = (steam_root or default_steam_root()).expanduser()
        cand = root / "steamapps" / "compatdata" / str(steam_appid)
        if cand.is_dir():
            compat = cand
    if compat is None:
        return None

    pfx = resolve_wineprefix(compat)
    drive_c = pfx / "drive_c"
    if not drive_c.is_dir():
        return None
    drive_c_res = drive_c.resolve()

    if old_install_rel:
        found = _walk_ci_subpath(drive_c, old_install_rel)
        if found is not None and found.name.lower() not in PROTECTED_WIN_DIRS:
            return found

    game_dir_res: Path | None = None
    wanted_names: set[str] = set()
    if game_name.strip():
        wanted_names.add(game_name.strip().lower())
    if game_dir:
        gd = normalize_drive_c_path(Path(game_dir).expanduser())
        if gd.name:
            wanted_names.add(gd.name.lower())
        try:
            game_dir_res = gd.resolve()
        except OSError:
            game_dir_res = None
        if gd.is_dir():
            try:
                rel = gd.resolve().relative_to(drive_c_res)
            except (ValueError, OSError):
                rel = None
            if rel is not None and rel != Path(".") and gd.name.lower() not in PROTECTED_WIN_DIRS:
                return drive_c / rel

    exe_name_low = ""
    if exe_path:
        ep = normalize_drive_c_path(Path(exe_path).expanduser())
        exe_name_low = ep.name.lower()
        cand_dir = ep.parent
        if cand_dir.name:
            wanted_names.add(cand_dir.name.lower())
        try:
            rel = cand_dir.resolve().relative_to(drive_c_res)
        except (ValueError, OSError):
            rel = None
        if rel is not None and rel != Path(".") and cand_dir.is_dir():
            if cand_dir.name.lower() not in PROTECTED_WIN_DIRS:
                return drive_c / rel

    best_dir: Path | None = None
    best_score = 0

    for root_str, dirs, files in os.walk(drive_c, followlinks=False):
        cur = Path(root_str)
        rel = cur.relative_to(drive_c)
        if is_ignored_drive_c_rel(rel):
            dirs[:] = []
            continue

        # Inspect symlinked subdirectories too (e.g. C:\Program Files (x86)\Vendor\Game -> ~/Documents/Galgame/Game)
        kept_dirs: list[str] = []
        for d in list(dirs):
            d_rel = rel / d
            if is_ignored_drive_c_rel(d_rel):
                continue
            d_path = cur / d
            if d_path.is_symlink() and d_path.is_dir():
                score = 60
                if d.lower() in wanted_names:
                    score += 120
                try:
                    if game_dir_res is not None and d_path.resolve() == game_dir_res:
                        score += 180
                except OSError:
                    pass
                try:
                    sym_entries = list(d_path.iterdir())
                except OSError:
                    sym_entries = []
                if exe_name_low and any(e.is_file() and e.name.lower() == exe_name_low for e in sym_entries):
                    score += 200
                elif any(
                    e.is_file() and e.suffix.lower() == ".exe" and not IGNORED_EXE_RE.search(e.stem)
                    for e in sym_entries
                ):
                    score += 40
                if score > best_score:
                    best_score = score
                    best_dir = d_path
            elif len(d_rel.parts) < 6:
                kept_dirs.append(d)
        dirs[:] = kept_dirs

        if rel == Path(".") or cur.name.lower() in PROTECTED_WIN_DIRS:
            continue

        score = 0
        if cur.name.lower() in wanted_names:
            score += 120
        if exe_name_low and any(f.lower() == exe_name_low for f in files):
            score += 200

        game_exes = [
            f for f in files
            if f.lower().endswith(".exe") and not IGNORED_EXE_RE.search(Path(f).stem)
        ]
        if game_exes:
            score += 40
        data_hits = sum(1 for f in files if Path(f).suffix.lower() in _GAME_DATA_EXTS)
        if data_hits >= 2:
            score += 25
        elif data_hits == 1:
            score += 10

        if score > 0 and len(rel.parts) >= 2:
            score += min(len(rel.parts) * 5, 15)
        if score > best_score:
            best_score = score
            best_dir = cur

    return best_dir


def windows_path_to_unix(pfx: Path, win_path: str) -> Path | None:
    """Resolve a Windows path (e.g. `C:\\Program Files\\Game\\game.exe`) inside `pfx`."""
    cleaned = win_path.strip().strip('"')
    m = DRIVE_LETTER_RE.match(cleaned)
    if not m:
        return None
    letter = m.group(1).lower()
    rest = m.group(2).replace("\\", "/")
    if letter == "c" and (pfx / "drive_c").exists():
        root = pfx / "drive_c"
    else:
        root = pfx / "dosdevices" / f"{letter}:"
    if not root.exists():
        return None
    root_res = root.resolve()
    cur = root
    for part in [p for p in rest.split("/") if p]:
        if part == ".":
            continue
        if part == "..":
            if cur.resolve() != root_res:
                cur = cur.parent
            continue
        try:
            entries = list(cur.iterdir())
        except OSError:
            return None
        exact = next((c for c in entries if c.name == part), None)
        if exact is not None:
            cur = exact
            continue
        match = next((c for c in entries if c.name.lower() == part.lower()), None)
        if match is None:
            return None
        cur = match
    try:
        return normalize_drive_c_path(cur.resolve())
    except OSError:
        return normalize_drive_c_path(cur)


def _score_exe_candidate(exe_path: Path, from_shortcut: bool, shortcut_name: str = "") -> int:
    score = 120 if from_shortcut else 50
    stem = exe_path.stem
    if IGNORED_EXE_RE.search(stem):
        score -= 90
    if shortcut_name and IGNORED_EXE_RE.search(shortcut_name):
        score -= 80
    # Prefer shallow install paths inside Program Files or drive_c/<Company>/<Game>
    depth = len(exe_path.parts)
    score -= min(depth, 15)
    try:
        size_mb = exe_path.stat().st_size / (1024 * 1024)
        if size_mb >= 1.0:
            score += 15
    except OSError:
        pass
    return score


def find_new_executables(
    pfx: Path,
    before: PrefixSnapshot,
    after: PrefixSnapshot,
) -> list[ExecutableCandidate]:
    """Identify newly installed game executables via `.lnk` targets and file diff."""
    candidates: dict[Path, ExecutableCandidate] = {}
    drive_c = (pfx / "drive_c").resolve() if (pfx / "drive_c").exists() else pfx / "drive_c"

    for lnk in sorted(after.lnks - before.lnks):
        target = parse_lnk_target(lnk)
        if not target:
            continue
        resolved = windows_path_to_unix(pfx, target)
        if resolved is None and not (len(target) >= 2 and target[1] == ":"):
            rel_cand = lnk.parent / target.replace("\\", "/")
            try:
                rel_res = normalize_drive_c_path(rel_cand.resolve())
                if rel_res.is_file():
                    resolved = rel_res
            except OSError:
                resolved = None
        if resolved is None or not resolved.is_file() or resolved.suffix.lower() != ".exe":
            continue
        score = _score_exe_candidate(resolved, True, lnk.stem)
        cand = ExecutableCandidate(
            exe_path=resolved,
            display_name=lnk.stem,
            source="shortcut",
            score=score,
            shortcut_path=lnk,
        )
        if resolved not in candidates or score > candidates[resolved].score:
            candidates[resolved] = cand

    for exe in sorted(after.exes - before.exes):
        if not exe.is_file():
            continue
        # Ignore temporary installer droppings inside AppData/Local/Temp
        try:
            rel_low = str(exe.relative_to(drive_c)).lower()
        except ValueError:
            rel_low = str(exe).lower()
        if "/temp/" in rel_low or "installshield installation information" in rel_low:
            continue
        score = _score_exe_candidate(exe, False)
        if exe not in candidates or score > candidates[exe].score:
            candidates[exe] = ExecutableCandidate(
                exe_path=exe,
                display_name=exe.stem,
                source="new_exe",
                score=score,
            )

    return sorted(candidates.values(), key=lambda c: (-c.score, c.exe_path.name.lower()))
