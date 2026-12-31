"""Application metadata and default filesystem paths for Galgame_Manager."""

from __future__ import annotations

import os
from pathlib import Path

__version__ = "1.0.0"


def xdg_data_home() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))


def xdg_cache_home() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))


def data_dir() -> Path:
    return xdg_data_home() / "Galgame_Manager"


def cache_dir() -> Path:
    return xdg_cache_home() / "Galgame_Manager"


def default_prefixes_dir() -> Path:
    return Path.home() / "Documents" / "Galgame"


def default_downloads_dir() -> Path:
    """Resolve the user's Downloads directory across Linux distributions and locales (XDG)."""
    home = Path.home()
    env_dl = (os.environ.get("XDG_DOWNLOAD_DIR") or "").strip()
    if env_dl:
        cand = Path(os.path.expandvars(env_dl)).expanduser()
        if cand.is_dir():
            return cand

    cfg_home = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config")).expanduser()
    user_dirs = cfg_home / "user-dirs.dirs"
    if user_dirs.is_file():
        try:
            for raw_line in user_dirs.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or not line.startswith("XDG_DOWNLOAD_DIR="):
                    continue
                val = line.split("=", 1)[1].strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                    val = val[1:-1]
                val = val.replace("$HOME", str(home)).replace("${HOME}", str(home))
                cand = Path(val).expanduser()
                if cand.is_dir():
                    return cand
        except OSError:
            pass

    std_dl = home / "Downloads"
    if std_dl.is_dir():
        return std_dl
    return home


def default_steam_root() -> Path:
    candidates = [
        Path.home() / ".local" / "share" / "Steam",
        Path.home() / ".steam" / "steam",
        Path.home() / ".steam" / "root",
    ]
    for path in candidates:
        if path.exists():
            try:
                return path.resolve()
            except OSError:
                return path
    return candidates[0]
