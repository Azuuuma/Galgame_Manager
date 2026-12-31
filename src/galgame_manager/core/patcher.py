"""Official game update patch (.exe) analyzer and applier.

Supports two workflows:
1. Direct extraction (ZIP/7z/RAR/LZH/CAB/NSIS self-extracting archives):
   inspects archive contents, strips redundant wrapper folders, extracts into
   a temporary directory, moves files into the isolated Proton game folder
   preserving existing case-insensitive filenames, syncs patched files back to
   the original game folder, and deletes the temporary workspace.
2. Container execution (InstallShield, Inno Setup, custom updaters, or user choice):
   runs the updater inside the game's Steam Proton container (`compatdata/<appid>`),
   ensures an isolated writable copy of the game in `pfx/drive_c/...`, repairs and
   seeds the registry (including Wow6432Node mirrors and companion patch configs),
   tracks modified/added files (unwrapping nested wrapper dirs or fallback vendor
   folders when needed), backs up new registry diffs, and syncs updated files back
   to the original game folder.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..config import cache_dir, data_dir, default_steam_root
from ..i18n import tr
from .models import ManagedGame, ProtonTool
from .prefix import (
    PROTECTED_WIN_DIRS,
    build_dpi_reg_text,
    decode_legacy_wine_escapes_in_reg,
    escape_wine_reg_str,
    export_reg_diff,
    is_ignored_drive_c_rel,
    locate_proton_game_dir,
    merge_reg_files,
    normalize_drive_c_path,
    prepare_japanese_fonts,
    read_prefix_dpi,
    resolve_wineprefix,
    set_wine_drive_symlink,
    take_prefix_snapshot,
    verify_reg_imported,
    write_utf16le_reg,
)
from .proton import ProtonRunner, kde_center_wine_windows
from .utils import atomic_write_bytes, decode_text_bytes, find_sevenzip, is_subpath, safe_resolve

LogCallback = Callable[[str], None]
ProcessCallback = Callable[[subprocess.Popen[str]], None]

MAX_HEAD_SCAN = 16 * 1024 * 1024
MAX_TAIL_SCAN = 2 * 1024 * 1024
MAX_MIRROR_FILES = 600
MAX_MIRROR_DEPTH = 4

GAME_FILE_EXTS = {
    ".exe", ".dll", ".pck", ".dat", ".arc", ".xp3", ".pak", ".bin", ".g00",
    ".owp", ".nwk", ".ini", ".cfg", ".afs", ".cpk", ".int", ".rio", ".scn",
    ".ysa", ".ypf", ".mpk", ".sfa", ".waf", ".koe", ".bmd", ".med", ".nsa",
    ".sar", ".ovl", ".cg", ".bgm", ".epk", ".gp4", ".gyu", ".hxp",
    ".kif", ".link", ".maj", ".npa", ".pac", ".pd", ".pf8", ".pk", ".px",
    ".qnt", ".rpa", ".sgi", ".sil", ".snr", ".uca", ".vpk", ".wsm", ".xfl",
}

SYSTEM_DLL_PREFIXES = (
    "api-ms-win-", "ext-ms-win-", "vcruntime", "msvcp", "msvcr", "ucrtbase",
    "mfc", "atl", "concrt", "vcomp", "d3dx", "d3d", "xinput", "xaudio",
)

SYSTEM_DLLS = {
    "kernel32.dll", "kernelbase.dll", "ntdll.dll", "user32.dll", "gdi32.dll",
    "advapi32.dll", "shell32.dll", "ole32.dll", "oleaut32.dll", "comctl32.dll",
    "comdlg32.dll", "msvcrt.dll", "shlwapi.dll", "version.dll", "winmm.dll",
    "ws2_32.dll", "wsock32.dll", "imm32.dll", "crypt32.dll", "dsound.dll",
    "dinput.dll", "dinput8.dll", "ddraw.dll", "opengl32.dll", "glu32.dll",
    "wininet.dll", "urlmon.dll", "winhttp.dll", "rpcrt4.dll", "secur32.dll",
    "psapi.dll", "dbghelp.dll", "imagehlp.dll", "setupapi.dll", "cfgmgr32.dll",
    "uxtheme.dll", "dwmapi.dll", "avrt.dll", "mmdevapi.dll", "mfplat.dll",
    "msimg32.dll", "msacm32.dll", "avifil32.dll", "vfw32.dll", "quartz.dll",
    "iphlpapi.dll", "netapi32.dll", "userenv.dll", "wtsapi32.dll", "bcrypt.dll",
    "ncrypt.dll", "mpr.dll", "gdiplus.dll", "riched20.dll", "msftedit.dll",
    "shfolder.dll", "propsys.dll", "powrprof.dll", "wintrust.dll",
}

INSTALLER_PAYLOAD_NAMES = {
    "setup.exe", "install.exe", "data1.cab", "data1.hdr", "data2.cab",
    "engine32.cab", "isetup.exe", "instmsiw.exe", "instmsia.exe", "instmsi.exe",
    "dotnetinstaller.exe", "isbe64.exe", "issetup.dll", "_setup.dll",
    "ikernel.dll", "ikernel.ex_", "iscript.dll", "ctor.dll", "objectps.dll",
    "iuser.dll", "iprop.dll", "dcom95.exe", "setup.inx", "setup.ini",
    "setup.iss", "setup.ibt", "setup.isn", "setup.bmp", "setup.lid",
    "layout.bin", "corecomp.ini", "stdole32.tlb", "stdole2.tlb", "stdole.tlb",
    "_isdel.exe", "_inst32i.ex_", "_sys1.cab", "_sys1.hdr", "_user1.cab",
    "_user1.hdr", "os.dat", "lang.dat", "vpatch.dll", "rtpatch.dll",
    "patchw32.dll", "patchw64.dll", "xdelta.exe", "xdelta3.exe", "bspatch.exe",
}

INSTALLER_PAYLOAD_EXTS = {".cab", ".hdr", ".inx", ".tlb", ".lid", ".ibt", ".isn", ".msi", ".msp"}

UNINSTALLER_FILE_RE = re.compile(r"^unins\d+\.(?:exe|dat|msg)$", re.IGNORECASE)

NON_TARGET_PATH_PREFIXES = (
    "windows", "winnt", "users", "programdata", "temp", "tmp", "build",
    "msys", "src", "dev", "work", "jenkins", "github", "actions", "a",
    "program files/common files", "program files (x86)/common files",
    "program files/windows", "program files (x86)/windows",
    "program files/microsoft", "program files (x86)/microsoft",
)

SOURCE_CODE_EXTS = {
    ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".pdb",
    ".obj", ".lib", ".exp", ".ilk", ".idb", ".asm", ".rc", ".res",
    ".def", ".map", ".sln", ".vcproj", ".vcxproj",
}

ASCII_STR_RE = re.compile(rb"[\x20-\x7e]{4,260}")
UTF16_STR_RE = re.compile(rb"(?:[\x20-\x7e]\x00|[\x00-\xff][\x30-\x9f\xff]){4,200}")
WIN_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|%PROGRAMFILES(?:\(X86\))?%\\)[^\r\n\"<>|*?;\x00]{2,180}", re.IGNORECASE)
SFX_PATH_RE = re.compile(rb'(?im)^(?:Path|InstallPath)\s*=\s*"?([^"\r\n]{2,180})"?\s*$')
REG_INSTALL_DIR_RE = re.compile(
    r'^"(?:InstallLocation|InstallDir|InstallPath|InstallFolder|Install_Dir|InstDir|AppPath|Path|Dir|Directory|Folder)"="((?:\\.|[^"\\])*)"$',
    re.IGNORECASE,
)
FILENAME_RE = re.compile(r"[A-Za-z0-9_\-\.\+\!\(\)\[\]\u3000-\u9fff\uff01-\uff60]{1,96}\.[A-Za-z0-9]{2,5}")


@dataclass(slots=True)
class PatchAnalysis:
    """Result of inspecting an official update patch `.exe`."""

    exe_path: Path
    engine: str
    can_direct_extract: bool
    extract_tool: str  # "zipfile" | "7zz" | "7z" | "7za" | ""
    recommended_mode: str  # "extract" | "container"
    archive_files: list[str] = field(default_factory=list)
    strip_prefix: str = ""
    target_rel_dir: str = ""
    target_dir_source: str = "default"  # "sfx_config" | "game_install" | "exe_string" | "registry" | "default"
    required_files: list[str] = field(default_factory=list)
    existing_matches: list[str] = field(default_factory=list)
    new_files: list[str] = field(default_factory=list)
    mirrored_from_game_dir: bool = False
    notes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class PatchResult:
    """Summary of applying a patch to a game folder."""

    mode: str
    overwritten: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    reg_updated: int = 0
    proton_synced: int = 0
    proton_sync_dir: str = ""
    return_code: int = 0


def resolve_original_game_dir(game: ManagedGame) -> Path:
    """Return the game's original install folder directly without searching compatdata."""
    raw = Path(game.game_dir).expanduser() if game.game_dir else Path(game.exe_path).expanduser().parent
    return normalize_drive_c_path(raw)


def resolve_game_compat_dir(game: ManagedGame) -> Path | None:
    """Resolve the Steam compatdata directory for `game`."""
    if game.compat_dir:
        cand = Path(game.compat_dir).expanduser()
        if cand.is_dir():
            return cand
    if game.steam_appid:
        cand = default_steam_root() / "steamapps" / "compatdata" / str(game.steam_appid)
        if cand.is_dir():
            return cand
    if game.compat_dir:
        return Path(game.compat_dir).expanduser()
    return None


def _resolve_rel_in_drive_c(drive_c: Path, rel_path: str) -> Path:
    cur = drive_c
    for part in [p for p in rel_path.replace("\\", "/").split("/") if p and p not in (".", "..")]:
        if cur.is_dir():
            exact = cur / part
            if exact.exists() or exact.is_symlink():
                cur = exact
                continue
            low = part.lower()
            try:
                ci = next((c for c in cur.iterdir() if c.name.lower() == low), None)
            except OSError:
                ci = None
            cur = ci if ci is not None else exact
        else:
            cur = cur / part
    return cur


def resolve_proton_patch_target(
    game: ManagedGame,
    *,
    target_rel: str = "",
) -> Path | None:
    """Locate the game's Proton `pfx/drive_c/...` folder for patching."""
    compat = resolve_game_compat_dir(game)
    if compat is None:
        return None
    pfx = resolve_wineprefix(compat)
    drive_c = pfx / "drive_c"

    if target_rel:
        fallback = Path(game.game_dir).name if game.game_dir else (game.game_id or "GalgamePatch")
        clean_rel = sanitize_target_rel_dir(target_rel, fallback)
        if clean_rel and clean_rel.lower() not in PROTECTED_WIN_DIRS:
            return normalize_drive_c_path(_resolve_rel_in_drive_c(drive_c, clean_rel))

    located = locate_proton_game_dir(
        compat_dir=compat,
        steam_appid=game.steam_appid,
        old_install_rel=game.old_install_rel,
        game_dir=game.game_dir,
        exe_path=game.exe_path,
        game_name=game.name,
    )
    if located is not None:
        return normalize_drive_c_path(located)

    fallback = Path(game.game_dir).name if game.game_dir else (game.game_id or "GalgamePatch")
    rel_hint = game.old_install_rel or fallback
    clean_rel = sanitize_target_rel_dir(rel_hint, fallback)
    if clean_rel and clean_rel.lower() not in PROTECTED_WIN_DIRS:
        return normalize_drive_c_path(_resolve_rel_in_drive_c(drive_c, clean_rel))
    return None


def _make_tree_writable(path: Path) -> None:
    """Ensure owner write bits are set so read-only ISO files never block Windows updaters."""
    if path.is_symlink() or not path.exists():
        return
    if path.is_file():
        try:
            mode = path.stat().st_mode
            if not (mode & stat.S_IWUSR):
                path.chmod(mode | stat.S_IWUSR)
        except OSError:
            pass
        return
    for root_str, _dirs, files in os.walk(path):
        root_p = Path(root_str)
        try:
            rmode = root_p.stat().st_mode
            want_dir = stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR
            if (rmode & want_dir) != want_dir:
                root_p.chmod(rmode | want_dir)
        except OSError:
            pass
        for fn in files:
            fp = root_p / fn
            if fp.is_symlink():
                continue
            try:
                fmode = fp.stat().st_mode
                if not (fmode & stat.S_IWUSR):
                    fp.chmod(fmode | stat.S_IWUSR)
            except OSError:
                pass


def _sync_patched_files_between_dirs(
    src_dir: Path,
    dst_dir: Path | None,
    rel_files: list[str],
    *,
    log: LogCallback | None = None,
    log_key: str = "log_patch_proton_synced",
) -> int:
    """Copy updated/added patch files from `src_dir` into `dst_dir`, preserving casing."""
    if dst_dir is None or not rel_files:
        return 0
    try:
        dst_res = dst_dir.expanduser().resolve()
        src_res = src_dir.expanduser().resolve()
    except OSError:
        return 0
    if not dst_res.is_dir() or dst_res == src_res:
        return 0

    synced = 0
    seen: set[str] = set()
    for rel in rel_files:
        norm = rel.replace("\\", "/").strip("/")
        if not norm or norm.lower() in seen:
            continue
        seen.add(norm.lower())
        src = src_res / norm
        if not src.is_file():
            src_ci, exists_ci = resolve_case_insensitive_dest(src_res, norm)
            if not exists_ci or not src_ci.is_file():
                continue
            src = src_ci
        dst, _ = resolve_case_insensitive_dest(dst_res, norm)
        dst.parent.mkdir(parents=True, exist_ok=True)
        _make_tree_writable(dst.parent)
        if dst.is_symlink() or dst.is_file():
            _make_tree_writable(dst)
            try:
                dst.unlink()
            except OSError:
                pass
        shutil.copy2(src, dst)
        _make_tree_writable(dst)
        synced += 1
    if synced > 0 and log is not None:
        log(tr(log_key, count=synced, path=dst_res))
    return synced


_AUTO_SYNC_SKIP_DIRS = frozenset(
    {
        "vrclient",
        "openxr",
        "proton_shortcuts",
        "program files",
        "program files (x86)",
        "windows",
        "users",
        "programdata",
        "__pycache__",
    }
)
_AUTO_SYNC_SKIP_NAMES = frozenset({"desktop.ini", "thumbs.db", ".ds_store"})
_AUTO_SYNC_TEMP_SUFFIXES = (".tmp", ".part", ".crdownload", ".lock", ".swp", ".bak~")


def sync_proton_dir_changes_to_game_dir(
    game: ManagedGame,
    *,
    min_age_seconds: float = 0.0,
    log: LogCallback | None = None,
) -> tuple[int, int]:
    """Automatically sync newly added or updated files from a game's Proton folder to its original game folder.

    Returns `(added_count, updated_count)`. Safe and idempotent: skips symlinks, protected
    Windows directories, hidden/temp files, and files still being written.
    """
    original_dir = resolve_original_game_dir(game)
    if not original_dir.is_dir():
        return (0, 0)
    compat = resolve_game_compat_dir(game)
    if compat is None or not compat.is_dir():
        return (0, 0)

    proton_dir = locate_proton_game_dir(
        compat_dir=compat,
        steam_appid=game.steam_appid,
        old_install_rel=game.old_install_rel,
        game_dir=game.game_dir,
        exe_path=game.exe_path,
        game_name=game.name,
    )
    if proton_dir is None or proton_dir.is_symlink() or not proton_dir.is_dir():
        return (0, 0)

    try:
        orig_res = original_dir.expanduser().resolve()
        prot_res = proton_dir.expanduser().resolve()
        drive_c_res = (resolve_wineprefix(compat) / "drive_c").resolve()
    except OSError:
        return (0, 0)

    if orig_res == prot_res or prot_res == drive_c_res:
        return (0, 0)
    if prot_res.name.lower() in PROTECTED_WIN_DIRS:
        return (0, 0)
    try:
        prot_res.relative_to(orig_res)
        return (0, 0)
    except ValueError:
        pass
    try:
        orig_res.relative_to(prot_res)
        return (0, 0)
    except ValueError:
        pass

    now = time.time()
    added = 0
    updated = 0
    for root_str, dirs, files in os.walk(prot_res, followlinks=False):
        dirs[:] = [
            d
            for d in dirs
            if not d.startswith(".")
            and d.lower() not in _AUTO_SYNC_SKIP_DIRS
            and not (Path(root_str) / d).is_symlink()
        ]
        rel_root = Path(root_str).relative_to(prot_res)
        for fn in files:
            low = fn.lower()
            if (
                fn.startswith((".", "~", "__patch_"))
                or low in _AUTO_SYNC_SKIP_NAMES
                or low.endswith(_AUTO_SYNC_TEMP_SUFFIXES)
            ):
                continue
            src = Path(root_str) / fn
            if src.is_symlink():
                continue
            try:
                src_st = src.stat()
            except OSError:
                continue
            if not stat.S_ISREG(src_st.st_mode):
                continue
            if min_age_seconds > 0.0:
                latest_ts = max(src_st.st_mtime, src_st.st_ctime)
                if (now - latest_ts) < min_age_seconds:
                    continue

            rel_str = str(rel_root / fn).replace("\\", "/") if rel_root != Path(".") else fn
            dst, existed = resolve_case_insensitive_dest(orig_res, rel_str)
            if not existed:
                try:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
                    _make_tree_writable(dst)
                    added += 1
                except OSError:
                    continue
                continue

            if dst.is_symlink() or not dst.is_file():
                continue
            try:
                dst_st = dst.stat()
            except OSError:
                continue
            if src_st.st_size == dst_st.st_size and int(src_st.st_mtime) == int(dst_st.st_mtime):
                continue
            if src_st.st_mtime_ns > dst_st.st_mtime_ns or src_st.st_ctime_ns > dst_st.st_ctime_ns:
                try:
                    _make_tree_writable(dst)
                    shutil.copy2(src, dst)
                    _make_tree_writable(dst)
                    updated += 1
                except OSError:
                    continue

    if (added > 0 or updated > 0) and log is not None:
        log(tr("log_proton_auto_synced", added=added, updated=updated, path=orig_res))
    return (added, updated)


def _sync_patched_files_to_original(
    proton_dir: Path,
    original_dir: Path | None,
    rel_files: list[str],
    *,
    log: LogCallback | None = None,
) -> int:
    """Copy updated/added patch files from `proton_dir` back into `original_dir`."""
    return _sync_patched_files_between_dirs(
        proton_dir,
        original_dir,
        rel_files,
        log=log,
        log_key="log_patch_orig_synced",
    )


def _ensure_isolated_proton_game_dir(
    proton_game_dir: Path,
    original_game_dir: Path | None,
    *,
    log: LogCallback | None = None,
) -> Path:
    """Ensure `proton_game_dir` is a complete standalone directory inside Proton `drive_c`."""
    proton_game_dir = normalize_drive_c_path(proton_game_dir.expanduser())
    orig_res: Path | None = None
    if original_game_dir is not None:
        try:
            orig_res = original_game_dir.expanduser().resolve()
        except OSError:
            orig_res = None

    def _overlaps_orig(candidate: Path) -> bool:
        if orig_res is None:
            return False
        cand_res = safe_resolve(candidate)
        return is_subpath(cand_res, orig_res) or is_subpath(orig_res, cand_res)

    if proton_game_dir.is_symlink():
        try:
            link_target = proton_game_dir.resolve()
        except OSError:
            link_target = None
        proton_game_dir.unlink()
        proton_game_dir.mkdir(parents=True, exist_ok=True)
        src = link_target if (link_target is not None and link_target.is_dir()) else orig_res
        if src is not None and src.is_dir():
            src_res = safe_resolve(src)
            p_res = safe_resolve(proton_game_dir)
            if not (is_subpath(p_res, src_res) or is_subpath(src_res, p_res)):
                shutil.copytree(src_res, proton_game_dir, dirs_exist_ok=True)
                if log is not None:
                    log(tr("log_patch_isolated_proton", path=proton_game_dir))
        _make_tree_writable(proton_game_dir)
        return proton_game_dir

    if orig_res is not None and orig_res.is_dir() and _overlaps_orig(proton_game_dir):
        _make_tree_writable(orig_res)
        return orig_res

    if not proton_game_dir.exists():
        proton_game_dir.mkdir(parents=True, exist_ok=True)
        if orig_res is not None and orig_res.is_dir() and not _overlaps_orig(proton_game_dir):
            shutil.copytree(orig_res, proton_game_dir, dirs_exist_ok=True)
            if log is not None:
                log(tr("log_patch_isolated_proton", path=proton_game_dir))
        _make_tree_writable(proton_game_dir)
        return proton_game_dir

    if proton_game_dir.is_dir() and orig_res is not None and orig_res.is_dir():
        if not _overlaps_orig(proton_game_dir):
            # Self-heal any missing files/subfolders (e.g. from an interrupted earlier copy)
            # without overwriting existing files inside proton_game_dir.
            copied_missing = 0
            for root_str, _dirs, files in os.walk(orig_res):
                rel_root = Path(root_str).relative_to(orig_res)
                for fn in files:
                    rel_str = str(rel_root / fn).replace("\\", "/") if rel_root != Path(".") else fn
                    dst_file, existed = resolve_case_insensitive_dest(proton_game_dir, rel_str)
                    if not existed:
                        dst_file.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(Path(root_str) / fn, dst_file)
                        copied_missing += 1
            if copied_missing > 0 and log is not None:
                log(tr("log_patch_isolated_proton", path=proton_game_dir))

    _make_tree_writable(proton_game_dir)
    return proton_game_dir


def _safe_rel_path(raw: str) -> str | None:
    s = raw.replace("\\", "/").strip()
    while s.startswith("./"):
        s = s[2:]
    s = s.lstrip("/")
    if not s or (len(s) >= 2 and s[1] == ":" and s[0].isalpha()):
        return None
    parts = [p for p in s.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return None
    # Skip NSIS pseudo-variables like $PLUGINSDIR, $_OUTDIR, $TEMP
    if parts[0].startswith("$"):
        return None
    return "/".join(parts)


def sanitize_target_rel_dir(raw: str, fallback: str) -> str:
    """Normalize a user/detected Windows path into a safe `drive_c`-relative path."""
    s = raw.strip().strip('"').strip("'").replace("\\", "/")
    s = re.sub(r"^[A-Za-z]:/?", "", s)
    s = re.sub(r"^%PROGRAMFILES\(X86\)%/?", "Program Files (x86)/", s, flags=re.IGNORECASE)
    s = re.sub(r"^%PROGRAMFILES%/?", "Program Files/", s, flags=re.IGNORECASE)
    parts = [p.strip() for p in s.split("/") if p.strip() and p.strip() not in (".", "..")]
    cleaned = "/".join(parts)
    if not cleaned or cleaned.lower() in PROTECTED_WIN_DIRS:
        fb_parts = [p.strip() for p in fallback.replace("\\", "/").split("/") if p.strip() and p.strip() not in (".", "..")]
        return "/".join(fb_parts) or "GalgamePatch"
    return cleaned


def _decode_zip_name(info: zipfile.ZipInfo) -> str:
    name = info.filename
    if not (info.flag_bits & 0x800) and not name.isascii():
        try:
            return name.encode("cp437").decode("cp932")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return name


def _list_with_zipfile(exe_path: Path) -> list[str] | None:
    try:
        if not zipfile.is_zipfile(exe_path):
            return None
        files: list[str] = []
        with zipfile.ZipFile(exe_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                rel = _safe_rel_path(_decode_zip_name(info))
                if rel:
                    files.append(rel)
        return files if files else None
    except (OSError, zipfile.BadZipFile, RuntimeError):
        return None


def _parse_7z_slt(output: str, exe_name: str) -> tuple[str, list[str]] | None:
    if "----------" not in output:
        return None
    header, body = output.split("----------", 1)
    types = re.findall(r"(?m)^Type\s*=\s*(.+?)\s*$", header)
    arch_type = types[-1] if types else ""
    if not arch_type or arch_type.upper() == "PE":
        return None

    files: list[str] = []
    for block in re.split(r"\r?\n\r?\n+", body.strip()):
        props: dict[str, str] = {}
        for line in block.splitlines():
            if " = " in line:
                k, v = line.split(" = ", 1)
                props[k.strip()] = v.strip()
        if props.get("Folder") == "+":
            continue
        raw_path = props.get("Path", "")
        if not raw_path or raw_path == exe_name:
            continue
        rel = _safe_rel_path(raw_path)
        if rel:
            files.append(rel)
    if not files:
        return None
    return arch_type, files


def _list_with_7z(sevenzip: Path, exe_path: Path) -> tuple[str, list[str]] | None:
    try:
        res = subprocess.run(
            [str(sevenzip), "l", "-slt", "-p", str(exe_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=25,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0 and "----------" not in res.stdout:
        return None
    return _parse_7z_slt(res.stdout, exe_path.name)


def _is_installer_boilerplate(filename: str) -> bool:
    low = filename.lower()
    return (
        low in INSTALLER_PAYLOAD_NAMES
        or Path(low).suffix in INSTALLER_PAYLOAD_EXTS
        or bool(UNINSTALLER_FILE_RE.match(low))
    )


def _index_game_dir(game_dir: Path) -> tuple[dict[str, str], set[str], dict[str, str]]:
    """Return `(rel_lower -> rel, top_dirs_lower, basename_lower -> rel)`."""
    rel_map: dict[str, str] = {}
    top_dirs: set[str] = set()
    base_map: dict[str, str] = {}
    if not game_dir.is_dir():
        return rel_map, top_dirs, base_map
    for root, dirs, files in os.walk(game_dir):
        rel_root = Path(root).relative_to(game_dir)
        if rel_root == Path("."):
            dirs[:] = [
                d for d in dirs
                if d.lower() not in ("vrclient", "openxr", "proton_shortcuts", "program files", "program files (x86)")
            ]
            for d in dirs:
                top_dirs.add(d.lower())
        if len(rel_root.parts) >= MAX_MIRROR_DEPTH:
            dirs[:] = []
        for fn in files:
            rel = str(rel_root / fn) if rel_root != Path(".") else fn
            rel_norm = rel.replace("\\", "/")
            rel_map[rel_norm.lower()] = rel_norm
            low_fn = fn.lower()
            if low_fn not in base_map:
                base_map[low_fn] = rel_norm
            if len(rel_map) >= 4000:
                return rel_map, top_dirs, base_map
    return rel_map, top_dirs, base_map


def _detect_strip_prefix(files: list[str], top_dirs_lower: set[str]) -> tuple[str, list[str]]:
    if not files:
        return "", []
    prefix_parts: list[str] = []
    current = list(files)
    for _ in range(2):
        split_list = [f.split("/") for f in current]
        if not all(len(parts) >= 2 for parts in split_list):
            break
        first = split_list[0][0]
        if not all(parts[0] == first for parts in split_list):
            break
        # Don't strip if this folder already exists inside the game directory (e.g. `data/`).
        if first.lower() in top_dirs_lower and first.lower() not in ("update", "patch"):
            break
        prefix_parts.append(first)
        current = ["/".join(parts[1:]) for parts in split_list]
    prefix = "/".join(prefix_parts) + "/" if prefix_parts else ""
    return prefix, current


def _is_valid_install_path(candidate: str) -> str | None:
    s = candidate.strip().strip('"').strip("'").rstrip("\\/")
    s = re.sub(r"^%PROGRAMFILES\(X86\)%\\", r"C:\\Program Files (x86)\\", s, flags=re.IGNORECASE)
    s = re.sub(r"^%PROGRAMFILES%\\", r"C:\\Program Files\\", s, flags=re.IGNORECASE)
    if len(s) < 4 or s[0].lower() != "c" or s[1:3] != ":\\":
        return None
    rel = s[3:].replace("\\", "/").strip("/")
    if not rel or rel.lower() in PROTECTED_WIN_DIRS:
        return None
    low = rel.lower()
    if any(low == p or low.startswith(p + "/") for p in NON_TARGET_PATH_PREFIXES):
        return None
    parts = [p for p in rel.split("/") if p]
    if not parts or len(parts) > 5:
        return None
    last = parts[-1]
    if Path(last).suffix.lower() in SOURCE_CODE_EXTS or last.lower().endswith((".dll", ".exe", ".ini", ".txt", ".log", ".tmp")):
        return None
    if len(last) < 2:
        return None
    return "/".join(parts)


def _scan_exe_binary(exe_path: Path, base_map: dict[str, str]) -> tuple[str, list[str], list[str], list[str]]:
    """Return `(engine, sfx_paths, win_paths, referenced_rel_files)`."""
    try:
        size = exe_path.stat().st_size
        with exe_path.open("rb") as f:
            head = f.read(min(size, MAX_HEAD_SCAN))
            tail = b""
            if size > MAX_HEAD_SCAN:
                f.seek(max(MAX_HEAD_SCAN, size - MAX_TAIL_SCAN))
                tail = f.read(MAX_TAIL_SCAN)
    except OSError:
        return "Windows Executable", [], [], []

    blob = head + b"\x00\x00" + tail
    if b"Inno Setup" in blob:
        engine = "Inno Setup"
    elif b"NullsoftInst" in blob or b"Nullsoft.NSIS" in blob:
        engine = "NSIS"
    elif b"InstallShield" in blob:
        engine = "InstallShield"
    elif b"7z\xbc\xaf\x27\x1c" in blob:
        engine = "7z SFX"
    elif b"Rar!\x1a\x07" in blob:
        engine = "RAR SFX"
    elif b"PK\x03\x04" in blob:
        engine = "ZIP SFX"
    elif b"MSCF" in blob:
        engine = "CAB SFX"
    elif b"-lh5-" in blob or b"-lh6-" in blob or b"-lh7-" in blob:
        engine = "LZH SFX"
    else:
        engine = "Windows Executable"

    sfx_paths: list[str] = []
    for m in SFX_PATH_RE.finditer(blob):
        decoded = decode_text_bytes(m.group(1)) or ""
        rel = _is_valid_install_path(decoded)
        if not rel and decoded.strip() and "\\" not in decoded and "/" not in decoded and len(decoded.strip()) >= 2:
            rel = decoded.strip()
        if rel and rel not in sfx_paths:
            sfx_paths.append(rel)

    strings: list[str] = []
    for m in ASCII_STR_RE.finditer(blob):
        strings.append(m.group(0).decode("ascii", "ignore"))
        if len(strings) >= 40000:
            break
    for m in UTF16_STR_RE.finditer(blob):
        s = m.group(0).decode("utf-16le", "ignore").strip()
        if len(s) >= 4:
            strings.append(s)
        if len(strings) >= 80000:
            break

    win_paths: list[str] = []
    ref_files: list[str] = []
    seen_refs: set[str] = set()
    exe_low = exe_path.name.lower()

    for s in strings:
        if len(win_paths) < 12:
            for pm in WIN_PATH_RE.finditer(s):
                rel = _is_valid_install_path(pm.group(0))
                if rel and rel not in win_paths:
                    win_paths.append(rel)
                    if len(win_paths) >= 12:
                        break

        if "." not in s:
            continue
        for fm in FILENAME_RE.finditer(s):
            fn = fm.group(0).strip(".")
            low = fn.lower()
            if len(low) < 5 or low == exe_low or low in SYSTEM_DLLS:
                continue
            if any(low.startswith(pref) for pref in SYSTEM_DLL_PREFIXES):
                continue
            if low in base_map:
                mapped = base_map[low]
                if mapped.lower() not in seen_refs:
                    seen_refs.add(mapped.lower())
                    ref_files.append(mapped)
                continue
            ext = Path(low).suffix
            if ext in GAME_FILE_EXTS and not _is_installer_boilerplate(low):
                # Only treat strings matching a clean standalone filename as patch targets
                if "/" not in fn and "\\" not in fn and len(ref_files) < 120:
                    if ext != ".dll" or "game" in low or "siglus" in low or "plugin" in low:
                        if low not in seen_refs:
                            seen_refs.add(low)
                            ref_files.append(fn)

    return engine, sfx_paths, win_paths, ref_files


@dataclass(slots=True)
class _CompanionPatchConfig:
    """Parsed companion updater configuration (e.g. `data/config.u.txt`)."""

    root_hive: str = ""
    reg_key: str = ""
    install_path_val: str = ""
    add_install_path: str = ""
    check_file: str = ""
    target_file: str = ""
    file_list: list[str] = field(default_factory=list)


def _parse_companion_patch_config(exe_path: Path) -> _CompanionPatchConfig | None:
    """Inspect companion config files (e.g. `data/config.u.txt`) next to a patch `.exe`."""
    parent = exe_path.parent
    candidates = [
        parent / "data" / "config.u.txt",
        parent / "config.u.txt",
        parent / "data" / "config.txt",
        parent / "config.txt",
    ]
    cfg_path: Path | None = None
    for cand in candidates:
        if cand.is_file():
            cfg_path = cand
            break
    if cfg_path is None:
        # Case-insensitive fallback for `data/config.u.txt`
        try:
            data_sub = next((c for c in parent.iterdir() if c.is_dir() and c.name.lower() == "data"), None)
            if data_sub is not None:
                cfg_path = next(
                    (c for c in data_sub.iterdir() if c.is_file() and c.name.lower() in ("config.u.txt", "config.txt")),
                    None,
                )
        except OSError:
            cfg_path = None
    if cfg_path is None:
        return None

    try:
        raw = cfg_path.read_bytes()
    except OSError:
        return None
    if len(raw) > 512 * 1024:
        return None

    text = decode_text_bytes(raw) or ""
    cfg = _CompanionPatchConfig()
    in_file_list = False
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith(("//", ";", "#")):
            continue
        if in_file_list:
            if s == "}" or s.endswith("}"):
                before = s.rstrip("}").strip()
                if before:
                    rel = _safe_rel_path(before)
                    if rel:
                        cfg.file_list.append(rel)
                in_file_list = False
                continue
            rel = _safe_rel_path(s)
            if rel:
                cfg.file_list.append(rel)
            continue
        if "=" not in s:
            continue
        k, v = s.split("=", 1)
        kl = k.strip().lower()
        val = v.strip()
        if kl == "filelist" and val.startswith("{"):
            in_file_list = True
            inner = val[1:].strip()
            if inner.endswith("}"):
                inner = inner[:-1].strip()
                in_file_list = False
            if inner:
                rel = _safe_rel_path(inner)
                if rel:
                    cfg.file_list.append(rel)
        elif kl == "root":
            cfg.root_hive = val
        elif kl == "key":
            cfg.reg_key = val
        elif kl == "installpath":
            cfg.install_path_val = val
        elif kl == "addinstallpath":
            cfg.add_install_path = val
        elif kl == "checkfile":
            cfg.check_file = val
        elif kl == "targetfile":
            cfg.target_file = val

    if not (cfg.reg_key or cfg.file_list or cfg.check_file):
        return None
    return cfg


def _build_companion_seed_reg(
    cfg: _CompanionPatchConfig,
    target_win_dir: str,
    out_reg: Path,
) -> Path | None:
    """Build a UTF-16LE `.reg` seeding the registry key expected by a companion-config updater."""
    hive_map = {
        "HKEY_LOCAL_MACHINE": "HKEY_LOCAL_MACHINE",
        "HKLM": "HKEY_LOCAL_MACHINE",
        "HKEY_CURRENT_USER": "HKEY_CURRENT_USER",
        "HKCU": "HKEY_CURRENT_USER",
    }
    hive = hive_map.get(cfg.root_hive.strip().upper())
    subkey = cfg.reg_key.strip().strip("\\")
    val_name = cfg.install_path_val.strip()
    if not hive or not subkey or not val_name:
        return None

    clean_target = target_win_dir.rstrip("\\/")
    add_sub = cfg.add_install_path.strip().strip("\\/")
    if add_sub and clean_target.lower().endswith("\\" + add_sub.lower()):
        clean_target = clean_target[: -(len(add_sub) + 1)]

    # If the updater expects an executable path (e.g. AppPath) or calls ExtractFilePath(),
    # providing `<target>\<CheckFile>` (or trailing `\`) ensures ExtractFilePath yields `<target>\`.
    if cfg.check_file and (
        val_name.lower() in ("apppath", "exepath", "executable", "app")
        or not add_sub
    ):
        reg_val = f"{clean_target}\\{cfg.check_file.strip().lstrip('\\/')}"
    else:
        reg_val = clean_target + "\\"

    esc_val = reg_val.replace("\\", "\\\\").replace('"', '\\"')
    esc_name = val_name.replace("\\", "\\\\").replace('"', '\\"')
    reg_text = (
        "Windows Registry Editor Version 5.00\r\n\r\n"
        f"[{hive}\\{subkey}]\r\n"
        f'"{esc_name}"="{esc_val}"\r\n'
    )
    reg_text = _mirror_wow64_reg_sections(reg_text)
    return write_utf16le_reg(reg_text, out_reg)


def _read_install_dir_from_reg(reg_path: Path | None) -> str | None:
    if reg_path is None or not reg_path.is_file():
        return None
    try:
        raw = reg_path.read_bytes()
    except OSError:
        return None
    text = decode_legacy_wine_escapes_in_reg(decode_text_bytes(raw) or "")
    for line in text.splitlines():
        m = REG_INSTALL_DIR_RE.match(line.strip())
        if not m:
            continue
        val = m.group(1).replace('\\"', '"').replace("\\\\", "\\").strip().strip('"').strip("'")
        if val.lower().endswith(".exe"):
            val = val.rsplit("\\", 1)[0] if "\\" in val else val
        rel = _is_valid_install_path(val)
        if rel:
            return rel
    return None


def find_game_reg_backups(game: ManagedGame) -> tuple[Path | None, Path | None]:
    """Return `(rewritten_reg, raw_reg)` for `game` if present."""
    reg_p: Path | None = None
    if game.reg_backup and Path(game.reg_backup).is_file():
        reg_p = Path(game.reg_backup)
    else:
        cand = data_dir() / "reg_backups" / f"{game.game_id}.reg"
        if cand.is_file():
            reg_p = cand
    raw_p: Path | None = None
    if reg_p is not None:
        cand_raw = reg_p.with_name(f"{reg_p.stem}_raw.reg")
        if cand_raw.is_file():
            raw_p = cand_raw
    return reg_p, raw_p


def analyze_patch_exe(
    exe_path: Path,
    game: ManagedGame,
    *,
    extra_bin_dirs: list[Path] | None = None,
) -> PatchAnalysis:
    """Inspect a patch `.exe` to find archive contents, target folder, and required files."""
    exe_path = exe_path.expanduser().resolve()
    proton_dir = resolve_proton_patch_target(game)
    original_dir = resolve_original_game_dir(game)
    game_dir = proton_dir if (proton_dir is not None and proton_dir.is_dir()) else original_dir
    rel_map, top_dirs_lower, base_map = _index_game_dir(game_dir)

    sig_engine, sfx_paths, win_paths, ref_files = _scan_exe_binary(exe_path, base_map)
    sevenzip = find_sevenzip(extra_bin_dirs)

    arch_type = ""
    raw_archive_files: list[str] | None = None
    extract_tool = ""

    # Try 7zz first when available (handles 7z/RAR/LZH/CAB/NSIS/ZIP SFX), then zipfile fallback.
    if sevenzip is not None:
        parsed = _list_with_7z(sevenzip, exe_path)
        if parsed is not None:
            arch_type, raw_archive_files = parsed
            extract_tool = sevenzip.name
    if raw_archive_files is None:
        zip_files = _list_with_zipfile(exe_path)
        if zip_files is not None:
            arch_type = "zip"
            raw_archive_files = zip_files
            extract_tool = "zipfile"

    notes: list[str] = []
    strip_prefix = ""
    archive_files: list[str] = []
    can_direct_extract = False
    engine = sig_engine

    if raw_archive_files:
        at_low = arch_type.lower()
        is_setup_engine = sig_engine in ("InstallShield", "Inno Setup")
        if is_setup_engine:
            engine = sig_engine
        elif "zip" in at_low:
            engine = "ZIP SFX"
        elif "7z" in at_low:
            engine = "7z SFX"
        elif "rar" in at_low:
            engine = "RAR SFX"
        elif "lzh" in at_low:
            engine = "LZH SFX"
        elif "cab" in at_low:
            engine = "CAB SFX"
        elif "nsis" in at_low:
            engine = "NSIS"
        elif "msi" in at_low:
            engine = "MSI"
        else:
            engine = arch_type

        strip_prefix, archive_files = _detect_strip_prefix(raw_archive_files, top_dirs_lower)
        lower_names = {Path(f).name.lower() for f in archive_files}
        has_installer_payload = any(_is_installer_boilerplate(n) for n in lower_names)
        can_direct_extract = at_low != "msi" and not has_installer_payload and not is_setup_engine
        if not is_setup_engine:
            if has_installer_payload:
                notes.append(tr("patch_note_installer_payload"))
            elif at_low == "msi":
                notes.append(tr("patch_note_msi"))
    else:
        if sevenzip is None and sig_engine in ("7z SFX", "RAR SFX", "LZH SFX", "CAB SFX", "NSIS"):
            notes.append(tr("patch_note_no_7z"))

    companion_cfg = _parse_companion_patch_config(exe_path)

    # Choose target directory under drive_c (preferring actual located Proton folder)
    fallback_dir = game_dir.name or game.game_id or "GalgamePatch"
    reg_p, raw_p = find_game_reg_backups(game)
    reg_dir = _read_install_dir_from_reg(raw_p) or _read_install_dir_from_reg(reg_p)

    proton_rel = ""
    compat = resolve_game_compat_dir(game)
    if proton_dir is not None and compat is not None:
        drive_c = resolve_wineprefix(compat) / "drive_c"
        try:
            proton_rel = str(proton_dir.relative_to(drive_c)).replace("\\", "/")
        except ValueError:
            proton_rel = ""

    if proton_rel and proton_rel.lower() not in PROTECTED_WIN_DIRS:
        target_rel = sanitize_target_rel_dir(proton_rel, fallback_dir)
        target_source = "game_install"
    elif sfx_paths:
        target_rel = sanitize_target_rel_dir(sfx_paths[0], fallback_dir)
        target_source = "sfx_config"
    elif game.old_install_rel:
        target_rel = sanitize_target_rel_dir(game.old_install_rel, fallback_dir)
        target_source = "game_install"
    elif reg_dir:
        target_rel = sanitize_target_rel_dir(reg_dir, fallback_dir)
        target_source = "registry"
    elif win_paths:
        target_rel = sanitize_target_rel_dir(win_paths[0], fallback_dir)
        target_source = "exe_string"
    else:
        target_rel = sanitize_target_rel_dir(fallback_dir, fallback_dir)
        target_source = "default"

    # Build required / overwritten file list
    mirrored = False
    is_setup_engine = sig_engine in ("InstallShield", "Inno Setup")
    if companion_cfg is not None and companion_cfg.file_list and not can_direct_extract:
        required = list(companion_cfg.file_list)
        if companion_cfg.target_file:
            tf = _safe_rel_path(companion_cfg.target_file)
            if tf and tf.lower() not in {r.lower() for r in required}:
                required.append(tf)
    elif archive_files and can_direct_extract:
        required = list(archive_files)
    elif is_setup_engine and rel_map:
        # Index existing game folder files so InstallShield/Inno patchers can verify
        # required files/subfolders without relying on noisy strings scraped from the installer stub.
        required = sorted(rel_map.values())[:MAX_MIRROR_FILES]
        mirrored = True
        notes.append(tr("patch_note_mirrored", count=len(required)))
    else:
        combined: list[str] = []
        seen: set[str] = set()
        for f in ref_files:
            fn_low = Path(f).name.lower()
            if _is_installer_boilerplate(fn_low) and fn_low not in base_map:
                continue
            if f.lower() not in seen:
                seen.add(f.lower())
                combined.append(f)
        if not is_setup_engine:
            for f in archive_files:
                fn_low = Path(f).name.lower()
                if _is_installer_boilerplate(fn_low) and fn_low not in base_map:
                    continue
                if f.lower() not in seen:
                    seen.add(f.lower())
                    combined.append(f)
        if not combined and rel_map:
            combined = sorted(rel_map.values())[:MAX_MIRROR_FILES]
            mirrored = True
            notes.append(tr("patch_note_mirrored", count=len(combined)))
        required = combined

    existing_matches: list[str] = []
    new_files: list[str] = []
    for f in required:
        if f.lower() in rel_map or Path(f).name.lower() in base_map:
            existing_matches.append(f)
        else:
            new_files.append(f)

    # Prefer direct extraction when archive cleanly holds game files; otherwise run in container.
    if can_direct_extract:
        recommended_mode = "extract"
    else:
        recommended_mode = "container"
        if sig_engine in ("Inno Setup", "InstallShield"):
            notes.append(tr("patch_note_container_engine", engine=sig_engine))

    return PatchAnalysis(
        exe_path=exe_path,
        engine=engine,
        can_direct_extract=can_direct_extract,
        extract_tool=extract_tool,
        recommended_mode=recommended_mode,
        archive_files=archive_files,
        strip_prefix=strip_prefix,
        target_rel_dir=target_rel,
        target_dir_source=target_source,
        required_files=required,
        existing_matches=existing_matches,
        new_files=new_files,
        mirrored_from_game_dir=mirrored,
        notes=notes,
    )


def resolve_case_insensitive_dest(game_dir: Path, rel: str) -> tuple[Path, bool]:
    """Resolve `rel` inside `game_dir`, reusing exact on-disk casing when present."""
    parts = [p for p in rel.replace("\\", "/").split("/") if p and p not in (".", "..")]
    cur = game_dir
    for idx, part in enumerate(parts):
        is_last = idx == len(parts) - 1
        if cur.is_dir():
            low = part.lower()
            exact_match: Path | None = None
            ci_match: Path | None = None
            try:
                for entry in cur.iterdir():
                    if entry.name == part:
                        exact_match = entry
                        break
                    if ci_match is None and entry.name.lower() == low:
                        ci_match = entry
            except OSError:
                pass
            chosen = exact_match or ci_match
            if chosen is not None and (
                (is_last and (chosen.is_file() or chosen.is_symlink()))
                or (not is_last and chosen.is_dir())
            ):
                cur = chosen
                continue
        cur = cur / part
    return cur, cur.exists()


def _cut_file(src: Path, game_dir: Path, rel: str, result: PatchResult) -> None:
    dst, existed = resolve_case_insensitive_dest(game_dir, rel)
    dst.parent.mkdir(parents=True, exist_ok=True)
    _make_tree_writable(dst.parent)
    if dst.is_symlink() or dst.is_file():
        _make_tree_writable(dst)
        dst.unlink()
    elif dst.is_dir():
        shutil.rmtree(dst)
    shutil.move(str(src), str(dst))
    _make_tree_writable(dst)
    display_rel = str(dst.relative_to(game_dir)).replace("\\", "/")
    if existed:
        result.overwritten.append(display_rel)
    else:
        result.added.append(display_rel)


def apply_patch_extract(
    exe_path: Path,
    game_dir: Path,
    analysis: PatchAnalysis,
    *,
    game: ManagedGame | None = None,
    extra_bin_dirs: list[Path] | None = None,
    log: LogCallback | None = None,
) -> PatchResult:
    """Extract a self-extracting patch archive into the Proton game folder and sync back to the original folder."""
    emit = log or (lambda _m: None)
    exe_path = exe_path.expanduser().resolve()
    target_dir = normalize_drive_c_path(game_dir.expanduser())
    if game is not None:
        original_dir = resolve_original_game_dir(game)
        target_dir = _ensure_isolated_proton_game_dir(target_dir, original_dir, log=emit)
    else:
        if not target_dir.is_symlink():
            target_dir = normalize_drive_c_path(target_dir.resolve())
        target_dir.mkdir(parents=True, exist_ok=True)
    emit(tr("log_patch_resolved_dest", path=target_dir))

    work_dir = cache_dir() / "patches" / f"extract_{os.getpid()}_{int(time.time() * 1000)}"
    extract_dir = work_dir / "extracted"
    extract_dir.mkdir(parents=True, exist_ok=True)
    result = PatchResult(mode="extract", proton_sync_dir=str(target_dir))

    try:
        emit(tr("log_patch_extracting", name=exe_path.name, tool=analysis.extract_tool or "zipfile"))
        if analysis.extract_tool == "zipfile":
            with zipfile.ZipFile(exe_path, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    rel = _safe_rel_path(_decode_zip_name(info))
                    if not rel:
                        continue
                    out = (extract_dir / rel).resolve()
                    try:
                        out.relative_to(extract_dir.resolve())
                    except ValueError:
                        continue
                    out.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as src_f, out.open("wb") as dst_f:
                        shutil.copyfileobj(src_f, dst_f)
        else:
            sevenzip = find_sevenzip(extra_bin_dirs)
            if sevenzip is None:
                raise RuntimeError(tr("err_no_7z", name=exe_path.name))
            res = subprocess.run(
                [str(sevenzip), "x", "-y", "-mmt=on", "-p", f"-o{extract_dir}", str(exe_path)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
            )
            if res.returncode != 0:
                detail = (res.stderr or res.stdout or "").strip()[-400:]
                raise RuntimeError(tr("err_patch_extract_fail", code=res.returncode, detail=detail))

        prefix = analysis.strip_prefix
        extracted_files: list[Path] = []
        for root, dirs, files in os.walk(extract_dir):
            rel_root = Path(root).relative_to(extract_dir)
            if rel_root.parts and rel_root.parts[0].startswith("$"):
                dirs[:] = []
                continue
            for fn in sorted(files):
                cand_f = Path(root) / fn
                if not cand_f.is_symlink():
                    extracted_files.append(cand_f)

        for src in extracted_files:
            rel_raw = str(src.relative_to(extract_dir)).replace("\\", "/")
            if prefix and rel_raw.startswith(prefix):
                rel_raw = rel_raw[len(prefix):]
            rel = _safe_rel_path(rel_raw)
            if not rel:
                continue
            _cut_file(src, target_dir, rel, result)

        if game is not None:
            _sync_patched_files_to_original(
                target_dir,
                resolve_original_game_dir(game),
                [*result.overwritten, *result.added],
                log=emit,
            )
        result.proton_synced = len(result.overwritten) + len(result.added)
        emit(tr("log_patch_done", overwritten=len(result.overwritten), added=len(result.added)))
        return result
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        emit(tr("log_patch_cleaned"))


def _prune_empty_dirs(start_dir: Path, stop_at: Path) -> None:
    stop_res = stop_at.resolve()
    cur = start_dir
    while True:
        try:
            cur_res = cur.resolve()
        except OSError:
            break
        if cur_res == stop_res or cur.is_symlink() or not cur.is_dir():
            break
        if cur.name.lower() in PROTECTED_WIN_DIRS:
            break
        try:
            if any(cur.iterdir()):
                break
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def _snapshot_drive_c_files(drive_c: Path) -> dict[Path, tuple[int, int, int]]:
    snap: dict[Path, tuple[int, int, int]] = {}
    if not drive_c.is_dir():
        return snap
    for root, dirs, files in os.walk(drive_c):
        rel = Path(root).relative_to(drive_c)
        if is_ignored_drive_c_rel(rel):
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if not is_ignored_drive_c_rel(rel / d)]
        for fn in files:
            p = Path(root) / fn
            try:
                st = p.stat()
                snap[p.resolve()] = (st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            except OSError:
                continue
    return snap


def _snapshot_dir_files(directory: Path) -> dict[Path, tuple[int, int, int]]:
    snap: dict[Path, tuple[int, int, int]] = {}
    if not directory.is_dir():
        return snap
    for root, _dirs, files in os.walk(directory):
        for fn in files:
            p = Path(root) / fn
            try:
                st = p.stat()
                snap[p.resolve()] = (st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            except OSError:
                continue
    return snap


def _collect_dir_changes(
    directory: Path,
    before_files: dict[Path, tuple[int, int, int]],
    game_base_map: dict[str, str],
) -> tuple[list[str], list[str]]:
    """Return `(overwritten_rels, added_rels)` inside `directory` relative to `before_files`."""
    overwritten: list[str] = []
    added: list[str] = []
    if not directory.is_dir():
        return overwritten, added
    for root, _dirs, files in os.walk(directory):
        for fn in sorted(files):
            p = Path(root) / fn
            try:
                rp = p.resolve()
                st = p.stat()
            except OSError:
                continue
            if _is_installer_boilerplate(fn) and fn.lower() not in game_base_map:
                continue
            rel = str(p.relative_to(directory)).replace("\\", "/")
            prev = before_files.get(rp)
            if prev is None:
                if st.st_size > 0:
                    added.append(rel)
            elif (st.st_size, st.st_mtime_ns, st.st_ctime_ns) != prev:
                overwritten.append(rel)
    return overwritten, added


def _unwrap_nested_patch_dir(
    target_dir: Path,
    added_rels: list[str],
    game_rel_map: dict[str, str],
    game_base_map: dict[str, str],
    game_top_dirs: set[str],
    result: PatchResult,
    *,
    emit: LogCallback,
) -> bool:
    """Unwrap files when an updater created a nested wrapper folder inside `target_dir`.

    For example, when browsing to `C:\\Program Files (x86)\\Vendor\\GameTitle`,
    InstallShield may append `\\GameTitle` or `\\Vendor\\GameTitle`, writing
    `target_dir/GameTitle/game.exe` and `target_dir/GameTitle/system/script.csx`.
    """
    if not added_rels:
        return False

    # Group newly added files by candidate wrapper prefix (depth 1 or 2) whose top segment
    # did not previously exist as a game subfolder.
    prefix_groups: dict[str, list[str]] = {}
    for rel in added_rels:
        parts = rel.split("/")
        if len(parts) < 2:
            continue
        if parts[0].lower() in game_top_dirs:
            continue
        prefix_groups.setdefault(parts[0], []).append(rel)
        if len(parts) >= 3 and parts[1].lower() not in game_top_dirs:
            prefix_groups.setdefault(f"{parts[0]}/{parts[1]}", []).append(rel)

    best_prefix = ""
    best_rels: list[str] = []
    best_score = 0
    for prefix, rels in prefix_groups.items():
        pref_slash = prefix + "/"
        exact_hits = 0
        base_hits = 0
        subdir_hits = 0
        for rel in rels:
            inner = rel[len(pref_slash) :]
            if inner.lower() in game_rel_map:
                exact_hits += 1
            elif Path(inner).name.lower() in game_base_map:
                base_hits += 1
            if "/" in inner and inner.split("/", 1)[0].lower() in game_top_dirs:
                subdir_hits += 1
        # Require at least one real game file match inside the wrapper to avoid false unwraps.
        if exact_hits == 0 and (base_hits == 0 or subdir_hits == 0):
            continue
        score = exact_hits * 50 + base_hits * 20 + subdir_hits * 15 + len(rels) * 2
        if score > best_score:
            best_score = score
            best_prefix = prefix
            best_rels = rels

    if not best_prefix:
        return False

    wrapper_dir = target_dir / best_prefix
    if not wrapper_dir.is_dir():
        return False

    pref_slash = best_prefix + "/"
    emit(tr("log_patch_fallback_root", path=wrapper_dir, count=len(best_rels)))
    moved_set = {r.lower() for r in best_rels}
    result.added = [r for r in result.added if r.lower() not in moved_set]
    for rel in sorted(best_rels):
        src = target_dir / rel
        if not src.is_file():
            continue
        inner = rel[len(pref_slash) :]
        _cut_file(src, target_dir, inner, result)
        _prune_empty_dirs(src.parent, target_dir)
    _prune_empty_dirs(wrapper_dir, target_dir)
    return True


def _pick_fallback_patch_root(
    changed_files: list[Path],
    drive_c: Path,
    target_rel: str,
    game_dir: Path,
    game_base_map: dict[str, str],
    game_top_dirs: set[str] | None = None,
    game_rel_map: dict[str, str] | None = None,
) -> tuple[Path, list[Path]] | None:
    """Pick the actual game-level subfolder for fallback moved files.

    Never returns `drive_c` or a protected Windows directory (e.g. `Program Files`),
    and never mistakes a known game subfolder (e.g. `system/` or `GameData/`) for the
    game root, so root files and subdirectory files are always moved together cleanly.
    """
    if not changed_files:
        return None
    drive_c_res = drive_c.resolve()
    wanted_names = {n.lower() for n in (game_dir.name, Path(target_rel).name) if n}
    known_subdirs = {d.lower() for d in (game_top_dirs or set())}
    rel_map_low = {k.lower(): v for k, v in (game_rel_map or {}).items()}

    # Build lookup: basename_lower -> list of known relative path tuples (e.g. ("system", "yosuga.csx"))
    rel_parts_by_name: dict[str, list[tuple[str, ...]]] = {}
    for rel_low in rel_map_low:
        parts = tuple(p for p in rel_low.split("/") if p)
        if parts:
            rel_parts_by_name.setdefault(parts[-1], []).append(parts)
    for base_low, rel_val in game_base_map.items():
        parts = tuple(p for p in rel_val.replace("\\", "/").lower().split("/") if p)
        if parts and parts not in rel_parts_by_name.get(base_low.lower(), []):
            rel_parts_by_name.setdefault(base_low.lower(), []).append(parts)

    valid_files: list[tuple[Path, Path]] = []
    candidate_roots: set[Path] = set()

    def _is_valid_cand_root(cand: Path) -> bool:
        if cand == drive_c_res or cand.name.lower() in PROTECTED_WIN_DIRS:
            return False
        try:
            crel = cand.relative_to(drive_c_res)
        except ValueError:
            return False
        if not crel.parts or is_ignored_drive_c_rel(crel):
            return False
        return True

    for fp in changed_files:
        try:
            rel = fp.relative_to(drive_c_res)
        except ValueError:
            continue
        if is_ignored_drive_c_rel(rel) or len(rel.parts) < 2:
            continue
        first_low = rel.parts[0].lower()
        # If directly inside a protected top-level dir (e.g. Program Files\foo.exe), skip.
        if first_low in PROTECTED_WIN_DIRS and len(rel.parts) < 3:
            continue
        valid_files.append((fp, rel))

        parts_low = tuple(p.lower() for p in rel.parts)
        fn_low = parts_low[-1]

        # 1. Exact relative-path suffix match against known game files (e.g. `.../Vendor/system/script.csx` -> `.../Vendor`)
        for known_parts in rel_parts_by_name.get(fn_low, []):
            klen = len(known_parts)
            if len(parts_low) > klen and parts_low[-klen:] == known_parts:
                cand = drive_c_res.joinpath(*rel.parts[: len(rel.parts) - klen])
                if _is_valid_cand_root(cand):
                    candidate_roots.add(cand)

        # 2. Ancestor matching the game's folder name (e.g. `.../Program Files/Vendor/GameTitle`)
        for depth in range(len(rel.parts) - 1, 0, -1):
            seg = rel.parts[depth - 1]
            if seg.lower() in PROTECTED_WIN_DIRS:
                continue
            if seg.lower() in wanted_names:
                cand = drive_c_res.joinpath(*rel.parts[:depth])
                if _is_valid_cand_root(cand):
                    candidate_roots.add(cand)
                break

        # 3. Walk up past any known game subfolders (`system`, `GameData`, `data`, etc.)
        depth = len(rel.parts) - 1
        while depth > 1 and rel.parts[depth - 1].lower() in known_subdirs:
            depth -= 1
        cand = drive_c_res.joinpath(*rel.parts[:depth])
        if _is_valid_cand_root(cand):
            is_pf = first_low in ("program files", "program files (x86)")
            # For `Program Files*/<SingleDir>/<file>`, accept `<SingleDir>` if it holds a known game file/subdir
            if not is_pf or depth >= 3 or fn_low in game_base_map or depth < len(rel.parts) - 1:
                candidate_roots.add(cand)

    if not candidate_roots:
        return None

    best_root: Path | None = None
    best_files: list[Path] = []
    best_score = (-1, -1)

    for cand_root in candidate_roots:
        if not _is_valid_cand_root(cand_root):
            continue
        flist: list[Path] = []
        exact_matches = 0
        base_matches = 0
        subdir_matches = 0
        for fp, _rel in valid_files:
            try:
                sub = fp.relative_to(cand_root)
            except ValueError:
                continue
            flist.append(fp)
            sub_str = str(sub).replace("\\", "/").lower()
            if sub_str in rel_map_low or (
                len(sub.parts) == 1 and sub.name.lower() in game_base_map and "/" not in game_base_map[sub.name.lower()]
            ):
                exact_matches += 1
            elif sub.name.lower() in game_base_map:
                base_matches += 1
            if len(sub.parts) >= 2 and sub.parts[0].lower() in known_subdirs:
                subdir_matches += 1

        if not flist:
            continue
        # Reject shallow Program Files*/Vendor roots unless they actually match game files/subdirs or wanted name
        crel = cand_root.relative_to(drive_c_res)
        if (
            crel.parts[0].lower() in ("program files", "program files (x86)")
            and len(crel.parts) == 2
            and exact_matches == 0
            and base_matches == 0
            and subdir_matches == 0
            and cand_root.name.lower() not in wanted_names
        ):
            continue

        score = (
            exact_matches * 50
            + base_matches * 20
            + subdir_matches * 15
            + len(flist) * 2
            + (100 if cand_root.name.lower() in wanted_names else 0)
        )
        # Prefer deeper root on ties so `Program Files/Vendor/Game` beats `Program Files/Vendor`.
        rank = (score, len(crel.parts))
        if rank > best_score:
            best_score = rank
            best_root = cand_root
            best_files = flist

    if best_root is None:
        return None
    return best_root, sorted(best_files)


def _should_mirror_wow64_subkey(subkey: str) -> bool:
    low = subkey.strip("\\").lower()
    if not low:
        return False
    if low.startswith("microsoft\\windows\\currentversion\\uninstall"):
        return True
    first = low.split("\\", 1)[0]
    return first not in ("classes", "clients", "microsoft", "policies", "wine", "wow6432node")


def _mirror_wow64_reg_sections(text: str) -> str:
    r"""Ensure HKLM\Software\... and HKLM\Software\Wow6432Node\... both exist for game keys."""
    lines = text.splitlines()
    sections: list[tuple[str, list[str]]] = []
    existing_lower: set[str] = set()
    cur_header: str | None = None
    cur_body: list[str] = []

    for line in lines:
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            if cur_header is not None:
                sections.append((cur_header, cur_body))
            cur_header = s[1:-1]
            existing_lower.add(cur_header.lower())
            cur_body = []
        elif cur_header is not None:
            if s:
                cur_body.append(line)
    if cur_header is not None:
        sections.append((cur_header, cur_body))

    extra_lines: list[str] = []
    hklm_sw = "hkey_local_machine\\software\\"
    hklm_wow = "hkey_local_machine\\software\\wow6432node\\"
    for header, body in sections:
        if not body:
            continue
        low = header.lower()
        mirror: str | None = None
        if low.startswith(hklm_wow):
            sub = header[len(hklm_wow) :]
            if _should_mirror_wow64_subkey(sub):
                mirror = "HKEY_LOCAL_MACHINE\\Software\\" + sub
        elif low.startswith(hklm_sw):
            sub = header[len(hklm_sw) :]
            if _should_mirror_wow64_subkey(sub):
                mirror = "HKEY_LOCAL_MACHINE\\Software\\Wow6432Node\\" + sub
        if mirror and mirror.lower() not in existing_lower:
            existing_lower.add(mirror.lower())
            extra_lines.append("")
            extra_lines.append(f"[{mirror}]")
            extra_lines.extend(body)

    if not extra_lines:
        return text
    return text.rstrip("\r\n") + "\r\n" + "\r\n".join(extra_lines) + "\r\n"


def _repair_prefix_reg_paths(pfx: Path, old_win_paths: list[str], target_win_dir: str) -> int:
    r"""Rewrite stale Z:\ or old C:\ install paths directly inside Wine `system.reg` and `user.reg`."""
    new_esc = escape_wine_reg_str(target_win_dir.rstrip("\\/"))
    candidates: list[str] = []
    seen: set[str] = set()
    target_low = target_win_dir.rstrip("\\/").lower()
    for raw in old_win_paths:
        clean = raw.strip().rstrip("\\/")
        if not clean or clean.lower() == target_low or clean.lower() in seen:
            continue
        seen.add(clean.lower())
        candidates.append(clean)
    if not candidates:
        return 0

    total = 0
    for name in ("system.reg", "user.reg"):
        reg_file = pfx / name
        if not reg_file.is_file():
            continue
        try:
            content = reg_file.read_text(encoding="utf-8", errors="surrogateescape")
        except OSError:
            continue
        updated = content
        file_hits = 0
        for old_path in candidates:
            variants = [old_path.replace("\\", "\\\\")]
            wine_esc = escape_wine_reg_str(old_path)
            if wine_esc != variants[0]:
                variants.append(wine_esc)
            for old_esc in variants:
                pat = re.compile(re.escape(old_esc) + r'(?=\\\\|\\"|\"|\r|\n|$)', re.IGNORECASE)
                updated, n = pat.subn(lambda _m: new_esc, updated)
                file_hits += n
        if file_hits > 0:
            try:
                atomic_write_bytes(reg_file, updated.encode("utf-8", errors="surrogateescape"))
                total += file_hits
            except OSError:
                continue
    return total


_DOC_OR_ARCHIVE_EXTS = {
    ".txt", ".md", ".pdf", ".url", ".lnk", ".rtf", ".html", ".htm",
    ".zip", ".rar", ".7z", ".lzh", ".tar", ".gz", ".xz",
    ".iso", ".mds", ".mdf", ".bin", ".cue", ".img", ".nrg",
    ".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp",
}


def _is_standalone_patch_exe(exe_path: Path) -> bool:
    """Return True only when `exe_path` does not rely on companion files in its folder."""
    parent = exe_path.parent.resolve()
    home = Path.home().resolve()
    generic_dirs = {
        home,
        home / "Downloads",
        home / "Desktop",
        home / "Documents",
        Path("/tmp").resolve(),
    }
    if parent in generic_dirs:
        return True
    try:
        entries = list(parent.iterdir())
    except OSError:
        return False
    exe_res = exe_path.resolve()
    for entry in entries:
        if entry.name.startswith("."):
            continue
        try:
            if entry.resolve() == exe_res:
                continue
        except OSError:
            if entry.name == exe_path.name:
                continue
        if entry.is_dir():
            return False
        if entry.suffix.lower() not in _DOC_OR_ARCHIVE_EXTS:
            return False
    return True


def _prepare_staging_reg_for_patch(
    game: ManagedGame,
    game_dir: Path,
    target_win_dir: str,
    out_reg: Path,
) -> Path | None:
    reg_p, raw_p = find_game_reg_backups(game)
    src_p = raw_p if (raw_p is not None and raw_p.is_file()) else (reg_p if (reg_p is not None and reg_p.is_file()) else None)
    if src_p is None:
        return None

    raw_bytes = src_p.read_bytes()
    text = decode_legacy_wine_escapes_in_reg(decode_text_bytes(raw_bytes) or "")
    new_esc = target_win_dir.rstrip("\\/").replace("\\", "\\\\")
    old_candidates: list[str] = []
    if game.old_install_rel:
        old_candidates.append("C:\\" + game.old_install_rel.replace("/", "\\").strip("\\"))
    try:
        old_candidates.append("Z:\\" + str(game_dir.resolve()).lstrip("/").replace("/", "\\"))
    except OSError:
        old_candidates.append("Z:\\" + str(game_dir).lstrip("/").replace("/", "\\"))

    updated = text
    target_low = target_win_dir.rstrip("\\/").lower()
    for old_win in old_candidates:
        clean = old_win.rstrip("\\/")
        if not clean or clean.lower() == target_low:
            continue
        old_esc = clean.replace("\\", "\\\\")
        pat = re.compile(re.escape(old_esc) + r'(?=\\\\|\\"|\"|\r|\n|$)', re.IGNORECASE)
        updated = pat.sub(lambda _m: new_esc, updated)

    updated = _mirror_wow64_reg_sections(updated)
    return write_utf16le_reg(updated, out_reg)


def _build_show_dotfiles_reg_text() -> str:
    """Enable Wine's ShowDotFiles so hidden Linux folders (e.g. .local) appear in dialogs."""
    lines = [
        "Windows Registry Editor Version 5.00",
        "",
        r"[HKEY_CURRENT_USER\Software\Wine]",
        '"ShowDotFiles"="Y"',
        "",
    ]
    return "\r\n".join(lines)


def _stage_hidpi_companion_patch_dir(
    exe_path: Path,
    stage_dir: Path,
    installer_dpi: int,
) -> Path | None:
    """Create a temporary symlinked run directory with scaled `.fontheight` in `data/gui.u.txt`.

    Delphi/QLIE updater executables (e.g. ωstar / QLIE patchers) scale their form layout
    using `LogPixels`, then overwrite `MainForm.Font.Height` from `data/gui.u.txt` (e.g. `-11`),
    shrinking text on HiDPI displays. Staging a symlinked folder with only the small `gui.u.txt`
    scaled preserves the user's downloaded files untouched while giving crisp native 4K fonts.
    """
    if installer_dpi <= 96:
        return None
    parent = exe_path.parent
    data_subdir: Path | None = None
    try:
        for child in parent.iterdir():
            if child.is_dir() and child.name.lower() == "data":
                data_subdir = child
                break
    except OSError:
        return None
    if data_subdir is None:
        return None

    gui_file: Path | None = None
    try:
        for child in data_subdir.iterdir():
            if child.is_file() and child.name.lower() in ("gui.u.txt", "gui.txt"):
                gui_file = child
                break
    except OSError:
        return None
    if gui_file is None:
        return None

    try:
        raw = gui_file.read_bytes()
    except OSError:
        return None
    if raw.startswith(b"\xff\xfe"):
        bom, enc = b"\xff\xfe", "utf-16-le"
        text = raw[2:].decode(enc, errors="ignore")
    elif raw.startswith(b"\xfe\xff"):
        bom, enc = b"\xfe\xff", "utf-16-be"
        text = raw[2:].decode(enc, errors="ignore")
    elif raw.startswith(b"\xef\xbb\xbf"):
        bom, enc = b"\xef\xbb\xbf", "utf-8"
        text = raw[3:].decode(enc, errors="ignore")
    else:
        bom, enc = b"", "utf-8"
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            enc = "cp932"
            text = raw.decode(enc, errors="ignore")

    scale = installer_dpi / 96.0
    changed = False

    def _scale_fh(match: re.Match[str]) -> str:
        nonlocal changed
        val = int(match.group(2))
        if val == 0:
            return match.group(0)
        scaled = int(round(val * scale))
        if scaled != val:
            changed = True
        return f"{match.group(1)}{scaled}"

    scaled_text = re.sub(r"(?i)(\.fontheight\s*=\s*)(-?\d+)", _scale_fh, text)
    if not changed:
        return None

    try:
        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
        stage_dir.mkdir(parents=True, exist_ok=True)
        for child in parent.iterdir():
            if child == data_subdir:
                sdata = stage_dir / child.name
                sdata.mkdir(parents=True, exist_ok=True)
                for dchild in data_subdir.iterdir():
                    if dchild == gui_file:
                        (sdata / dchild.name).write_bytes(bom + scaled_text.encode(enc, errors="ignore"))
                    else:
                        os.symlink(dchild, sdata / dchild.name)
            else:
                os.symlink(child, stage_dir / child.name)
        staged_exe = stage_dir / exe_path.name
        return staged_exe if staged_exe.exists() else None
    except OSError:
        shutil.rmtree(stage_dir, ignore_errors=True)
        return None


def _ensure_wine_drive_c(pfx: Path, drive_c: Path) -> None:
    """Ensure `pfx/dosdevices/c:` maps directly to Proton's `drive_c`."""
    c_link = pfx / "dosdevices" / "c:"
    try:
        if c_link.exists() and c_link.resolve() == drive_c.resolve():
            return
    except OSError:
        pass
    set_wine_drive_symlink(pfx, "c", Path("../drive_c"))


def apply_patch_container(
    exe_path: Path,
    game: ManagedGame,
    proton: ProtonTool,
    target_rel_dir: str,
    required_files: list[str] | None = None,
    *,
    installer_dpi: int = 96,
    japanese_locale: bool = True,
    runner: ProtonRunner | None = None,
    on_process: ProcessCallback | None = None,
    log: LogCallback | None = None,
) -> PatchResult:
    """Run an updater `.exe` inside the game's Proton container and sync patched files."""
    emit = log or (lambda _m: None)
    exe_path = exe_path.expanduser().resolve()
    original_dir = resolve_original_game_dir(game)
    compat_dir = resolve_game_compat_dir(game)
    if compat_dir is None:
        raise RuntimeError(tr("lib_proton_dir_missing_msg", path=game.compat_dir or "-"))
    compat_dir.mkdir(parents=True, exist_ok=True)

    active_runner = runner or ProtonRunner(extra_bin_dirs=[data_dir() / "bin"], log=emit)
    work_dir = cache_dir() / "patches" / f"run_{game.game_id}_{os.getpid()}_{int(time.time() * 1000)}"
    reg_dir = work_dir / "reg"
    result = PatchResult(mode="container")

    try:
        with kde_center_wine_windows():
            return _run_patch_container_body(
                exe_path=exe_path,
                game=game,
                original_dir=original_dir,
                compat_dir=compat_dir,
                proton=proton,
                target_rel_dir=target_rel_dir,
                required_files=required_files or [],
                installer_dpi=installer_dpi,
                japanese_locale=japanese_locale,
                active_runner=active_runner,
                reg_dir=reg_dir,
                result=result,
                on_process=on_process,
                emit=emit,
            )
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        emit(tr("log_patch_cleaned"))


def _run_patch_container_body(
    *,
    exe_path: Path,
    game: ManagedGame,
    original_dir: Path,
    compat_dir: Path,
    proton: ProtonTool,
    target_rel_dir: str,
    required_files: list[str],
    installer_dpi: int,
    japanese_locale: bool,
    active_runner: ProtonRunner,
    reg_dir: Path,
    result: PatchResult,
    on_process: ProcessCallback | None,
    emit: LogCallback,
) -> PatchResult:
    reg_dir.mkdir(parents=True, exist_ok=True)
    mounts = [exe_path.parent, reg_dir]
    if original_dir.is_dir():
        mounts.append(original_dir)
    appid_str = str(game.steam_appid or 0)

    pfx = resolve_wineprefix(compat_dir)
    if not (pfx / "system.reg").is_file():
        emit(tr("log_bootstrap_prefix", path=compat_dir, proton=proton.display_name))
        active_runner.run_sync(
            proton,
            compat_dir,
            ["wineboot.exe", "-u"],
            verb="waitforexitandrun",
            mounts=mounts,
            japanese_locale=japanese_locale,
            installer_mode=True,
            appid=appid_str,
        )
        pfx = resolve_wineprefix(compat_dir)
        active_runner.wait_wineserver(proton, pfx, compat_dir=compat_dir, timeout=8.0)

    drive_c = (pfx / "drive_c").resolve()
    drive_c.mkdir(parents=True, exist_ok=True)

    fallback_name = original_dir.name or game.game_id or "GalgamePatch"
    if target_rel_dir.strip():
        target_rel = sanitize_target_rel_dir(target_rel_dir, fallback_name)
        target_dir = _resolve_rel_in_drive_c(drive_c, target_rel)
    else:
        located = resolve_proton_patch_target(game)
        if located is not None:
            target_dir = located
            try:
                target_rel = str(target_dir.relative_to(drive_c)).replace("\\", "/")
            except ValueError:
                target_rel = sanitize_target_rel_dir(game.old_install_rel or fallback_name, fallback_name)
        else:
            target_rel = sanitize_target_rel_dir(game.old_install_rel or fallback_name, fallback_name)
            target_dir = _resolve_rel_in_drive_c(drive_c, target_rel)

    # Ensure target_dir is a complete standalone directory inside Proton drive_c.
    target_dir = _ensure_isolated_proton_game_dir(target_dir, original_dir, log=emit)
    if required_files and original_dir.is_dir():
        for raw_req in required_files:
            rel_req = _safe_rel_path(raw_req)
            if not rel_req:
                continue
            dst_req, existed_dst = resolve_case_insensitive_dest(target_dir, rel_req)
            if not existed_dst:
                src_req, existed_src = resolve_case_insensitive_dest(original_dir, rel_req)
                if existed_src and src_req.is_file():
                    dst_req.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_req, dst_req)
                    _make_tree_writable(dst_req)

    try:
        target_rel = str(target_dir.relative_to(drive_c)).replace("\\", "/")
    except ValueError:
        pass
    target_win_dir = "C:\\" + target_rel.replace("/", "\\")
    result.proton_sync_dir = str(target_dir)
    emit(tr("log_patch_resolved_dest", path=target_dir))

    # Flush wineserver before editing system.reg / user.reg directly so edits aren't overwritten.
    active_runner.wait_wineserver(proton, pfx, compat_dir=compat_dir, timeout=6.0)

    # Repair any stale Z:\ or old C:\ install paths directly in system.reg / user.reg first.
    stale_win_paths: list[str] = [
        "Z:\\" + str(safe_resolve(original_dir)).lstrip("/").replace("/", "\\"),
    ]
    if game.old_install_rel:
        stale_win_paths.append("C:\\" + game.old_install_rel.replace("/", "\\").strip("\\"))
    repaired = _repair_prefix_reg_paths(pfx, stale_win_paths, target_win_dir)
    if repaired > 0:
        emit(tr("log_patch_reg_repaired", count=repaired, target=target_win_dir))

    # If the patcher has a companion `data/gui.u.txt` overriding `.fontheight` (e.g. `-11`),
    # stage a symlinked run dir with scaled fontheight so native HiDPI renders sharp 4K fonts.
    hidpi_staged_exe = _stage_hidpi_companion_patch_dir(
        exe_path, reg_dir.parent / "patch_stage", installer_dpi
    )

    patch_exe_paths: list[str] = ["Z:" + str(exe_path).replace("/", "\\")]
    if hidpi_staged_exe is not None:
        patch_exe_paths.append("Z:" + str(hidpi_staged_exe).replace("/", "\\"))
    if _is_standalone_patch_exe(exe_path):
        patch_exe_paths.append(f"{target_win_dir}\\{exe_path.name}")

    regs_to_import: list[Path] = []
    orig_dpi = read_prefix_dpi(pfx)
    dpi_applied = False
    if installer_dpi > orig_dpi:
        dpi_reg = write_utf16le_reg(
            build_dpi_reg_text(installer_dpi, high_dpi_exes=patch_exe_paths),
            reg_dir / "dpi.reg",
        )
        regs_to_import.append(dpi_reg)
        dpi_applied = True

    font_reg = prepare_japanese_fonts(pfx, reg_dir / "jp_fonts.reg", extra_font_dirs=[data_dir() / "fonts"], log=emit)
    if font_reg is not None:
        regs_to_import.append(font_reg)

    # Enable Wine's ShowDotFiles so hidden Linux directories (e.g. .local) are visible under Z:.
    dotfiles_reg = write_utf16le_reg(_build_show_dotfiles_reg_text(), reg_dir / "show_dotfiles.reg")
    regs_to_import.append(dotfiles_reg)

    # Seed & verify game registry entries (both 32-bit Wow6432Node and 64-bit views)
    # pointed at C:\<target_rel> inside the Proton container.
    seeded_reg = _prepare_staging_reg_for_patch(game, original_dir, target_win_dir, reg_dir / "game_seed.reg")
    if seeded_reg is not None:
        regs_to_import.append(seeded_reg)

    # If the updater has a companion config (e.g. `data/config.u.txt`) declaring a registry lookup key,
    # also seed that key pointing at C:\<target_rel> so imported games or games without reg backups
    # are auto-detected immediately.
    companion_cfg = _parse_companion_patch_config(exe_path)
    companion_seed_reg: Path | None = None
    if companion_cfg is not None:
        companion_seed_reg = _build_companion_seed_reg(
            companion_cfg,
            target_win_dir,
            reg_dir / "companion_seed.reg",
        )
        if companion_seed_reg is not None:
            regs_to_import.append(companion_seed_reg)

    combined_reg = (
        regs_to_import[0]
        if len(regs_to_import) == 1
        else merge_reg_files(regs_to_import, reg_dir / "patch_combined.reg")
    )
    reg_proc = active_runner.run_sync(
        proton,
        compat_dir,
        ["regedit.exe", "/S", "Z:" + str(combined_reg).replace("/", "\\")],
        verb="waitforexitandrun",
        mounts=mounts,
        japanese_locale=japanese_locale,
        installer_mode=True,
        appid=appid_str,
    )
    active_runner.wait_wineserver(proton, pfx, compat_dir=compat_dir, timeout=8.0)

    verify_target = seeded_reg or companion_seed_reg
    if verify_target is not None:
        matched_reg, total_reg = verify_reg_imported(pfx, verify_target)
        if total_reg > 0:
            if reg_proc.returncode == 0 and matched_reg >= total_reg:
                emit(tr("log_patch_reg_seeded", matched=matched_reg, total=total_reg, target=target_win_dir))
            else:
                emit(tr("log_patch_reg_seed_warn", matched=matched_reg, total=total_reg, code=reg_proc.returncode))

    before_files = _snapshot_drive_c_files(drive_c)
    if target_dir.is_dir():
        before_files.update(_snapshot_dir_files(target_dir))
    try:
        distinct_orig = original_dir.is_dir() and original_dir.resolve() != target_dir.resolve()
    except OSError:
        distinct_orig = False
    before_orig_files = _snapshot_dir_files(original_dir) if distinct_orig else {}
    before_reg = take_prefix_snapshot(pfx)
    game_rel_map, game_top_dirs, game_base_map = _index_game_dir(target_dir)

    # Ensure C: maps cleanly to Proton's drive_c so the game is selectable at C:\<target_rel>.
    try:
        _ensure_wine_drive_c(pfx, drive_c)
    except OSError:
        pass
    emit(tr("log_patch_mapped_drive", target_win=target_win_dir))

    # Stage the patch .exe temporarily inside target_dir ONLY when it is a standalone
    # single-file .exe. Multi-file patch folders (with companion language/gui/data files)
    # must run in-place from their own folder so they can locate their sibling resources.
    staged_exe: Path | None = None
    run_mounts = [target_dir, *mounts]
    if hidpi_staged_exe is not None:
        run_mounts.append(hidpi_staged_exe.parent)
        win_exe = "Z:" + str(hidpi_staged_exe).replace("/", "\\")
        run_cwd = hidpi_staged_exe.parent
    elif _is_standalone_patch_exe(exe_path):
        try:
            cand_stage = target_dir / exe_path.name
            if cand_stage.exists() or cand_stage.is_symlink():
                cand_stage = target_dir / f"__patch_{os.getpid()}_{exe_path.name}"
            shutil.copy2(exe_path, cand_stage)
            staged_exe = cand_stage
            win_exe = f"{target_win_dir}\\{staged_exe.name}"
            run_cwd = target_dir
            emit(tr("log_patch_staged_exe", path=staged_exe))
        except OSError:
            win_exe = "Z:" + str(exe_path).replace("/", "\\")
            run_cwd = exe_path.parent
    else:
        win_exe = "Z:" + str(exe_path).replace("/", "\\")
        run_cwd = exe_path.parent

    emit(tr("log_patch_launch", cmd=win_exe))
    try:
        proc = active_runner.spawn(
            proton,
            compat_dir,
            [win_exe],
            verb="waitforexitandrun",
            mounts=run_mounts,
            japanese_locale=japanese_locale,
            installer_mode=True,
            appid=appid_str,
            cwd=run_cwd,
            start_new_session=True,
        )
        if on_process is not None:
            on_process(proc)
        if proc.stdout is not None:
            try:
                for line in proc.stdout:
                    text = line.rstrip("\r\n")
                    if text:
                        emit(text)
            except (ValueError, OSError):
                pass
            finally:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
        result.return_code = proc.wait()
        active_runner.wait_wineserver(proton, pfx, compat_dir=compat_dir, timeout=10.0)
    finally:
        if staged_exe is not None:
            try:
                staged_exe.unlink(missing_ok=True)
            except OSError:
                pass
        if dpi_applied and read_prefix_dpi(pfx) == installer_dpi:
            rst_reg = write_utf16le_reg(
                build_dpi_reg_text(orig_dpi, high_dpi_exes=patch_exe_paths),
                reg_dir / "dpi_reset.reg",
            )
            active_runner.run_sync(
                proton,
                compat_dir,
                ["regedit.exe", "/S", "Z:" + str(rst_reg).replace("/", "\\")],
                mounts=mounts,
                japanese_locale=japanese_locale,
                installer_mode=True,
                appid=appid_str,
            )
            active_runner.wait_wineserver(proton, pfx, compat_dir=compat_dir, timeout=6.0)

    # 1. Record files updated or added directly inside target_dir.
    overwritten_target, added_target = _collect_dir_changes(target_dir, before_files, game_base_map)
    result.overwritten.extend(overwritten_target)
    result.added.extend(added_target)

    # 2. If updater accidentally created a nested duplicate wrapper folder inside target_dir
    #    (e.g. `target_dir/GameTitle/game.exe`), unwrap and apply those files cleanly.
    if not result.overwritten and result.added:
        _unwrap_nested_patch_dir(
            target_dir,
            list(result.added),
            game_rel_map,
            game_base_map,
            game_top_dirs,
            result,
            emit=emit,
        )

    # 3. Fallback: if updater wrote to another folder in drive_c (e.g. `Program Files/Vendor`
    #    or `Program Files (x86)/Vendor` instead of `.../Vendor/GameTitle`), locate the true
    #    game-level root and move all its changed files into target_dir with exact relative paths.
    has_meaningful_target_hit = bool(result.overwritten) or any(
        (r.lower() in game_rel_map)
        or (Path(r).name.lower() in game_base_map)
        or ("/" in r and r.split("/", 1)[0].lower() in game_top_dirs)
        for r in result.added
    )
    if not has_meaningful_target_hit:
        target_res = target_dir.resolve()
        other_changed: list[Path] = []
        for root, dirs, files in os.walk(drive_c):
            rel_root = Path(root).relative_to(drive_c)
            if is_ignored_drive_c_rel(rel_root):
                dirs[:] = []
                continue
            dirs[:] = [d for d in dirs if not is_ignored_drive_c_rel(rel_root / d)]
            for fn in files:
                if _is_installer_boilerplate(fn) and fn.lower() not in game_base_map:
                    continue
                p = Path(root) / fn
                try:
                    rp = p.resolve()
                    st = p.stat()
                except OSError:
                    continue
                try:
                    rp.relative_to(target_res)
                    continue
                except ValueError:
                    pass
                if st.st_size == 0:
                    continue
                prev = before_files.get(rp)
                if prev is None or (st.st_size, st.st_mtime_ns, st.st_ctime_ns) != prev:
                    other_changed.append(rp)
        picked = _pick_fallback_patch_root(
            other_changed,
            drive_c,
            target_rel,
            target_dir,
            game_base_map,
            game_top_dirs,
            game_rel_map,
        )
        if picked is not None:
            fallback_root, fallback_files = picked
            emit(tr("log_patch_fallback_root", path=fallback_root, count=len(fallback_files)))
            for rp in fallback_files:
                rel = str(rp.relative_to(fallback_root)).replace("\\", "/")
                _cut_file(rp, target_dir, rel, result)
                _prune_empty_dirs(rp.parent, drive_c)

    # 4. Also detect if the updater wrote directly into original_dir (via Z:\...) and sync back to target_dir.
    synced_from_orig = False
    if distinct_orig and not result.overwritten and not result.added:
        orig_overwritten, orig_added = _collect_dir_changes(original_dir, before_orig_files, game_base_map)
        if orig_overwritten or orig_added:
            result.overwritten.extend(orig_overwritten)
            result.added.extend(orig_added)
            if not result.overwritten and result.added:
                _unwrap_nested_patch_dir(
                    original_dir,
                    list(result.added),
                    game_rel_map,
                    game_base_map,
                    game_top_dirs,
                    result,
                    emit=emit,
                )
            _sync_patched_files_between_dirs(
                original_dir,
                target_dir,
                [*result.overwritten, *result.added],
                log=emit,
                log_key="log_patch_proton_synced",
            )
            synced_from_orig = True

    if not result.overwritten and not result.added:
        emit(tr("log_patch_no_files"))

    # Record & back up any registry changes made inside the Proton container.
    after_reg = take_prefix_snapshot(pfx)
    patch_reg = reg_dir / "patch_diff.reg"
    changed_reg = export_reg_diff(
        before_reg,
        after_reg,
        patch_reg,
        filter_noise=True,
    )
    if changed_reg > 0:
        backup_dir = data_dir() / "reg_backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        saved_reg = backup_dir / f"{game.game_id}_patch_{int(time.time())}.reg"
        shutil.copy2(patch_reg, saved_reg)
        result.reg_updated = changed_reg
        emit(tr("log_patch_reg_updated", count=changed_reg))

    if not synced_from_orig:
        _sync_patched_files_to_original(
            target_dir,
            original_dir,
            [*result.overwritten, *result.added],
            log=emit,
        )
    result.proton_synced = len(result.overwritten) + len(result.added)
    emit(tr("log_patch_done", overwritten=len(result.overwritten), added=len(result.added)))
    return result
