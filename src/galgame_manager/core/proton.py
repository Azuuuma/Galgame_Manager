"""Proton / Steam Linux Runtime discovery and execution (native Steam Runtime + umu-run)."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from ..config import __version__, data_dir, default_steam_root
from ..i18n import tr
from .models import ProtonTool, RunnerBackend
from .utils import atomic_write_bytes, close_http_error, find_binary, find_sevenzip, sanitized_env

LogCallback = Callable[[str], None]

COMPAT_TOOL_KEY_RE = re.compile(r'"compat_tools"\s*\{[^}]*?"([^"]+)"\s*\{', re.DOTALL)
DISPLAY_NAME_RE = re.compile(r'"display_name"\s+"([^"]+)"')
REQUIRE_TOOL_RE = re.compile(r'"require_tool_appid"\s+"(\d+)"')
INSTALLDIR_RE = re.compile(r'"installdir"\s+"([^"]+)"', re.IGNORECASE)
COMMANDLINE_RE = re.compile(r'"commandline"\s+"([^"]+)"', re.IGNORECASE)
STEAM_LIB_PATH_RE = re.compile(r'"path"\s+"([^"]+)"')

RUNTIME_APPID_NAMES: dict[str, list[str]] = {
    "4183110": ["SteamLinuxRuntime_4", "SteamLinuxRuntime_steamrt4", "SteamLinuxRuntime_4.0", "SteamLinuxRuntime 4.0"],
    "1628350": ["SteamLinuxRuntime_sniper"],
    "1391110": ["SteamLinuxRuntime_soldier"],
}

INSTALLER_DLL_OVERRIDES = "winemenubuilder.exe=d;mscoree,mshtml="


def _merge_dll_overrides(existing: str, additions: str) -> str:
    """Append `additions` DLL override entries unless already defined in `existing`."""
    cur_parts = [p.strip() for p in existing.split(";") if p.strip()]
    defined_names: set[str] = set()
    for part in cur_parts:
        left = part.split("=", 1)[0]
        for name in left.split(","):
            n = name.strip().lower()
            if n:
                defined_names.add(n)
    for part in additions.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        left, mode = part.split("=", 1)
        missing = [
            n.strip()
            for n in left.split(",")
            if n.strip() and n.strip().lower() not in defined_names
        ]
        if missing:
            cur_parts.append(f"{','.join(missing)}={mode.strip()}")
            for n in missing:
                defined_names.add(n.lower())
    return ";".join(cur_parts)


def _steam_library_folders(steam_root: Path) -> list[Path]:
    libs: list[Path] = [steam_root]
    vdf = steam_root / "steamapps" / "libraryfolders.vdf"
    if vdf.is_file():
        try:
            text = vdf.read_text(encoding="utf-8", errors="ignore")
            for m in STEAM_LIB_PATH_RE.finditer(text):
                p = Path(m.group(1).replace("\\\\", "\\"))
                if p.is_dir() and p not in libs:
                    libs.append(p)
        except OSError:
            pass
    return libs


def _read_required_runtime(proton_dir: Path) -> str | None:
    for fname in ("toolmanifest.vdf", "toolmanifest_x86_64.vdf"):
        manifest = proton_dir / fname
        if not manifest.is_file():
            continue
        try:
            text = manifest.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        m = REQUIRE_TOOL_RE.search(text)
        if m:
            return m.group(1)
    return None


def is_proton_ge(text: str) -> bool:
    low = text.lower()
    return "ge-proton" in low or "proton-ge" in low


def is_proton_ge_latest(tool: ProtonTool) -> bool:
    for text in (tool.display_name, tool.compat_name):
        low = text.strip().lower()
        if not is_proton_ge(low):
            continue
        if "latest" in low:
            return True
        if not re.search(r"\d", low):
            return True
    return False


def official_proton_compat_name(folder_name: str) -> str:
    low = folder_name.lower()
    if "experimental" in low:
        return "proton_experimental"
    if "hotfix" in low:
        return "proton_hotfix"
    m = re.search(r"proton\s+(\d+)(?:\.(\d+))?", low)
    if m:
        major = int(m.group(1))
        minor = int(m.group(2)) if m.group(2) else 0
        # Steam uses proton_9 / proton_10 / proton_8 / proton_7 for modern releases.
        if major >= 7:
            return f"proton_{major}"
        return f"proton_{major}{minor}" if minor else f"proton_{major}"
    return folder_name


def discover_proton_tools(steam_root: Path | None = None) -> list[ProtonTool]:
    """Discover GE-Proton/custom tools and official Valve Proton builds.

    Custom tools (e.g. GE-Proton) are sorted first because they ship extra
    media codecs (WMV/ASF/MF) commonly needed by Japanese visual novels.
    """
    root = (steam_root or default_steam_root()).expanduser()
    tools: list[ProtonTool] = []
    seen: set[Path] = set()

    # 1. Custom compatibility tools (Proton-GE Latest, GE-Proton, UMU-Proton, ...)
    custom_dirs = [
        root / "compatibilitytools.d",
        Path.home() / ".steam" / "root" / "compatibilitytools.d",
        Path("/usr/share/steam/compatibilitytools.d"),
    ]
    seen_custom_names: set[str] = set()
    for cdir in custom_dirs:
        if not cdir.is_dir():
            continue
        for entry in sorted(cdir.iterdir(), key=lambda p: p.name.lower(), reverse=True):
            proton_script = entry / "proton"
            if not (entry.is_dir() and proton_script.is_file()):
                continue
            resolved = entry.resolve()
            compat_name = entry.name
            display_name = entry.name
            ct_vdf = entry / "compatibilitytool.vdf"
            if ct_vdf.is_file():
                try:
                    raw_txt = ct_vdf.read_text(encoding="utf-8", errors="ignore")
                    txt = re.sub(r"//.*", "", raw_txt)
                    km = COMPAT_TOOL_KEY_RE.search(txt)
                    if km:
                        compat_name = km.group(1)
                    dm = DISPLAY_NAME_RE.search(txt)
                    if dm:
                        display_name = dm.group(1)
                except OSError:
                    pass
            # If this entry is a "Proton-GE Latest" symlink pointing at a versioned folder,
            # keep its alias identity instead of discarding it during path deduplication.
            is_latest_alias = is_proton_ge(entry.name) and (
                "latest" in entry.name.lower() or not re.search(r"\d", entry.name)
            )
            if is_latest_alias:
                dedup_key = entry.name.lower()
                if dedup_key in seen_custom_names:
                    continue
                seen_custom_names.add(dedup_key)
                if entry.is_symlink() and "latest" not in display_name.lower():
                    display_name = f"{entry.name} ({display_name})"
            else:
                if resolved in seen:
                    continue
                seen.add(resolved)
            tools.append(
                ProtonTool(
                    display_name=display_name,
                    compat_name=compat_name,
                    root_dir=resolved,
                    proton_script=proton_script.resolve(),
                    is_custom=True,
                    required_runtime_appid=_read_required_runtime(resolved),
                )
            )

    # 2. Official Valve Proton builds across all Steam library folders
    for lib in _steam_library_folders(root):
        common = lib / "steamapps" / "common"
        if not common.is_dir():
            continue
        for entry in sorted(common.iterdir(), key=lambda p: p.name.lower(), reverse=True):
            if not entry.is_dir() or not entry.name.lower().startswith("proton"):
                continue
            proton_script = entry / "proton"
            if not proton_script.is_file():
                continue
            resolved = entry.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            tools.append(
                ProtonTool(
                    display_name=entry.name,
                    compat_name=official_proton_compat_name(entry.name),
                    root_dir=resolved,
                    proton_script=proton_script.resolve(),
                    is_custom=False,
                    required_runtime_appid=_read_required_runtime(resolved),
                )
            )

    def _version_tuple(t: ProtonTool) -> tuple[int, int]:
        for text in (t.display_name, t.compat_name, t.root_dir.name):
            nums = [int(n) for n in re.findall(r"\d+", text)]
            if nums:
                return (nums[0], nums[1] if len(nums) > 1 else 0)
        return (0, 0)

    def sort_key(t: ProtonTool) -> tuple[int, int, int, str]:
        is_ge = (
            is_proton_ge(t.display_name)
            or is_proton_ge(t.compat_name)
            or is_proton_ge(t.root_dir.name)
        )
        is_latest = is_proton_ge_latest(t)
        major, minor = _version_tuple(t)
        if is_ge and major >= 11:
            ge_rank = 0
        elif is_latest and major == 0:
            ge_rank = 1
        elif is_ge:
            ge_rank = 2
        elif t.is_custom:
            ge_rank = 3
        else:
            ge_rank = 4
        ver_rank = -(major * 10000 + minor) if major > 0 else 0
        latest_tie = 0 if is_latest else 1
        return (ge_rank, ver_rank, latest_tie, t.display_name.lower())

    tools.sort(key=sort_key)
    return tools


def _runtime_entrypoint(runtime_dir: Path) -> Path | None:
    for fname in ("toolmanifest.vdf", "toolmanifest_x86_64.vdf"):
        manifest = runtime_dir / fname
        if not manifest.is_file():
            continue
        try:
            m = COMMANDLINE_RE.search(manifest.read_text(encoding="utf-8", errors="ignore"))
            if m:
                first_tok = m.group(1).strip().split()[0].lstrip("/")
                cand = runtime_dir / first_tok
                if cand.is_file():
                    return cand.resolve()
        except OSError:
            pass
    for name in ("_v2-entry-point", "run"):
        cand = runtime_dir / name
        if cand.is_file():
            return cand.resolve()
    return None


def find_steam_linux_runtime(
    steam_root: Path,
    required_appid: str | None = None,
    *,
    strict: bool = False,
) -> Path | None:
    """Locate the matching Steam Linux Runtime entrypoint (supports 2.0/3.0/4.0+ dynamically).

    Reads `appmanifest_<appid>.acf` first so any Steam Runtime version (including
    Steam Linux Runtime 4.0 / AppID 4183110 required by GE-Proton 11+) is resolved
    accurately instead of falling back to an older Python runtime like sniper.
    """
    libs = _steam_library_folders(steam_root)

    if required_appid:
        # 1. Exact resolution via Steam's appmanifest_<appid>.acf
        for lib in libs:
            acf = lib / "steamapps" / f"appmanifest_{required_appid}.acf"
            if acf.is_file():
                try:
                    m = INSTALLDIR_RE.search(acf.read_text(encoding="utf-8", errors="ignore"))
                    if m:
                        rdir = lib / "steamapps" / "common" / m.group(1)
                        ep = _runtime_entrypoint(rdir)
                        if ep is not None:
                            return ep
                except OSError:
                    pass

        # 2. Known directory names for the requested AppID
        for lib in libs:
            common = lib / "steamapps" / "common"
            for name in RUNTIME_APPID_NAMES.get(required_appid, []):
                ep = _runtime_entrypoint(common / name)
                if ep is not None:
                    return ep

        # 3. Heuristic match for 4.0/steamrt4 style folder names when AppID is unknown/4183110
        if required_appid not in ("1628350", "1391110"):
            for lib in libs:
                common = lib / "steamapps" / "common"
                if not common.is_dir():
                    continue
                for entry in sorted(common.iterdir(), key=lambda p: p.name.lower(), reverse=True):
                    low = entry.name.lower()
                    if low.startswith("steamlinuxruntime") and ("sniper" not in low and "soldier" not in low):
                        ep = _runtime_entrypoint(entry)
                        if ep is not None:
                            return ep

        if strict:
            return None

    # Generic lookup (e.g. Environment check or legacy Proton without require_tool_appid)
    for appid in ("4183110", "1628350", "1391110"):
        for lib in libs:
            common = lib / "steamapps" / "common"
            for name in RUNTIME_APPID_NAMES[appid]:
                ep = _runtime_entrypoint(common / name)
                if ep is not None:
                    return ep
    for lib in libs:
        common = lib / "steamapps" / "common"
        if not common.is_dir():
            continue
        for entry in sorted(common.iterdir(), key=lambda p: p.name.lower(), reverse=True):
            if entry.is_dir() and entry.name.lower().startswith("steamlinuxruntime"):
                ep = _runtime_entrypoint(entry)
                if ep is not None:
                    return ep
    return None


def list_steam_linux_runtimes(steam_root: Path) -> list[str]:
    """Return display names of all installed Steam Linux Runtime folders."""
    names: list[str] = []
    seen: set[Path] = set()
    for lib in _steam_library_folders(steam_root):
        common = lib / "steamapps" / "common"
        if not common.is_dir():
            continue
        for entry in sorted(common.iterdir(), key=lambda p: p.name.lower(), reverse=True):
            if entry.is_dir() and entry.name.lower().startswith("steamlinuxruntime"):
                if _runtime_entrypoint(entry) is None:
                    continue
                res = entry.resolve()
                if res not in seen:
                    seen.add(res)
                    names.append(entry.name)
    return names


WINE_CONSOLE_TARGETS = {
    "wineboot.exe", "wineboot", "conhost.exe", "conhost",
    "cmd.exe", "cmd", "wineconsole.exe", "wineconsole",
    "regedit.exe", "regedit", "reg.exe", "reg",
}
WINE_CENTER_TARGETS = {"winecfg.exe", "winecfg"}

_KWIN_SCRIPT_NAME = "galgame_manager_manage_wine"
_KWIN_LOCK = threading.Lock()
_KWIN_REFCOUNT = 0
_KWIN_SCRIPT_PATH: Path | None = None

_KWIN_MANAGE_WINE_JS = r"""
(function () {
    function isWineConsole(w) {
        if (!w || w.specialWindow) return false;
        var cap = String(w.caption || "").toLowerCase();
        var cls = String(w.resourceClass || "").toLowerCase();
        var res = String(w.resourceName || "").toLowerCase();
        if (cls.indexOf("conhost") !== -1 || res.indexOf("conhost") !== -1) return true;
        if (cls.indexOf("wineconsole") !== -1 || res.indexOf("wineconsole") !== -1) return true;
        if (cap.indexOf("wineboot.exe") !== -1 || cap.indexOf("conhost.exe") !== -1) return true;
        if (cap.indexOf("cmd.exe") !== -1 || cap.indexOf("regedit.exe") !== -1) return true;
        if (cap.indexOf("c:\\windows\\system32\\") !== -1) return true;
        return false;
    }
    function isWineCfg(w) {
        if (!w || w.specialWindow) return false;
        var cap = String(w.caption || "").toLowerCase();
        var cls = String(w.resourceClass || "").toLowerCase();
        var res = String(w.resourceName || "").toLowerCase();
        if (cls.indexOf("winecfg") !== -1 || res.indexOf("winecfg") !== -1) return true;
        if (cap.indexOf("wine configuration") !== -1) return true;
        if (cap.indexOf("wine \u8a2d\u5b9a") !== -1 || cap.indexOf("wine \u914d\u7f6e") !== -1) return true;
        return false;
    }
    function isWineDialog(w) {
        if (!w || w.specialWindow || w.fullScreen) return false;
        if (isWineCfg(w)) return true;
        var cls = String(w.resourceClass || "").toLowerCase();
        var res = String(w.resourceName || "").toLowerCase();
        if (cls.indexOf(".exe") !== -1 || res.indexOf(".exe") !== -1) return true;
        if (cls.indexOf("wine") !== -1 || res.indexOf("wine") !== -1) return true;
        return false;
    }
    function getArea(w) {
        try {
            if (w.output && w.output.geometry && w.output.geometry.width > 0) {
                return w.output.geometry;
            }
        } catch (e) {}
        try {
            return workspace.clientArea(KWin.MaximizeArea, w);
        } catch (e) {}
        try {
            return workspace.clientArea(KWin.MaximizeArea, workspace.activeScreen, workspace.currentDesktop);
        } catch (e) {}
        return null;
    }
    function centerWindow(w) {
        try {
            if (!w || w.moveable === false || w.fullScreen) return false;
            var g = w.frameGeometry || w.geometry;
            if (!g || g.width <= 10 || g.height <= 10) return false;
            var area = getArea(w);
            if (!area || area.width <= 0 || area.height <= 0) return false;
            if (g.width >= area.width - 4 && g.height >= area.height - 4) return false;
            var nx = Math.round(area.x + (area.width - g.width) / 2);
            var ny = Math.round(area.y + (area.height - g.height) / 2);
            if (Math.abs(g.x - nx) <= 2 && Math.abs(g.y - ny) <= 2) return true;
            var rect = { x: nx, y: ny, width: g.width, height: g.height };
            if (w.frameGeometry !== undefined) {
                w.frameGeometry = rect;
            } else {
                w.geometry = rect;
            }
            return true;
        } catch (e) {
            return false;
        }
    }
    function hideWindow(w) {
        try {
            if (!w) return;
            if (w.skipTaskbar !== undefined) w.skipTaskbar = true;
            if (w.skipPager !== undefined) w.skipPager = true;
            if (w.skipSwitcher !== undefined) w.skipSwitcher = true;
            if (w.keepBelow !== undefined) w.keepBelow = true;
            if (w.opacity !== undefined) w.opacity = 0;
            if (w.minimized !== undefined) w.minimized = true;
        } catch (e) {}
    }
    function watchWindow(w) {
        if (isWineConsole(w)) {
            hideWindow(w);
            var hTries = 0;
            var hSig = w.minimizedChanged || w.frameGeometryChanged;
            if (hSig && hSig.connect) {
                var hHandler = function () {
                    hTries += 1;
                    if (hTries > 6) {
                        try { hSig.disconnect(hHandler); } catch (e) {}
                        return;
                    }
                    if (!w.minimized || (w.opacity !== undefined && w.opacity > 0)) {
                        hideWindow(w);
                    }
                };
                try { hSig.connect(hHandler); } catch (e) {}
            }
            return;
        }
        if (isWineDialog(w)) {
            centerWindow(w);
            var cTries = 0;
            var cSig = w.frameGeometryChanged || w.clientFinishUserMovedResized;
            if (cSig && cSig.connect) {
                var cHandler = function () {
                    cTries += 1;
                    if (cTries > 4) {
                        try { cSig.disconnect(cHandler); } catch (e) {}
                        return;
                    }
                    var g = w.frameGeometry || w.geometry;
                    var area = getArea(w);
                    if (g && area && g.x <= area.x + 12 && g.y <= area.y + 12) {
                        centerWindow(w);
                    }
                };
                try { cSig.connect(cHandler); } catch (e) {}
            }
        }
    }
    try {
        var existing = workspace.stackingOrder || (workspace.clientList ? workspace.clientList() : []);
        for (var i = 0; i < existing.length; i++) {
            watchWindow(existing[i]);
        }
    } catch (e) {}
    if (workspace.windowAdded && workspace.windowAdded.connect) {
        workspace.windowAdded.connect(watchWindow);
    } else if (workspace.clientAdded && workspace.clientAdded.connect) {
        workspace.clientAdded.connect(watchWindow);
    }
})();
"""


def _find_qdbus() -> str | None:
    found = find_binary(("qdbus6", "qdbus-qt6", "qdbus", "qdbus-qt5"))
    return str(found) if found else None


def _kwin_unload(qdbus: str | None) -> None:
    try:
        if qdbus:
            subprocess.run(
                [qdbus, "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.unloadScript", _KWIN_SCRIPT_NAME],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1.0,
            )
        elif shutil.which("busctl"):
            subprocess.run(
                ["busctl", "--user", "call", "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting", "unloadScript", "s", _KWIN_SCRIPT_NAME],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1.0,
            )
    except (OSError, subprocess.TimeoutExpired):
        pass


@contextmanager
def kde_center_wine_windows() -> Iterator[None]:
    """Temporarily load a KWin script on KDE Plasma to hide Wine console windows and center Wine dialogs."""
    global _KWIN_REFCOUNT, _KWIN_SCRIPT_PATH
    if not sys.platform.startswith("linux") or not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
        yield
        return

    qdbus = _find_qdbus()
    busctl = shutil.which("busctl") if qdbus is None else None
    if qdbus is None and busctl is None:
        yield
        return

    loaded_here = False
    with _KWIN_LOCK:
        _KWIN_REFCOUNT += 1
        if _KWIN_REFCOUNT == 1:
            try:
                _kwin_unload(qdbus)
                fd, tmp_name = tempfile.mkstemp(prefix="kwin_manage_wine_", suffix=".js")
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(_KWIN_MANAGE_WINE_JS)
                _KWIN_SCRIPT_PATH = Path(tmp_name)
                if qdbus:
                    res = subprocess.run(
                        [qdbus, "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.loadScript", tmp_name, _KWIN_SCRIPT_NAME],
                        capture_output=True,
                        text=True,
                        timeout=1.0,
                    )
                    if res.returncode == 0:
                        sid = res.stdout.strip()
                        if sid.isdigit():
                            subprocess.run(
                                [qdbus, "org.kde.KWin", f"/Scripting/Script{sid}", "org.kde.kwin.Script.run"],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=1.0,
                            )
                        else:
                            subprocess.run(
                                [qdbus, "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.start"],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=1.0,
                            )
                        loaded_here = True
                elif busctl:
                    res = subprocess.run(
                        [busctl, "--user", "call", "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting", "loadScript", "ss", tmp_name, _KWIN_SCRIPT_NAME],
                        capture_output=True,
                        text=True,
                        timeout=1.0,
                    )
                    if res.returncode == 0:
                        subprocess.run(
                            [busctl, "--user", "call", "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting", "start"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=1.0,
                        )
                        loaded_here = True
            except (OSError, subprocess.TimeoutExpired):
                loaded_here = False
            if not loaded_here and _KWIN_SCRIPT_PATH is not None:
                _KWIN_SCRIPT_PATH.unlink(missing_ok=True)
                _KWIN_SCRIPT_PATH = None
    try:
        yield
    finally:
        with _KWIN_LOCK:
            _KWIN_REFCOUNT = max(0, _KWIN_REFCOUNT - 1)
            if _KWIN_REFCOUNT == 0:
                if _KWIN_SCRIPT_PATH is not None:
                    _kwin_unload(qdbus)
                    _KWIN_SCRIPT_PATH.unlink(missing_ok=True)
                    _KWIN_SCRIPT_PATH = None


class ProtonRunner:
    """Launches Windows executables inside a Proton prefix using Steam Runtime or umu-run."""

    def __init__(
        self,
        *,
        steam_root: Path | None = None,
        extra_bin_dirs: list[Path] | None = None,
        backend: RunnerBackend = RunnerBackend.AUTO,
        log: LogCallback | None = None,
    ) -> None:
        self.steam_root = (steam_root or default_steam_root()).expanduser()
        self.extra_bin_dirs = extra_bin_dirs or []
        self.backend = backend
        self.log = log or (lambda _m: None)

    def resolve_backend(self, proton: ProtonTool) -> tuple[RunnerBackend, Path | None]:
        """Choose concrete runner backend and its wrapper binary."""
        umu = find_binary("umu-run", self.extra_bin_dirs)
        req = proton.required_runtime_appid
        # Use strict runtime matching when Proton declares a required AppID so
        # GE-Proton 11+ (runtime 4.0) is never launched inside sniper (Python 3.9).
        runtime = find_steam_linux_runtime(self.steam_root, req, strict=bool(req))

        if self.backend == RunnerBackend.UMU:
            if umu is None:
                raise RuntimeError(tr("err_no_umu"))
            return RunnerBackend.UMU, umu
        if self.backend == RunnerBackend.STEAM_PROTON:
            if req and runtime is None:
                raise RuntimeError(tr("err_missing_runtime", proton=proton.display_name, appid=req))
            return RunnerBackend.STEAM_PROTON, runtime

        if runtime is not None:
            return RunnerBackend.STEAM_PROTON, runtime
        if req:
            # Prefer umu-run only if the exact Steam runtime is missing; otherwise raise clearly.
            if umu is not None:
                return RunnerBackend.UMU, umu
            raise RuntimeError(tr("err_missing_runtime", proton=proton.display_name, appid=req))
        if umu is not None:
            return RunnerBackend.UMU, umu
        return RunnerBackend.STEAM_PROTON, None

    def build_command(
        self,
        proton: ProtonTool,
        compat_dir: Path,
        args: list[str],
        *,
        verb: str = "waitforexitandrun",
        mounts: list[Path] | None = None,
        japanese_locale: bool = True,
        use_wined3d: bool = False,
        installer_mode: bool = False,
        extra_env: dict[str, str] | None = None,
        appid: str = "0",
    ) -> tuple[list[str], dict[str, str]]:
        """Build `(argv, env)` for executing `args` inside `compat_dir`."""
        compat_dir = compat_dir.expanduser().resolve()
        compat_dir.mkdir(parents=True, exist_ok=True)
        chosen, wrapper = self.resolve_backend(proton)

        env = sanitized_env()
        env["STEAM_COMPAT_DATA_PATH"] = str(compat_dir)
        env["STEAM_COMPAT_CLIENT_INSTALL_PATH"] = str(self.steam_root)
        env["STEAM_COMPAT_APP_ID"] = appid
        env["SteamAppId"] = appid
        env["SteamGameId"] = appid
        env["PROTON_VERB"] = verb
        # Disable Wine/DXVK/VKD3D debug spam & overlays so pipe I/O never stalls installers.
        env.setdefault("WINEDEBUG", "-all")
        env.setdefault("DXVK_LOG_LEVEL", "none")
        env.setdefault("VKD3D_DEBUG", "none")
        env.setdefault("PROTON_LOG", "0")
        env.setdefault("MANGOHUD", "0")
        env.setdefault("ENABLE_VKBASALT", "0")
        if os.path.exists("/dev/ntsync"):
            env.setdefault("PROTON_USE_NTSYNC", "1")
        if appid == "0":
            env.setdefault("DXVK_STATE_CACHE", "0")
        if installer_mode:
            # Skip desktop menu rebuilding, Mono/Gecko probes, NVAPI, ProtonFixes, and
            # Steamworks client bridge during Windows installer / regedit / wineboot execution.
            env.setdefault("PROTON_ENABLE_NVAPI", "0")
            env.setdefault("PROTON_DISABLE_LSTEAMCLIENT", "1")
            env.setdefault("PROTONFIXES_DISABLE", "1")
            # On Wayland HiDPI desktops (e.g. SteamOS KDE Plasma), prefer Wine's native
            # Wayland driver so installers render crisp native pixels instead of blurry
            # XWayland bilinear upscaling.
            if env.get("WAYLAND_DISPLAY"):
                env.setdefault("PROTON_ENABLE_WAYLAND", "1")
            env["WINEDLLOVERRIDES"] = _merge_dll_overrides(
                env.get("WINEDLLOVERRIDES", ""),
                INSTALLER_DLL_OVERRIDES,
            )

        if japanese_locale:
            env["HOST_LC_ALL"] = "ja_JP.UTF-8"
            env["LANG"] = "ja_JP.UTF-8"
        if use_wined3d:
            env["PROTON_USE_WINED3D"] = "1"
        if mounts:
            existing = [p for p in env.get("STEAM_COMPAT_MOUNTS", "").split(":") if p]
            for m in mounts:
                ms = str(m)
                if ms not in existing:
                    existing.append(ms)
            env["STEAM_COMPAT_MOUNTS"] = ":".join(existing)
        if extra_env:
            env.update(extra_env)

        if chosen == RunnerBackend.UMU and wrapper is not None:
            env["WINEPREFIX"] = str(compat_dir)
            env["PROTONPATH"] = str(proton.root_dir)
            env.setdefault("GAMEID", "0")
            cmd = [str(wrapper), *args]
            return cmd, env

        if wrapper is not None:
            if wrapper.name == "_v2-entry-point":
                cmd = [
                    str(wrapper),
                    f"--verb={verb}",
                    "--",
                    str(proton.proton_script),
                    verb,
                    *args,
                ]
            else:
                cmd = [str(wrapper), "--", str(proton.proton_script), verb, *args]
            return cmd, env

        cmd = [str(proton.proton_script), verb, *args]
        return cmd, env

    def spawn(
        self,
        proton: ProtonTool,
        compat_dir: Path,
        args: list[str],
        *,
        verb: str = "waitforexitandrun",
        mounts: list[Path] | None = None,
        japanese_locale: bool = True,
        use_wined3d: bool = False,
        installer_mode: bool = False,
        extra_env: dict[str, str] | None = None,
        cwd: Path | None = None,
        appid: str = "0",
        start_new_session: bool = False,
    ) -> subprocess.Popen[str]:
        cmd, env = self.build_command(
            proton,
            compat_dir,
            args,
            verb=verb,
            mounts=mounts,
            japanese_locale=japanese_locale,
            use_wined3d=use_wined3d,
            installer_mode=installer_mode,
            extra_env=extra_env,
            appid=appid,
        )
        self.log(tr("log_exec", cmd=" ".join(cmd)))
        return subprocess.Popen(
            cmd,
            env=env,
            cwd=str(cwd) if cwd and cwd.is_dir() else None,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            start_new_session=start_new_session,
        )

    def run_sync(
        self,
        proton: ProtonTool,
        compat_dir: Path,
        args: list[str],
        *,
        verb: str = "waitforexitandrun",
        mounts: list[Path] | None = None,
        japanese_locale: bool = True,
        installer_mode: bool = False,
        cwd: Path | None = None,
        appid: str = "0",
    ) -> subprocess.CompletedProcess[str]:
        cmd, env = self.build_command(
            proton,
            compat_dir,
            args,
            verb=verb,
            mounts=mounts,
            japanese_locale=japanese_locale,
            installer_mode=installer_mode,
            appid=appid,
        )
        self.log(tr("log_exec", cmd=" ".join(cmd)))
        first_arg = Path(args[0].replace("\\", "/")).name.lower() if args else ""
        if first_arg in WINE_CONSOLE_TARGETS or first_arg in WINE_CENTER_TARGETS:
            with kde_center_wine_windows():
                return subprocess.run(
                    cmd,
                    env=env,
                    cwd=str(cwd) if cwd and cwd.is_dir() else None,
                    stdin=subprocess.DEVNULL if first_arg in WINE_CONSOLE_TARGETS else None,
                    capture_output=True,
                    text=True,
                    errors="replace",
                )
        return subprocess.run(
            cmd,
            env=env,
            cwd=str(cwd) if cwd and cwd.is_dir() else None,
            capture_output=True,
            text=True,
            errors="replace",
        )

    def wait_wineserver(
        self,
        proton: ProtonTool,
        pfx: Path,
        *,
        compat_dir: Path | None = None,
        kill: bool = False,
        timeout: float = 8.0,
    ) -> None:
        """Wait for wineserver (inside Steam Linux Runtime when available) to flush registry hives."""
        ws: Path | None = None
        for sub in ("files/bin/wineserver", "dist/bin/wineserver"):
            cand = proton.root_dir / sub
            if cand.is_file():
                ws = cand
                break
        if ws is None:
            return

        flag = "-k" if kill else "-w"
        env = sanitized_env()
        env["WINEPREFIX"] = str(pfx)
        if compat_dir is not None:
            env["STEAM_COMPAT_DATA_PATH"] = str(compat_dir.expanduser().resolve())
        env["STEAM_COMPAT_CLIENT_INSTALL_PATH"] = str(self.steam_root)

        try:
            _, wrapper = self.resolve_backend(proton)
        except RuntimeError:
            wrapper = None
        cmds: list[list[str]] = []
        if wrapper is not None and wrapper.name in ("_v2-entry-point", "run"):
            if wrapper.name == "_v2-entry-point":
                cmds.append([str(wrapper), "--verb=runinprefix", "--", str(ws), flag])
            else:
                cmds.append([str(wrapper), "--", str(ws), flag])
        cmds.append([str(ws), flag])

        for cmd in cmds:
            try:
                res = subprocess.run(cmd, env=env, timeout=timeout, capture_output=True)
                if res.returncode == 0:
                    break
            except (OSError, subprocess.TimeoutExpired):
                continue

        # Brief settle so newly flushed user.reg / system.reg sizes stabilize on disk.
        if not kill and pfx.is_dir():
            hives = [pfx / "user.reg", pfx / "system.reg"]
            prev = tuple((h.stat().st_size, h.stat().st_mtime_ns) if h.is_file() else (0, 0) for h in hives)
            deadline = time.monotonic() + 0.25
            while time.monotonic() < deadline:
                time.sleep(0.05)
                cur = tuple((h.stat().st_size, h.stat().st_mtime_ns) if h.is_file() else (0, 0) for h in hives)
                if cur == prev and cur[1][0] > 0:
                    break
                prev = cur

    def run_winetricks(
        self,
        proton: ProtonTool,
        pfx: Path,
        verbs: list[str],
        *,
        compat_dir: Path | None = None,
        on_process: Callable[[subprocess.Popen[str]], None] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        wt = ensure_winetricks(self.extra_bin_dirs)
        if wt is None:
            raise RuntimeError(tr("err_no_winetricks"))
        shim_dir = (self.extra_bin_dirs[0] if self.extra_bin_dirs else None) or (data_dir() / "bin")
        ensure_cabextract_shim(shim_dir)

        pfx = pfx.expanduser().resolve()
        compat = (compat_dir or (pfx.parent if pfx.name == "pfx" else pfx)).expanduser().resolve()
        if not (pfx / "system.reg").is_file():
            self.run_sync(
                proton,
                compat,
                ["wineboot.exe", "-u"],
                japanese_locale=False,
            )
            self.wait_wineserver(proton, pfx, compat_dir=compat, timeout=8.0)

        wine_bin = proton.root_dir / "files" / "bin" / "wine"
        wineserver_bin = proton.root_dir / "files" / "bin" / "wineserver"
        if not wine_bin.is_file():
            wine_bin = proton.root_dir / "dist" / "bin" / "wine"
            wineserver_bin = proton.root_dir / "dist" / "bin" / "wineserver"
        env = sanitized_env()
        env["WINEPREFIX"] = str(pfx)
        env["WINETRICKS_GUI"] = "none"
        env["WINEDLLOVERRIDES"] = "mscoree,mshtml="
        env.setdefault("WINEDEBUG", "-all")
        extra_paths = [str(shim_dir)]
        if wine_bin.is_file():
            env["WINE"] = str(wine_bin)
            extra_paths.append(str(wine_bin.parent))
        if wineserver_bin.is_file():
            env["WINESERVER"] = str(wineserver_bin)
        env["PATH"] = ":".join(extra_paths) + ":" + env.get("PATH", "")

        cmd = [str(wt), "-q", *verbs]
        self.log(tr("log_exec", cmd=" ".join(cmd)))
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            start_new_session=True,
        )
        if on_process is not None:
            on_process(proc)
        lines: list[str] = []
        if proc.stdout is not None:
            try:
                for line in proc.stdout:
                    text = line.rstrip("\r\n")
                    if text:
                        lines.append(text)
                        self.log(text)
            except (ValueError, OSError):
                pass
            finally:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
        rc = proc.wait()
        self.wait_wineserver(proton, pfx, compat_dir=compat, timeout=6.0)
        return subprocess.CompletedProcess(cmd, rc, "\n".join(lines), "")


_CABEXTRACT_SHIM_SCRIPT = r'''#!/usr/bin/env python3
"""Lightweight cabextract-compatible shim backed by 7z (for SteamOS without cabextract)."""

from __future__ import annotations

import fnmatch
import os
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path


def _find_7z() -> str | None:
    here = Path(__file__).resolve().parent
    for name in ("7zz", "7z", "7za"):
        local = here / name
        if local.is_file() and os.access(local, os.X_OK):
            return str(local)
    for name in ("7zz", "7z", "7za"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _parse_7z_slt(output: str) -> list[tuple[str, bool]]:
    entries: list[tuple[str, bool]] = []
    started = False
    cur_path: str | None = None
    cur_is_dir = False
    for line in output.splitlines():
        if line.startswith("----------"):
            started = True
            continue
        if not started:
            continue
        if not line.strip():
            if cur_path is not None:
                entries.append((cur_path, cur_is_dir))
                cur_path = None
                cur_is_dir = False
            continue
        if line.startswith("Path = "):
            cur_path = line[7:]
        elif line.startswith("Folder = "):
            cur_is_dir = line[9:].strip() == "+"
        elif line.startswith("Attributes = ") and "D" in line[13:]:
            cur_is_dir = True
    if cur_path is not None:
        entries.append((cur_path, cur_is_dir))
    return entries


def _list_7z(sevenzip: str, archive: Path, *, force_cab: bool) -> list[tuple[str, bool]] | None:
    cmd = [sevenzip, "l", "-slt"]
    if force_cab:
        cmd.append("-tcab")
    cmd.append(str(archive))
    res = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    if res.returncode != 0:
        return None
    return _parse_7z_slt(res.stdout)


def _match_filters(rel_path: str, filters: list[str]) -> bool:
    if not filters:
        return True
    norm = rel_path.replace("\\", "/").lstrip("/")
    norm_low = norm.lower()
    base_low = norm_low.rsplit("/", 1)[-1]
    for pat in filters:
        p = pat.replace("\\", "/").lower()
        if fnmatch.fnmatchcase(norm_low, p):
            return True
        if "/" not in p and fnmatch.fnmatchcase(base_low, p):
            return True
    return False


def _scan_embedded_cabs(archive: Path) -> list[tuple[int, int]]:
    """Find all valid embedded MSCF CAB offsets & sizes inside an SFX executable."""
    found: list[tuple[int, int]] = []
    sig = b"MSCF\x00\x00\x00\x00"
    try:
        file_size = archive.stat().st_size
    except OSError:
        return found
    chunk_size = 4 * 1024 * 1024
    overlap = 64
    with archive.open("rb") as fh:
        pos = 0
        while pos < file_size:
            fh.seek(pos)
            buf = fh.read(chunk_size + overlap)
            if not buf:
                break
            idx = 0
            while True:
                hit = buf.find(sig, idx)
                if hit == -1:
                    break
                abs_off = pos + hit
                if hit + 36 <= len(buf):
                    cb_cab, res2, coff_files, res3, ver_min, ver_maj, c_folders, c_files = (
                        struct.unpack_from("<IIIIBBHH", buf, hit + 8)
                    )
                    if (
                        res2 == 0
                        and res3 == 0
                        and ver_maj == 1
                        and ver_min == 3
                        and 36 < cb_cab <= file_size - abs_off
                        and 36 <= coff_files < cb_cab
                        and c_folders >= 1
                        and c_files >= 1
                    ):
                        if not found or abs_off >= found[-1][0] + found[-1][1]:
                            found.append((abs_off, cb_cab))
                idx = hit + 4
            pos += chunk_size
    return found


def _extract_from_cab(
    sevenzip: str,
    cab_file: Path,
    dest_dir: Path,
    *,
    filters: list[str],
    lowercase: bool,
    quiet: bool,
    list_only: bool,
    to_stdout: bool,
    force_cab: bool,
) -> tuple[bool, int]:
    entries = _list_7z(sevenzip, cab_file, force_cab=force_cab)
    if entries is None:
        return False, 0
    matched = [path for path, is_dir in entries if not is_dir and _match_filters(path, filters)]
    if not matched:
        return True, 0
    if list_only:
        for m in matched:
            sys.stdout.write(m + "\n")
        return True, len(matched)

    with tempfile.TemporaryDirectory(prefix="cabshim_") as td:
        tmp = Path(td)
        if to_stdout:
            cmd = [sevenzip, "x", "-y", "-so"]
            if force_cab:
                cmd.append("-tcab")
            cmd.extend([str(cab_file), *matched])
            res = subprocess.run(cmd, stdout=sys.stdout.buffer, stderr=subprocess.DEVNULL)
            return res.returncode == 0, len(matched) if res.returncode == 0 else 0

        list_file = tmp / "_members.txt"
        list_file.write_text("\n".join(matched) + "\n", encoding="utf-8")
        out_stage = tmp / "out"
        out_stage.mkdir()
        cmd = [sevenzip, "x", "-y"]
        if force_cab:
            cmd.append("-tcab")
        cmd.extend([f"-o{out_stage}", str(cab_file), f"@{list_file}"])
        res = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
        if res.returncode != 0:
            return False, 0

        dest_dir.mkdir(parents=True, exist_ok=True)
        extracted = 0
        for root, _dirs, files in os.walk(out_stage):
            rpath = Path(root)
            for fn in files:
                src_f = rpath / fn
                rel = src_f.relative_to(out_stage)
                parts = [p.lower() for p in rel.parts] if lowercase else list(rel.parts)
                dst_f = dest_dir.joinpath(*parts)
                dst_f.parent.mkdir(parents=True, exist_ok=True)
                # Always unlink existing symlinks or read-only Proton DLL stubs before writing,
                # otherwise cross-device shutil.move (tmpfs -> ext4) opens the symlink target!
                if dst_f.is_symlink() or dst_f.exists():
                    try:
                        dst_f.unlink()
                    except OSError:
                        try:
                            os.chmod(dst_f, 0o644)
                            dst_f.unlink()
                        except OSError:
                            pass
                shutil.move(str(src_f), str(dst_f))
                try:
                    os.chmod(dst_f, (dst_f.stat().st_mode & 0o777) | 0o644)
                except OSError:
                    pass
                if not quiet:
                    sys.stdout.write(f"  extracting {dst_f}\n")
                extracted += 1
        return True, extracted


def main(argv: list[str]) -> int:
    sevenzip = _find_7z()
    if sevenzip is None:
        sys.stderr.write("cabextract shim: 7z not found\n")
        return 1

    dest_dir = Path(".")
    filters: list[str] = []
    lowercase = False
    quiet = False
    list_only = False
    to_stdout = False
    test_only = False
    archives: list[str] = []

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            archives.extend(argv[i + 1 :])
            break
        if arg.startswith("--"):
            if arg == "--quiet":
                quiet = True
            elif arg == "--lowercase":
                lowercase = True
            elif arg == "--list":
                list_only = True
            elif arg == "--pipe":
                to_stdout = True
            elif arg == "--test":
                test_only = True
            elif arg == "--directory" and i + 1 < len(argv):
                i += 1
                dest_dir = Path(argv[i])
            elif arg.startswith("--directory="):
                dest_dir = Path(arg.split("=", 1)[1])
            elif arg == "--filter" and i + 1 < len(argv):
                i += 1
                filters.append(argv[i])
            elif arg.startswith("--filter="):
                filters.append(arg.split("=", 1)[1])
            elif arg == "--version":
                sys.stdout.write("cabextract version 1.11 (7z shim)\n")
                return 0
            i += 1
            continue
        if arg.startswith("-") and len(arg) > 1:
            j = 1
            while j < len(arg):
                ch = arg[j]
                if ch == "q":
                    quiet = True
                elif ch == "L":
                    lowercase = True
                elif ch == "l":
                    list_only = True
                elif ch == "p":
                    to_stdout = True
                elif ch == "t":
                    test_only = True
                elif ch == "d":
                    rest = arg[j + 1 :]
                    if rest:
                        dest_dir = Path(rest)
                    elif i + 1 < len(argv):
                        i += 1
                        dest_dir = Path(argv[i])
                    break
                elif ch == "F":
                    rest = arg[j + 1 :]
                    if rest:
                        filters.append(rest)
                    elif i + 1 < len(argv):
                        i += 1
                        filters.append(argv[i])
                    break
                elif ch in ("s", "f"):
                    pass
                elif ch == "e":
                    if j + 1 >= len(arg) and i + 1 < len(argv):
                        i += 1
                    break
                elif ch == "v":
                    sys.stdout.write("cabextract version 1.11 (7z shim)\n")
                    return 0
                j += 1
            i += 1
            continue
        archives.append(arg)
        i += 1

    if not archives:
        return 0

    for raw_arc in archives:
        arc = Path(raw_arc)
        if not arc.is_file():
            sys.stderr.write(f"{raw_arc}: No such file or directory\n")
            return 1
        if test_only:
            res = subprocess.run([sevenzip, "t", "-tcab", str(arc)], capture_output=True)
            if res.returncode != 0:
                res = subprocess.run([sevenzip, "t", str(arc)], capture_output=True)
            if res.returncode != 0:
                return 1
            continue

        # 1. Try direct CAB extraction first (works for .cab and single-CAB SFX .exe)
        ok, count = _extract_from_cab(
            sevenzip,
            arc,
            dest_dir,
            filters=filters,
            lowercase=lowercase,
            quiet=quiet,
            list_only=list_only,
            to_stdout=to_stdout,
            force_cab=True,
        )
        if ok and (count > 0 or not filters):
            continue

        # 2. For multi-CAB SFX executables (e.g. Win7 SP1, WMP11), scan all embedded MSCF CABs
        embedded = _scan_embedded_cabs(arc)
        total_found = count
        if embedded:
            with tempfile.TemporaryDirectory(prefix="cabslice_") as td:
                for idx, (off, size) in enumerate(embedded):
                    slice_p = Path(td) / f"part_{idx}.cab"
                    with arc.open("rb") as fsrc, slice_p.open("wb") as fdst:
                        fsrc.seek(off)
                        rem = size
                        while rem > 0:
                            chunk = fsrc.read(min(4 * 1024 * 1024, rem))
                            if not chunk:
                                break
                            fdst.write(chunk)
                            rem -= len(chunk)
                    ok2, c2 = _extract_from_cab(
                        sevenzip,
                        slice_p,
                        dest_dir,
                        filters=filters,
                        lowercase=lowercase,
                        quiet=quiet,
                        list_only=list_only,
                        to_stdout=to_stdout,
                        force_cab=True,
                    )
                    if ok2:
                        total_found += c2
                        has_wildcard = any(any(ch in f for ch in "*?[") for f in filters)
                        if len(filters) == 1 and not has_wildcard and total_found > 0:
                            break
            if total_found > 0:
                continue

        # 3. Fallback: non-CAB archive (e.g. 7z/ZIP SFX)
        ok3, _c3 = _extract_from_cab(
            sevenzip,
            arc,
            dest_dir,
            filters=filters,
            lowercase=lowercase,
            quiet=quiet,
            list_only=list_only,
            to_stdout=to_stdout,
            force_cab=False,
        )
        if not ok3 and not ok:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
'''

_WINETRICKS_DOWNLOAD_URLS = (
    "https://raw.githubusercontent.com/Winetricks/winetricks/master/src/winetricks",
    "https://ghfast.top/https://raw.githubusercontent.com/Winetricks/winetricks/master/src/winetricks",
)


def ensure_cabextract_shim(bin_dir: Path | None = None) -> Path | None:
    """Ensure `cabextract` is available (using a 7z-backed Python shim when missing on SteamOS)."""
    existing = shutil.which("cabextract")
    if existing:
        return Path(existing)
    target_dir = bin_dir or (data_dir() / "bin")
    if find_sevenzip([target_dir]) is None:
        return None
    target_dir.mkdir(parents=True, exist_ok=True)
    shim = target_dir / "cabextract"
    try:
        if not shim.is_file() or shim.read_text(encoding="utf-8", errors="ignore") != _CABEXTRACT_SHIM_SCRIPT:
            atomic_write_bytes(shim, _CABEXTRACT_SHIM_SCRIPT.encode("utf-8"))
        shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return shim
    except OSError:
        return None


def ensure_winetricks(extra_bin_dirs: list[Path] | None = None) -> Path | None:
    """Return existing `winetricks` binary or auto-download the official script into `data_dir()/bin`."""
    search_dirs = [*(extra_bin_dirs or []), data_dir() / "bin"]
    wt = find_binary("winetricks", search_dirs)
    if wt is not None:
        return wt
    target_dir = (extra_bin_dirs[0] if extra_bin_dirs else None) or (data_dir() / "bin")
    target_dir.mkdir(parents=True, exist_ok=True)
    dst = target_dir / "winetricks"
    for url in _WINETRICKS_DOWNLOAD_URLS:
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": f"Galgame_Manager/{__version__}"}
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = resp.read()
            if data.startswith(b"#!") and len(data) > 50_000:
                atomic_write_bytes(dst, data)
                dst.chmod(dst.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                return dst
        except Exception as exc:
            close_http_error(exc)
            continue
    return None


