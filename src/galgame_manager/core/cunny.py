"""Standalone desktop-mode CuNNy v0.0.7 upscaling integration and settings persistence."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..config import data_dir
from ..cunny_bin import cunny_resolve
from ..i18n import settings_path
from .utils import load_json_dict, update_json_setting

if TYPE_CHECKING:
    from .models import ManagedGame

SHADER_OFF = ""
SHADER_DEFAULT = "4x16-NVL"

NESTED_RES_AUTO = "auto"
NESTED_RES_DEFAULT = "720P"
NESTED_RES_OPTIONS: tuple[str, ...] = ("720P", "1080P", "1440P", "auto")
_NESTED_RES_DIMS: dict[str, tuple[int, int]] = {
    "720P": (1280, 720),
    "1080P": (1920, 1080),
    "1440P": (2560, 1440),
}
PER_GAME_RES_GLOBAL = "global"
PER_GAME_RES_OPTIONS: tuple[str, ...] = ("global", "720P", "1080P", "1440P")

FPS_LIMIT_OPTIONS: tuple[str, ...] = ("30", "60", "90", "120", "")
PER_GAME_FPS_GLOBAL = "global"
PER_GAME_FPS_UNLIMITED = "0"

WINED3D_AUTO = "auto"
WINED3D_ON = "on"
WINED3D_OFF = "off"


def normalize_shader_setting(raw: str | None) -> str:
    """Normalize a global shader setting (`""` for off, `Fast-NVL`, `4x16-NVL`, or `8x32-NVL`)."""
    key = (raw or "").strip().lower()
    if not key or key in ("off", "none", "disabled", "0"):
        return SHADER_OFF
    if key in ("8x32-nvl", "8x32", "cunny-8x32-nvl"):
        return "8x32-NVL"
    if key in ("fast-nvl", "fast", "cunny-fast-nvl"):
        return "Fast-NVL"
    if key in ("4x16-nvl", "4x16", "cunny-4x16-nvl"):
        return "4x16-NVL"
    return SHADER_OFF


def _parse_res_preset(key: str) -> str | None:
    if key in ("1440p", "2560x1440"):
        return "1440P"
    if key in ("1080p", "1920x1080"):
        return "1080P"
    if key in ("720p", "1280x720"):
        return "720P"
    return None


def normalize_nested_res(raw: str | None) -> str:
    """Normalize global nested upscaling resolution (`720P`, `1080P`, `1440P`, `auto`)."""
    key = (raw or "").strip().lower()
    if not key:
        return NESTED_RES_DEFAULT
    if key in ("auto", "uncapped", "off", "none", "0", "native"):
        return NESTED_RES_AUTO
    return _parse_res_preset(key) or NESTED_RES_DEFAULT


def normalize_per_game_res(raw: str | None) -> str:
    """Normalize per-game resolution override (`global`, `720P`, `1080P`, `1440P`)."""
    key = (raw or "").strip().lower()
    if not key or key in ("global", "auto", "uncapped", "off", "none", "0", "native"):
        return PER_GAME_RES_GLOBAL
    return _parse_res_preset(key) or PER_GAME_RES_GLOBAL


def normalize_fps_limit(raw: str | None) -> str:
    """Normalize global FPS limit (`""` for unlimited, or `30`/`60`/`90`/`120`)."""
    val = (raw or "").strip()
    if val in ("", "0"):
        return ""
    if val in ("30", "60", "90", "120"):
        return val
    return "60"


def normalize_per_game_fps(raw: str | None) -> str:
    """Normalize a per-game FPS override (`global`, `0` for unlimited, or `30`/`60`/`90`/`120`)."""
    val = (raw or "").strip().lower()
    if not val or val == PER_GAME_FPS_GLOBAL:
        return PER_GAME_FPS_GLOBAL
    if val in ("0", "unlimited", "off", "none"):
        return PER_GAME_FPS_UNLIMITED
    if val in ("30", "60", "90", "120"):
        return val
    return PER_GAME_FPS_GLOBAL


def normalize_wined3d_mode(raw: str | None) -> str:
    """Normalize per-game WineD3D compatibility override (`auto`, `on`, `off`)."""
    val = (raw or "").strip().lower()
    if val in ("on", "1", "true", "yes"):
        return WINED3D_ON
    if val in ("off", "0", "false", "no"):
        return WINED3D_OFF
    return WINED3D_AUTO


LAUNCH_MODE_STEAM = "steam"
LAUNCH_MODE_LOCAL = "local"


def normalize_launch_mode(value: str) -> str:
    """Normalize persisted global launch mode (`'steam'`, `'local'`, or `''` when unset)."""
    cleaned = (value or "").strip().lower()
    if cleaned in (LAUNCH_MODE_STEAM, LAUNCH_MODE_LOCAL):
        return cleaned
    return ""


@dataclass(slots=True)
class GameSettings:
    """Global CuNNy upscaling and game launch configuration persisted in `settings.json`."""

    shader: str = SHADER_DEFAULT
    nested_res: str = NESTED_RES_DEFAULT
    fps_limit: str = "60"
    launch_mode: str = ""

    @property
    def upscaling_enabled(self) -> bool:
        return bool(self.shader)


@dataclass(slots=True)
class EffectiveCunnyConfig:
    """Resolved CuNNy launch configuration merging per-game overrides over global settings."""

    shader: str = SHADER_DEFAULT
    nested_res: str = NESTED_RES_DEFAULT
    resolved_nested_dims: tuple[int, int] | None = (1280, 720)
    fps_limit: str = "60"
    wined3d_mode: str = WINED3D_AUTO
    source: str = "global"

    @property
    def upscaling_enabled(self) -> bool:
        return bool(self.shader)


def load_game_settings(path: Path | None = None) -> GameSettings:
    """Load persisted global Game Settings (defaults: `4x16-NVL`, `720P`, `60` FPS)."""
    raw = load_json_dict(path or settings_path())
    if "game_shader" not in raw:
        shader = SHADER_DEFAULT
    else:
        shader = normalize_shader_setting(str(raw.get("game_shader") or ""))
    if "game_cunny_res" not in raw:
        nested_res = NESTED_RES_DEFAULT
    else:
        nested_res = normalize_nested_res(str(raw.get("game_cunny_res") or ""))
    return GameSettings(
        shader=shader,
        nested_res=nested_res,
        fps_limit=normalize_fps_limit(
            "60" if "game_cunny_fps" not in raw else str(raw.get("game_cunny_fps") or "")
        ),
        launch_mode=normalize_launch_mode(str(raw.get("game_launch_mode") or "")),
    )


def save_game_settings(settings: GameSettings, path: Path | None = None) -> GameSettings:
    """Persist global Game Settings into `settings.json` without disturbing other keys."""
    target = path or settings_path()
    normalized = GameSettings(
        shader=normalize_shader_setting(settings.shader),
        nested_res=normalize_nested_res(settings.nested_res),
        fps_limit=normalize_fps_limit(settings.fps_limit),
        launch_mode=normalize_launch_mode(settings.launch_mode),
    )
    # Persist explicit empty string when shader is Off so reload does not revert to SHADER_DEFAULT.
    update_json_setting(target, "game_shader", normalized.shader)
    update_json_setting(target, "game_cunny_res", normalized.nested_res)
    update_json_setting(target, "game_cunny_fps", normalized.fps_limit)
    update_json_setting(target, "game_launch_mode", normalized.launch_mode)
    return normalized


@dataclass(slots=True)
class CunnyRuntimeInfo:
    """Resolved paths for the standalone CuNNy v0.0.7 desktop upscaling runtime."""

    cunny_run: Path | None = None
    gamescope_bin: Path | None = None
    resolver_py: Path | None = None

    @property
    def ready(self) -> bool:
        return (
            self.cunny_run is not None
            and self.gamescope_bin is not None
            and self.resolver_py is not None
            and self.cunny_run.is_file()
            and self.gamescope_bin.is_file()
            and self.resolver_py.is_file()
            and os.access(self.cunny_run, os.X_OK)
            and os.access(self.gamescope_bin, os.X_OK)
        )


def bundled_cunny_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "cunny_bin"


def _ensure_executable(path: Path) -> bool:
    if not path.is_file():
        return False
    if os.access(path, os.X_OK):
        return True
    try:
        st = path.stat()
        path.chmod(st.st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        return False
    return os.access(path, os.X_OK)


def ensure_cunny_runtime(extra_bin_dirs: list[Path] | None = None) -> CunnyRuntimeInfo:
    """Locate and verify executable permissions for the standalone CuNNy desktop runtime."""
    pkg_dir = bundled_cunny_dir()
    repo_bin = pkg_dir.parents[2] / "bin" if len(pkg_dir.parents) >= 3 else pkg_dir
    user_bin = data_dir() / "bin"

    cunny_run_candidates = [
        pkg_dir / "cunny-run",
        user_bin / "cunny-run",
        *(d / "cunny-run" for d in (extra_bin_dirs or [])),
    ]
    resolver_candidates = [
        pkg_dir / "cunny_resolve.py",
        user_bin / "cunny_resolve.py",
        *(d / "cunny_resolve.py" for d in (extra_bin_dirs or [])),
    ]
    # Prefer optional user-rebuilt binary override, then bundled v0.0.7 binary, then repo bin.
    gs_candidates = [
        user_bin / "gamescope-cunny",
        pkg_dir / "gamescope-cunny",
        repo_bin / "gamescope-cunny",
        *(d / "gamescope-cunny" for d in (extra_bin_dirs or [])),
    ]

    cunny_run = next((p for p in cunny_run_candidates if _ensure_executable(p)), None)
    resolver_py = next((p for p in resolver_candidates if p.is_file()), None)
    gamescope_bin = next((p for p in gs_candidates if _ensure_executable(p)), None)

    return CunnyRuntimeInfo(
        cunny_run=cunny_run,
        gamescope_bin=gamescope_bin,
        resolver_py=resolver_py,
    )


def detect_game_wined3d_recommended(game_dir: Path | None, exe_path: Path | None = None) -> tuple[bool, str, str]:
    """Run CuNNy's engine/DX detector; return `(recommend_wined3d, engine, dx)`."""
    target_dir = game_dir if (game_dir and game_dir.is_dir()) else (exe_path.parent if exe_path else None)
    if target_dir is None or not target_dir.is_dir():
        return False, "", ""
    primary = str(exe_path) if (exe_path and exe_path.is_file()) else ""
    info = cunny_resolve.detect_engine_and_dx(str(target_dir), primary)
    return (
        bool(info.get("recommendWineD3D")),
        str(info.get("engine") or ""),
        str(info.get("dx") or ""),
    )


def resolve_effective_cunny_settings(
    global_cfg: GameSettings,
    game: ManagedGame | None = None,
) -> EffectiveCunnyConfig:
    """Resolve effective CuNNy settings: global shader/res/FPS with per-game overrides."""
    eff_shader = normalize_shader_setting(global_cfg.shader)
    g_res = (
        normalize_per_game_res(getattr(game, "cunny_res", None))
        if game is not None
        else PER_GAME_RES_GLOBAL
    )
    g_fps = normalize_per_game_fps(getattr(game, "cunny_fps", None)) if game is not None else PER_GAME_FPS_GLOBAL
    g_wined3d = normalize_wined3d_mode(getattr(game, "cunny_wined3d", None)) if game is not None else WINED3D_AUTO

    has_override = g_res != PER_GAME_RES_GLOBAL or g_fps != PER_GAME_FPS_GLOBAL or g_wined3d != WINED3D_AUTO
    source = "game" if has_override else "global"

    eff_res = g_res if g_res != PER_GAME_RES_GLOBAL else normalize_nested_res(global_cfg.nested_res)

    if g_fps == PER_GAME_FPS_UNLIMITED:
        eff_fps = ""
    elif g_fps != PER_GAME_FPS_GLOBAL:
        eff_fps = g_fps
    else:
        eff_fps = normalize_fps_limit(global_cfg.fps_limit)

    dims = _NESTED_RES_DIMS.get(eff_res)

    return EffectiveCunnyConfig(
        shader=eff_shader,
        nested_res=eff_res,
        resolved_nested_dims=dims,
        fps_limit=eff_fps,
        wined3d_mode=g_wined3d,
        source=source,
    )


def wrap_command_with_cunny(
    cmd: list[str],
    env: dict[str, str],
    settings: GameSettings | EffectiveCunnyConfig,
    *,
    runtime: CunnyRuntimeInfo | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Wrap a desktop Proton launch command with standalone CuNNy fullscreen upscaling."""
    if not settings.upscaling_enabled:
        return list(cmd), dict(env)

    rt = runtime or ensure_cunny_runtime()
    if not rt.ready or rt.cunny_run is None or rt.gamescope_bin is None:
        raise RuntimeError("CuNNy desktop runtime (cunny-run / gamescope-cunny) is missing or not executable")

    out_env = dict(env)
    out_env["CUNNY_MODEL_FORCE"] = settings.shader
    out_env["CUNNY_GAMESCOPE_BIN"] = str(rt.gamescope_bin)
    if rt.resolver_py is not None:
        out_env["CUNNY_RESOLVER_PY"] = str(rt.resolver_py)
    out_env["CUNNY_FPS"] = settings.fps_limit if settings.fps_limit else "0"

    dims: tuple[int, int] | None = (
        settings.resolved_nested_dims
        if isinstance(settings, EffectiveCunnyConfig)
        else _NESTED_RES_DIMS.get(settings.nested_res)
    )
    if dims is not None:
        out_env["CUNNY_AUTO_NESTED"] = f"{dims[0]}x{dims[1]}"
    else:
        # Leave CUNNY_AUTO_NESTED unset so cunny-run defaults to native on <=800p screens
        # and 1280x720 on >800p monitors.
        out_env.pop("CUNNY_AUTO_NESTED", None)

    return [str(rt.cunny_run), *cmd], out_env


CUNNY_STEAM_LAUNCHER_NAME = "gm-cunny-launch"


def ensure_cunny_steam_launcher(
    *,
    runtime: CunnyRuntimeInfo | None = None,
    out_dir: Path | None = None,
    settings_file: Path | None = None,
    library_file: Path | None = None,
) -> Path:
    """Create or refresh the standalone `gm-cunny-launch` wrapper used in Steam LaunchOptions.

    Steam invokes: `gm-cunny-launch <game_id> %command%`.
    At launch time, the script reads live global `settings.json` and per-game overrides from
    `library.json` and delegates to `cunny-run` when CuNNy upscaling is enabled.
    """
    rt = runtime or ensure_cunny_runtime()
    target_dir = (out_dir or (data_dir() / "bin")).expanduser()
    target_dir.mkdir(parents=True, exist_ok=True)
    launcher_path = target_dir / CUNNY_STEAM_LAUNCHER_NAME

    installed_bin_dir = data_dir() / "app" / "src" / "galgame_manager" / "cunny_bin"
    def _prefer_installed(cur: Path | None, filename: str) -> str:
        inst = installed_bin_dir / filename
        if inst.is_file():
            return str(inst)
        return str(cur) if cur else ""

    default_cunny_run = _prefer_installed(rt.cunny_run, "cunny-run")
    default_gs_bin = _prefer_installed(rt.gamescope_bin, "gamescope-cunny")
    default_resolver = _prefer_installed(rt.resolver_py, "cunny_resolve.py")
    default_settings = str(settings_file or settings_path())
    default_library = str(library_file or (data_dir() / "library.json"))

    script = f"""#!/usr/bin/env python3
\"\"\"Auto-generated by Galgame_Manager: applies live CuNNy upscaling to Steam launches.\"\"\"
import json
import os
import sys
from pathlib import Path

DEFAULT_CUNNY_RUN = {default_cunny_run!r}
DEFAULT_GS_BIN = {default_gs_bin!r}
DEFAULT_RESOLVER = {default_resolver!r}
DEFAULT_SETTINGS = {default_settings!r}
DEFAULT_LIBRARY = {default_library!r}

RES_DIMS = {{
    "720P": "1280x720",
    "1080P": "1920x1080",
    "1440P": "2560x1440",
}}


def _load_json(path_str: str) -> dict:
    try:
        data = json.loads(Path(path_str).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {{}}
    except Exception:
        return {{}}


def _norm_shader(raw: str) -> str:
    key = (raw or "").strip().lower()
    if not key or key in ("off", "none", "disabled", "0"):
        return ""
    if key in ("8x32-nvl", "8x32", "cunny-8x32-nvl"):
        return "8x32-NVL"
    if key in ("fast-nvl", "fast", "cunny-fast-nvl"):
        return "Fast-NVL"
    if key in ("4x16-nvl", "4x16", "cunny-4x16-nvl"):
        return "4x16-NVL"
    return ""


def _parse_res(raw: str) -> str:
    key = (raw or "").strip().lower()
    if key in ("1440p", "2560x1440"):
        return "1440P"
    if key in ("1080p", "1920x1080"):
        return "1080P"
    if key in ("720p", "1280x720"):
        return "720P"
    return ""


def _norm_fps(raw: str, *, allow_global: bool = False) -> str:
    val = (raw or "").strip().lower()
    if allow_global and (not val or val == "global"):
        return "global"
    if val in ("", "0", "unlimited", "off", "none"):
        return "0" if allow_global else ""
    if val in ("30", "60", "90", "120"):
        return val
    return "global" if allow_global else "60"


def main() -> int:
    if len(sys.argv) < 2:
        return 0
    if len(sys.argv) >= 3:
        game_id = sys.argv[1]
        cmd = sys.argv[2:]
    else:
        game_id = ""
        cmd = sys.argv[1:]

    if not cmd:
        return 0

    settings = _load_json(DEFAULT_SETTINGS)
    shader = "4x16-NVL" if "game_shader" not in settings else _norm_shader(str(settings.get("game_shader") or ""))
    global_res = "720P" if "game_cunny_res" not in settings else (
        "auto" if str(settings.get("game_cunny_res") or "").strip().lower() in ("auto", "uncapped", "off", "none", "0", "native")
        else (_parse_res(str(settings.get("game_cunny_res") or "")) or "720P")
    )
    global_fps = "60" if "game_cunny_fps" not in settings else _norm_fps(str(settings.get("game_cunny_fps") or ""))

    game = None
    if game_id:
        lib = _load_json(DEFAULT_LIBRARY)
        for item in lib.get("games", []) or []:
            if isinstance(item, dict) and item.get("game_id") == game_id:
                game = item
                break

    g_res = _parse_res(str(game.get("cunny_res") or "")) if isinstance(game, dict) else ""
    g_fps = _norm_fps(str(game.get("cunny_fps") or ""), allow_global=True) if isinstance(game, dict) else "global"
    g_wined3d = str(game.get("cunny_wined3d") or "auto").strip().lower() if isinstance(game, dict) else "auto"
    g_locale = str(game.get("launch_locale") or "").strip() if isinstance(game, dict) else ""
    g_custom = str(game.get("custom_launch_options") or "").strip() if isinstance(game, dict) else ""

    eff_res = g_res or global_res
    if g_fps == "0":
        eff_fps = ""
    elif g_fps != "global":
        eff_fps = g_fps
    else:
        eff_fps = global_fps

    env = dict(os.environ)

    if g_locale:
        env["HOST_LC_ALL"] = g_locale
        env["LANG"] = g_locale
        env["LC_ALL"] = g_locale

    if g_wined3d in ("on", "1", "true", "yes"):
        env["PROTON_USE_WINED3D"] = "1"
    elif g_wined3d in ("off", "0", "false", "no"):
        env.pop("PROTON_USE_WINED3D", None)
    elif isinstance(game, dict) and game.get("use_wined3d"):
        env["PROTON_USE_WINED3D"] = "1"

    if g_custom:
        import shlex
        try:
            c_tokens = shlex.split(g_custom)
        except ValueError:
            c_tokens = g_custom.split()
        extra_args = []
        seen_cmd_marker = False
        for tok in c_tokens:
            if tok == "%command%":
                seen_cmd_marker = True
                continue
            if not seen_cmd_marker and "=" in tok:
                k, v = tok.split("=", 1)
                if k and (k[0].isalpha() or k[0] == "_") and all(c.isalnum() or c == "_" for c in k):
                    env[k] = v
                    continue
            extra_args.append(tok)
        if extra_args and cmd[-len(extra_args):] != extra_args:
            cmd = [*cmd, *extra_args]

    try:
        cache_dir = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")) / "Galgame_Manager"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "gm-cunny-launch.log").write_text(
            f"game_id={{game_id}} shader={{shader or 'off'}} res={{eff_res}} fps={{eff_fps or '0'}} cmd={{cmd[0] if cmd else ''}}\\n",
            encoding="utf-8",
        )
    except Exception:
        pass

    if not shader:
        os.execvpe(cmd[0], cmd, env)
        return 1

    # In Steam Gaming Mode (outer gamescope session), bypass desktop nested gamescope cleanly.
    if env.get("STEAM_GAMEPADUI") == "1" or (env.get("WAYLAND_DISPLAY") or "").startswith("gamescope-"):
        os.execvpe(cmd[0], cmd, env)
        return 1

    fallback_dir = Path(__file__).resolve().parent.parent / "app" / "src" / "galgame_manager" / "cunny_bin"

    def _pick_bin(primary: str, fname: str, *, need_exec: bool = True) -> Path | None:
        for cand in (Path(primary) if primary else None, fallback_dir / fname):
            if cand is None or not cand.is_file():
                continue
            if not need_exec or os.access(cand, os.X_OK):
                return cand
        return None

    cunny_run = _pick_bin(DEFAULT_CUNNY_RUN, "cunny-run", need_exec=True)
    gs_bin = _pick_bin(DEFAULT_GS_BIN, "gamescope-cunny", need_exec=True)
    resolver = _pick_bin(DEFAULT_RESOLVER, "cunny_resolve.py", need_exec=False)
    if cunny_run is None or gs_bin is None:
        os.execvpe(cmd[0], cmd, env)
        return 1

    # Strip Steam runtime library overrides so host python3 and gamescope-cunny link against native SteamOS libs.
    raw_ld = env.get("LD_LIBRARY_PATH", "")
    if raw_ld:
        clean_ld = [
            p for p in raw_ld.split(":")
            if p and "steam-runtime" not in p and "ubuntu12_32" not in p and "ubuntu12_64" not in p
        ]
        if clean_ld:
            env["LD_LIBRARY_PATH"] = ":".join(clean_ld)
        else:
            env.pop("LD_LIBRARY_PATH", None)
    for key in ("LD_PRELOAD", "PYTHONHOME", "PYTHONPATH"):
        env.pop(key, None)

    env["CUNNY_MODEL_FORCE"] = shader
    env["CUNNY_GAMESCOPE_BIN"] = str(gs_bin)
    if resolver is not None and resolver.is_file():
        env["CUNNY_RESOLVER_PY"] = str(resolver)
    env["CUNNY_FPS"] = eff_fps if eff_fps else "0"
    dims = RES_DIMS.get(eff_res)
    if dims:
        env["CUNNY_AUTO_NESTED"] = dims
    else:
        env.pop("CUNNY_AUTO_NESTED", None)

    os.execvpe(str(cunny_run), [str(cunny_run), *cmd], env)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
"""
    existing = ""
    if launcher_path.is_file():
        try:
            existing = launcher_path.read_text(encoding="utf-8")
        except OSError:
            existing = ""
    if existing != script:
        launcher_path.write_text(script, encoding="utf-8")
    _ensure_executable(launcher_path)
    return launcher_path
