"""Shared standard-library utilities for Galgame_Manager."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import threading
import urllib.error
from pathlib import Path
from typing import Any

SANITIZED_ENV_VARS: tuple[str, ...] = (
    "PYTHONPATH",
    "PYTHONHOME",
    "VIRTUAL_ENV",
    "PYTHONNOUSERSITE",
    "QT_QPA_PLATFORM",
    "QT_STYLE_OVERRIDE",
    "QT_PLUGIN_PATH",
)


def sanitized_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of `base` (or `os.environ`) stripped of venv/Qt runtime variables."""
    env = dict(os.environ if base is None else base)
    for var in SANITIZED_ENV_VARS:
        env.pop(var, None)
    return env


def safe_resolve(path: Path) -> Path:
    """Expand `~` and resolve symlinks without raising on broken paths."""
    expanded = path.expanduser()
    try:
        return expanded.resolve()
    except OSError:
        return expanded


def is_subpath(child: Path, parent: Path) -> bool:
    """Return True when `child` is equal to or nested inside `parent`."""
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    backup_suffix: str | None = None,
) -> None:
    """Atomically write `data` to `path`, optionally keeping a backup of the previous file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if backup_suffix and path.is_file():
        bak = path.with_name(path.name + backup_suffix)
        shutil.copy2(path, bak)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def atomic_write_text(
    path: Path,
    text: str,
    *,
    encoding: str = "utf-8",
    backup_suffix: str | None = None,
) -> None:
    """Atomically write UTF text to `path`."""
    atomic_write_bytes(path, text.encode(encoding), backup_suffix=backup_suffix)


def decode_text_bytes(raw: bytes, *, strict: bool = False) -> str | None:
    """Decode bytes using BOM detection followed by UTF-8, CP932, Shift-JIS, and optional Latin-1 fallback."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16", errors="strict" if strict else "replace")
        except UnicodeDecodeError:
            return None
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig", errors="strict" if strict else "replace")
        except UnicodeDecodeError:
            return None
    for enc in ("utf-8", "cp932", "shift_jis"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return None if strict else raw.decode("latin-1", errors="replace")


def atomic_symlink(target: Path, link_path: Path) -> None:
    """Atomically create or replace a symlink without leaving a missing-link window."""
    link_path.parent.mkdir(parents=True, exist_ok=True)
    target_str = str(target)
    if link_path.is_symlink():
        try:
            if os.readlink(link_path) == target_str:
                return
        except OSError:
            pass
    tmp_link = link_path.parent / f".{link_path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        if tmp_link.exists() or tmp_link.is_symlink():
            tmp_link.unlink()
        os.symlink(target_str, str(tmp_link))
        if link_path.exists() and not link_path.is_symlink() and link_path.is_dir():
            shutil.rmtree(link_path)
        os.replace(str(tmp_link), str(link_path))
    finally:
        if tmp_link.exists() or tmp_link.is_symlink():
            try:
                tmp_link.unlink()
            except OSError:
                pass


def close_http_error(exc: BaseException) -> None:
    """Close underlying response handles on `urllib.error.HTTPError` instances."""
    if isinstance(exc, urllib.error.HTTPError):
        try:
            exc.close()
        except Exception:
            pass


def load_json_dict(path: Path) -> dict[str, Any]:
    """Load a JSON object from `path`, returning an empty dict on missing or corrupt files."""
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def update_json_setting(path: Path, key: str, value: Any | None) -> None:
    """Atomically update or remove `key` in a JSON settings file, recovering from corrupt JSON."""
    existing = load_json_dict(path)
    if value is None:
        existing.pop(key, None)
    else:
        existing[key] = value
    atomic_write_text(path, json.dumps(existing, ensure_ascii=False, indent=2))


def find_binary(
    names: str | list[str] | tuple[str, ...],
    extra_bin_dirs: list[Path] | None = None,
) -> Path | None:
    """Find the first executable matching `names` in `extra_bin_dirs` or `PATH`."""
    candidates = [names] if isinstance(names, str) else list(names)
    if extra_bin_dirs:
        for directory in extra_bin_dirs:
            for name in candidates:
                cand = directory / name
                if cand.is_file() and os.access(cand, os.X_OK):
                    return cand
    for name in candidates:
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def find_sevenzip(extra_bin_dirs: list[Path] | None = None) -> Path | None:
    """Locate `7zz`, `7z`, or `7za` in app bin directories or `PATH`."""
    from ..config import data_dir

    bins = [data_dir() / "bin", *(extra_bin_dirs or [])]
    return find_binary(("7zz", "7z", "7za"), bins)


def format_bytes(num_bytes: int) -> str:
    """Format a byte count as a human-readable size string."""
    if num_bytes <= 0:
        return "0 B"
    units = ("B", "KB", "MB", "GB", "TB")
    val = float(num_bytes)
    for unit in units:
        if val < 1024.0 or unit == units[-1]:
            return f"{val:.2f} {unit}" if unit in ("GB", "TB") else f"{val:.0f} {unit}"
        val /= 1024.0
    return f"{num_bytes} B"


def terminate_process_group(
    proc: subprocess.Popen[str] | None,
    *,
    term_timeout: float = 2.0,
    kill_timeout: float = 1.0,
) -> None:
    """Gracefully terminate a child process group, escalating to SIGKILL on timeout."""
    if proc is None or proc.poll() is not None:
        return
    own_pgrp = os.getpgrp()

    def _signal_target(sig: int) -> None:
        try:
            pgid = os.getpgid(proc.pid)
            if pgid != own_pgrp:
                os.killpg(pgid, sig)
                return
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            if sig == signal.SIGKILL:
                proc.kill()
            else:
                proc.terminate()
        except OSError:
            pass

    _signal_target(signal.SIGTERM)
    try:
        proc.wait(timeout=term_timeout)
        return
    except subprocess.TimeoutExpired:
        pass
    _signal_target(signal.SIGKILL)
    try:
        proc.wait(timeout=kill_timeout)
    except subprocess.TimeoutExpired:
        pass
