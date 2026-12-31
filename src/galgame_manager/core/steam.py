"""Steam integration (pure standard library: binary & text VDF, AppID, shortcuts, wrapper)."""

from __future__ import annotations

import base64
import json
import os
import shlex
import shutil
import socket
import stat
import struct
import subprocess
import time
import urllib.request
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..config import data_dir, default_steam_root
from ..i18n import tr
from .metadata import inspect_image_dimensions
from .utils import atomic_write_bytes, is_subpath, safe_resolve, sanitized_env

# Binary VDF type markers
BVDF_DICT = 0x00
BVDF_STRING = 0x01
BVDF_INT32 = 0x02
BVDF_FLOAT32 = 0x03
BVDF_POINTER = 0x04
BVDF_WSTRING = 0x05
BVDF_COLOR = 0x06
BVDF_UINT64 = 0x07
BVDF_END = 0x08


@dataclass(slots=True)
class BvdfScalar:
    """Preserves exact binary VDF scalar tag on round-trip."""

    tag: int
    value: Any


def compute_shortcut_appid(exe_field: str, app_name: str) -> int:
    """Compute Steam's unsigned 32-bit non-Steam shortcut AppID."""
    payload = (exe_field + app_name).encode("utf-8")
    return (zlib.crc32(payload) & 0xFFFFFFFF) | 0x80000000


def _read_cstr(buf: bytes, pos: int) -> tuple[str, int]:
    end = buf.find(b"\x00", pos)
    if end == -1:
        raise ValueError("Truncated null-terminated string in binary VDF")
    return buf[pos:end].decode("utf-8", errors="surrogateescape"), end + 1


def _parse_bvdf_dict(buf: bytes, pos: int) -> tuple[dict[str, Any], int]:
    out: dict[str, Any] = {}
    while pos < len(buf):
        tag = buf[pos]
        pos += 1
        if tag == BVDF_END:
            return out, pos
        key, pos = _read_cstr(buf, pos)
        if tag == BVDF_DICT:
            val, pos = _parse_bvdf_dict(buf, pos)
            out[key] = val
        elif tag == BVDF_STRING:
            val_s, pos = _read_cstr(buf, pos)
            out[key] = val_s
        elif tag == BVDF_INT32:
            if pos + 4 > len(buf):
                raise ValueError("Truncated int32 scalar in binary VDF")
            (val_i,) = struct.unpack_from("<i", buf, pos)
            pos += 4
            out[key] = BvdfScalar(BVDF_INT32, val_i)
        elif tag == BVDF_FLOAT32:
            if pos + 4 > len(buf):
                raise ValueError("Truncated float32 scalar in binary VDF")
            (val_f,) = struct.unpack_from("<f", buf, pos)
            pos += 4
            out[key] = BvdfScalar(BVDF_FLOAT32, val_f)
        elif tag in (BVDF_POINTER, BVDF_COLOR):
            if pos + 4 > len(buf):
                raise ValueError("Truncated uint32 scalar in binary VDF")
            (val_u,) = struct.unpack_from("<I", buf, pos)
            pos += 4
            out[key] = BvdfScalar(tag, val_u)
        elif tag == BVDF_UINT64:
            if pos + 8 > len(buf):
                raise ValueError("Truncated uint64 scalar in binary VDF")
            (val_q,) = struct.unpack_from("<Q", buf, pos)
            pos += 8
            out[key] = BvdfScalar(BVDF_UINT64, val_q)
        elif tag == BVDF_WSTRING:
            end = pos
            while end + 1 < len(buf) and not (buf[end] == 0 and buf[end + 1] == 0):
                end += 2
            if end + 1 >= len(buf):
                raise ValueError("Truncated wide string in binary VDF")
            out[key] = BvdfScalar(BVDF_WSTRING, buf[pos:end].decode("utf-16-le", errors="replace"))
            pos = end + 2
        else:
            raise ValueError(f"Unsupported binary VDF tag: 0x{tag:02X} at offset {pos - 1}")
    return out, pos


def loads_binary_vdf(data: bytes) -> dict[str, Any]:
    """Parse Steam binary VDF bytes (e.g. `shortcuts.vdf`)."""
    if not data:
        return {}
    parsed, _ = _parse_bvdf_dict(data, 0)
    return parsed


def _encode_cstr(text: str) -> bytes:
    return text.encode("utf-8", errors="surrogateescape") + b"\x00"


def _dump_bvdf_dict(obj: dict[str, Any], out: bytearray) -> None:
    for key, val in obj.items():
        if isinstance(val, dict):
            out.append(BVDF_DICT)
            out.extend(_encode_cstr(str(key)))
            _dump_bvdf_dict(val, out)
            out.append(BVDF_END)
        elif isinstance(val, BvdfScalar):
            out.append(val.tag)
            out.extend(_encode_cstr(str(key)))
            if val.tag == BVDF_INT32:
                out.extend(struct.pack("<i", int(val.value)))
            elif val.tag == BVDF_FLOAT32:
                out.extend(struct.pack("<f", float(val.value)))
            elif val.tag in (BVDF_POINTER, BVDF_COLOR):
                out.extend(struct.pack("<I", int(val.value)))
            elif val.tag == BVDF_UINT64:
                out.extend(struct.pack("<Q", int(val.value)))
            elif val.tag == BVDF_WSTRING:
                out.extend(str(val.value).encode("utf-16-le") + b"\x00\x00")
            else:
                out.extend(_encode_cstr(str(val.value)))
        elif isinstance(val, int):
            out.append(BVDF_INT32)
            out.extend(_encode_cstr(str(key)))
            out.extend(struct.pack("<i", struct.unpack("<i", struct.pack("<I", val & 0xFFFFFFFF))[0]))
        elif isinstance(val, float):
            out.append(BVDF_FLOAT32)
            out.extend(_encode_cstr(str(key)))
            out.extend(struct.pack("<f", val))
        else:
            out.append(BVDF_STRING)
            out.extend(_encode_cstr(str(key)))
            out.extend(_encode_cstr(str(val)))


def dumps_binary_vdf(obj: dict[str, Any]) -> bytes:
    """Serialize a dictionary into Steam binary VDF bytes."""
    out = bytearray()
    _dump_bvdf_dict(obj, out)
    out.append(BVDF_END)
    return bytes(out)


def _atomic_write_bytes(path: Path, data: bytes, backup: bool = True) -> None:
    atomic_write_bytes(
        path,
        data,
        backup_suffix=".galgame_manager.bak" if backup else None,
    )


# --- Span-preserving text VDF parser for surgical `config.vdf` edits ---


@dataclass(slots=True)
class _Tok:
    kind: str  # "STR" | "LBRACE" | "RBRACE"
    value: str
    start: int
    end: int


def _tokenize_tvdf(text: str) -> list[_Tok]:
    tokens: list[_Tok] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch in " \t\r\n":
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            nl = text.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        if ch == "{":
            tokens.append(_Tok("LBRACE", "{", i, i + 1))
            i += 1
            continue
        if ch == "}":
            tokens.append(_Tok("RBRACE", "}", i, i + 1))
            i += 1
            continue
        if ch == '"':
            start = i
            i += 1
            chars: list[str] = []
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    if nxt in ('"', "\\"):
                        chars.append(nxt)
                        i += 2
                        continue
                    if nxt == "n":
                        chars.append("\n")
                        i += 2
                        continue
                    if nxt == "t":
                        chars.append("\t")
                        i += 2
                        continue
                if c == '"':
                    i += 1
                    break
                chars.append(c)
                i += 1
            tokens.append(_Tok("STR", "".join(chars), start, i))
            continue
        # Unquoted token (rare, e.g. conditional [$LINUX])
        start = i
        while i < n and text[i] not in ' \t\r\n{}"':
            i += 1
        tokens.append(_Tok("STR", text[start:i], start, i))
    return tokens


@dataclass(slots=True)
class _TvdfNode:
    key: str
    start: int
    end: int
    value: str | None = None
    children: list[_TvdfNode] | None = None
    lbrace_pos: int = -1
    rbrace_pos: int = -1


def _parse_tvdf_block(tokens: list[_Tok], idx: int) -> tuple[list[_TvdfNode], int]:
    nodes: list[_TvdfNode] = []
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if tok.kind == "RBRACE":
            return nodes, idx
        if tok.kind != "STR":
            idx += 1
            continue
        if idx + 1 >= n:
            break
        nxt = tokens[idx + 1]
        if nxt.kind == "STR":
            end_pos = nxt.end
            idx += 2
            # Optional [$COND] suffix token
            if idx < n and tokens[idx].kind == "STR" and tokens[idx].value.startswith("["):
                end_pos = tokens[idx].end
                idx += 1
            nodes.append(_TvdfNode(key=tok.value, start=tok.start, end=end_pos, value=nxt.value))
        elif nxt.kind == "LBRACE":
            children, r_idx = _parse_tvdf_block(tokens, idx + 2)
            rbrace_pos = tokens[r_idx].start if r_idx < n else nxt.end
            rbrace_end = tokens[r_idx].end if r_idx < n else nxt.end
            nodes.append(
                _TvdfNode(
                    key=tok.value,
                    start=tok.start,
                    end=rbrace_end,
                    children=children,
                    lbrace_pos=nxt.start,
                    rbrace_pos=rbrace_pos,
                )
            )
            idx = r_idx + 1
        else:
            idx += 1
    return nodes, idx


def _find_child(nodes: list[_TvdfNode] | None, key: str) -> _TvdfNode | None:
    if not nodes:
        return None
    target = key.lower()
    for node in nodes:
        if node.key.lower() == target:
            return node
    return None


def _escape_tvdf(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")


def _walk_tvdf(roots: list[_TvdfNode], path: tuple[str, ...]) -> _TvdfNode | None:
    cur_list: list[_TvdfNode] | None = roots
    node: _TvdfNode | None = None
    for part in path:
        node = _find_child(cur_list, part)
        if node is None:
            return None
        cur_list = node.children
    return node


def _tvdf_line_span(text: str, node: _TvdfNode) -> tuple[int, int]:
    line_start = text.rfind("\n", 0, node.start)
    prefix_start = line_start + 1 if line_start != -1 else 0
    # Include leading indentation only when nothing else precedes the node on its line.
    if not text[prefix_start : node.start].strip(" \t"):
        start = prefix_start
    else:
        start = node.start
    if text[node.end : node.end + 2] == "\r\n":
        end = node.end + 2
    elif node.end < len(text) and text[node.end] == "\n":
        end = node.end + 1
    else:
        end = node.end
    return start, end


def _insert_tvdf_block(text: str, parent: _TvdfNode, block: str) -> str:
    """Insert `block` inside `parent` before its closing `}` without breaking single-line `{}`."""
    line_start = text.rfind("\n", 0, parent.rbrace_pos)
    if line_start != -1 and parent.lbrace_pos != -1 and parent.lbrace_pos < line_start:
        insert_pos = line_start + 1
        return text[:insert_pos] + block + text[insert_pos:]
    prefix = "" if text[: parent.rbrace_pos].endswith("\n") else "\n"
    return text[: parent.rbrace_pos] + prefix + block + text[parent.rbrace_pos :]


def update_compat_tool_mapping_text(
    config_text: str,
    appid: int,
    compat_name: str,
    priority: int = 250,
) -> str:
    """Surgically set `CompatToolMapping/<appid>` inside `config.vdf` text.

    Leaves all unrelated regions of `config.vdf` byte-for-byte untouched.
    """
    appid_str = str(appid & 0xFFFFFFFF)
    escaped_name = _escape_tvdf(compat_name)
    tokens = _tokenize_tvdf(config_text)
    roots, _ = _parse_tvdf_block(tokens, 0)

    entry_block = (
        f'\t\t\t\t\t"{appid_str}"\n'
        f"\t\t\t\t\t{{\n"
        f'\t\t\t\t\t\t"name"\t\t"{escaped_name}"\n'
        f'\t\t\t\t\t\t"config"\t\t""\n'
        f'\t\t\t\t\t\t"priority"\t\t"{priority}"\n'
        f"\t\t\t\t\t}}\n"
    )

    ctm = _walk_tvdf(roots, ("InstallConfigStore", "Software", "Valve", "Steam", "CompatToolMapping"))
    if ctm is not None and ctm.children is not None and ctm.rbrace_pos != -1:
        existing = _find_child(ctm.children, appid_str)
        if existing is not None:
            replace_start, replace_end = _tvdf_line_span(config_text, existing)
            return config_text[:replace_start] + entry_block + config_text[replace_end:]
        return _insert_tvdf_block(config_text, ctm, entry_block)

    steam_node = _walk_tvdf(roots, ("InstallConfigStore", "Software", "Valve", "Steam"))
    ctm_block = (
        '\t\t\t\t"CompatToolMapping"\n'
        "\t\t\t\t{\n"
        + entry_block
        + "\t\t\t\t}\n"
    )
    if steam_node is not None and steam_node.rbrace_pos != -1:
        return _insert_tvdf_block(config_text, steam_node, ctm_block)

    # Minimal fresh config.vdf
    return (
        '"InstallConfigStore"\n{\n'
        '\t"Software"\n\t{\n'
        '\t\t"Valve"\n\t\t{\n'
        '\t\t\t"Steam"\n\t\t\t{\n'
        + ctm_block
        + "\t\t\t}\n\t\t}\n\t}\n}\n"
    )


def remove_compat_tool_mapping_text(config_text: str, appid: int) -> str:
    """Surgically remove `CompatToolMapping/<appid>` from `config.vdf` text.

    Leaves all unrelated regions of `config.vdf` byte-for-byte untouched.
    """
    appid_str = str(appid & 0xFFFFFFFF)
    tokens = _tokenize_tvdf(config_text)
    roots, _ = _parse_tvdf_block(tokens, 0)

    ctm = _walk_tvdf(roots, ("InstallConfigStore", "Software", "Valve", "Steam", "CompatToolMapping"))
    if ctm is None or not ctm.children:
        return config_text
    existing = _find_child(ctm.children, appid_str)
    if existing is None:
        return config_text

    remove_start, remove_end = _tvdf_line_span(config_text, existing)
    return config_text[:remove_start] + config_text[remove_end:]


def discover_steam_user_ids(steam_root: Path | None = None) -> list[str]:
    """Return numeric Steam3 account IDs present under `userdata/`, most recently touched first."""
    root = (steam_root or default_steam_root()).expanduser()
    userdata = root / "userdata"
    if not userdata.is_dir():
        return []
    ids: list[tuple[float, str]] = []
    for entry in userdata.iterdir():
        if entry.is_dir() and entry.name.isdigit() and entry.name != "0":
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                mtime = 0.0
            ids.append((mtime, entry.name))
    ids.sort(reverse=True)
    return [uid for _, uid in ids]


def is_steam_running() -> bool:
    """Best-effort check whether the Linux Steam client process is active."""
    try:
        res = subprocess.run(["pgrep", "-x", "steam"], capture_output=True)
        return res.returncode == 0
    except OSError:
        return False


def _find_steam_bin(steam_root: Path | None = None) -> str | None:
    steam_bin = shutil.which("steam")
    if steam_bin:
        return steam_bin
    root = (steam_root or default_steam_root()).expanduser()
    cand = root / "steam.sh"
    if cand.is_file():
        return str(cand)
    return None


def shutdown_steam(timeout_seconds: float = 20.0, *, steam_root: Path | None = None) -> bool:
    """Ask Steam to exit gracefully and wait until it stops."""
    if not is_steam_running():
        return True
    steam_bin = _find_steam_bin(steam_root)
    if not steam_bin:
        return False
    try:
        subprocess.run(
            [steam_bin, "-shutdown"],
            env=sanitized_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5.0,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pass
    except OSError:
        return False
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if not is_steam_running():
            time.sleep(1.5)
            return True
        time.sleep(0.5)
    return not is_steam_running()


def relaunch_steam(steam_root: Path | None = None) -> bool:
    """Launch Steam detached in the background and open its main library window."""
    steam_bin = _find_steam_bin(steam_root)
    if not steam_bin:
        return False
    env = sanitized_env()
    try:
        subprocess.Popen(
            [steam_bin, "steam://open/games"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except OSError:
        return False


@dataclass(slots=True)
class SteamRestartState:
    """Outcome flags populated by `steam_restart_guard`."""

    stopped: bool = False
    restarted: bool = False


@contextmanager
def steam_restart_guard(
    steam_root: Path | None,
    *,
    restart_steam: bool,
    log: Callable[[str], None] | None = None,
    is_running_fn: Callable[[], bool] | None = None,
    shutdown_fn: Callable[..., bool] | None = None,
    relaunch_fn: Callable[[Path | None], bool] | None = None,
) -> Iterator[SteamRestartState]:
    """Stop Steam before VDF mutations and relaunch it on exit when `restart_steam` is enabled."""
    emit = log or (lambda _m: None)
    _is_running = is_running_fn or is_steam_running
    _shutdown = shutdown_fn or shutdown_steam
    _relaunch = relaunch_fn or relaunch_steam
    state = SteamRestartState()
    if restart_steam and _is_running():
        emit(tr("log_steam_stopping"))
        if _shutdown is shutdown_steam:
            state.stopped = bool(_shutdown(timeout_seconds=20.0, steam_root=steam_root))
        else:
            state.stopped = bool(_shutdown(timeout_seconds=20.0))
        if not state.stopped:
            emit(tr("log_steam_stop_timeout"))
    try:
        yield state
    finally:
        if restart_steam and state.stopped:
            if _relaunch(steam_root):
                state.restarted = True
                emit(tr("log_steam_restarted"))


def build_launch_options(
    compat_dir: Path | None = None,
    *,
    japanese_locale: bool = False,
    use_wined3d: bool = False,
    extra_mounts: list[Path] | None = None,
    wrapper_script: Path | None = None,
    cunny_launcher: Path | None = None,
    game_id: str = "",
) -> str:
    parts: list[str] = []
    if compat_dir is not None:
        parts.append(f"STEAM_COMPAT_DATA_PATH={shlex.quote(str(compat_dir.resolve()))}")
    if extra_mounts:
        joined = ":".join(str(p.resolve()) for p in extra_mounts)
        parts.append(f"STEAM_COMPAT_MOUNTS={shlex.quote(joined)}")
    if japanese_locale:
        parts.append("HOST_LC_ALL=ja_JP.UTF-8")
        parts.append("LANG=ja_JP.UTF-8")
    if use_wined3d:
        parts.append("PROTON_USE_WINED3D=1")
    if wrapper_script is not None:
        parts.append(shlex.quote(str(wrapper_script.resolve())))
    if cunny_launcher is not None:
        parts.append(shlex.quote(str(cunny_launcher.resolve())))
        if game_id:
            parts.append(shlex.quote(game_id))
    if not parts:
        return ""
    parts.append("%command%")
    return " ".join(parts)


_LOCALE_ENV_KEYS = frozenset({"HOST_LC_ALL", "LANG", "LC_ALL"})


def _split_raw_shell_tokens(text: str) -> list[str]:
    """Split a Steam launch-options string into whitespace-separated tokens, preserving quotes verbatim."""
    tokens: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        start = i
        quote: str | None = None
        while i < n:
            ch = text[i]
            if quote is not None:
                if ch == "\\" and quote == '"' and i + 1 < n:
                    i += 2
                    continue
                if ch == quote:
                    quote = None
                i += 1
            else:
                if ch.isspace():
                    break
                if ch in ("'", '"'):
                    quote = ch
                    i += 1
                elif ch == "\\" and i + 1 < n:
                    i += 2
                else:
                    i += 1
        tokens.append(text[start:i])
    return tokens


def _parse_env_assignment(raw_token: str) -> tuple[str, str] | None:
    """Return `(var_name, unquoted_value)` if `raw_token` is a POSIX `KEY=VALUE` assignment."""
    if "=" not in raw_token or raw_token.startswith(("'", '"', "=")):
        return None
    key, raw_val = raw_token.split("=", 1)
    if not key or not all(ch.isalnum() or ch == "_" for ch in key) or key[0].isdigit():
        return None
    val = raw_val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        val = val[1:-1]
    return key, val


def detect_launch_options_locale(launch_options: str) -> str:
    """Detect active UTF-8 locale (`zh_CN.UTF-8`, `ja_JP.UTF-8`, or `en_US.UTF-8`) in Steam LaunchOptions."""
    tokens = _split_raw_shell_tokens(launch_options or "")
    if "%command%" in tokens:
        prefix = tokens[: tokens.index("%command%")]
    else:
        prefix = tokens

    found: dict[str, str] = {}
    for tok in prefix:
        parsed = _parse_env_assignment(tok)
        if parsed is None:
            continue
        k, v = parsed
        if k in _LOCALE_ENV_KEYS and v:
            found[k] = v

    for key in ("HOST_LC_ALL", "LANG", "LC_ALL"):
        val = found.get(key, "").lower()
        if val.startswith("zh_cn"):
            return "zh_CN.UTF-8"
        if val.startswith("ja_jp"):
            return "ja_JP.UTF-8"
        if val.startswith("en_us"):
            return "en_US.UTF-8"
    return ""


def apply_locale_to_launch_options(launch_options: str, locale: str) -> str:
    """Set `HOST_LC_ALL`/`LANG` or clear all locale env vars (`HOST_LC_ALL`/`LANG`/`LC_ALL`) in LaunchOptions."""
    clean_locale = (locale or "").strip()
    tokens = _split_raw_shell_tokens(launch_options or "")
    has_command = "%command%" in tokens
    if has_command:
        cmd_idx = tokens.index("%command%")
        prefix = tokens[:cmd_idx]
        suffix = tokens[cmd_idx + 1 :]
    else:
        prefix = []
        suffix = []
        # Without `%command%`, leading `KEY=VAL` tokens are env vars and everything else is game args.
        in_args = False
        for tok in tokens:
            if not in_args and _parse_env_assignment(tok) is not None:
                prefix.append(tok)
            else:
                in_args = True
                suffix.append(tok)

    kept_prefix: list[str] = []
    for tok in prefix:
        parsed = _parse_env_assignment(tok)
        if parsed is not None and parsed[0] in _LOCALE_ENV_KEYS:
            continue
        kept_prefix.append(tok)

    if clean_locale:
        new_prefix = [f"HOST_LC_ALL={clean_locale}", f"LANG={clean_locale}", *kept_prefix]
        return " ".join([*new_prefix, "%command%", *suffix])

    if not kept_prefix and not suffix:
        return ""
    if kept_prefix:
        return " ".join([*kept_prefix, "%command%", *suffix])
    return " ".join(suffix)


def create_disc_mount_wrapper(
    slug: str,
    image_path: Path,
    compat_dir: Path,
    volume_label: str = "",
    *,
    wrapper_dir: Path | None = None,
) -> Path:
    """Generate a lightweight wrapper script that mounts a disc image while the game runs."""
    out_dir = wrapper_dir or (data_dir() / "wrappers")
    out_dir.mkdir(parents=True, exist_ok=True)
    script_path = out_dir / f"{slug}.sh"

    iso_q = shlex.quote(str(image_path.resolve()))
    compat_q = shlex.quote(str(compat_dir.resolve()))
    label_q = shlex.quote(volume_label)
    slug_q = shlex.quote(slug)

    content = f"""#!/usr/bin/env bash
set -uo pipefail
# Auto-generated by Galgame_Manager: mounts disc image for the lifetime of the game process.
IMAGE={iso_q}
COMPAT={compat_q}
LABEL={label_q}
SLOT="${{XDG_CACHE_HOME:-$HOME/.cache}}/Galgame_Manager/runtime_{slug_q}_$$"
LOOP_DEV=""
CREATED_LOOP=0

cleanup() {{
  rm -rf "$SLOT" 2>/dev/null || true
  if [[ "$CREATED_LOOP" -eq 1 && -n "$LOOP_DEV" ]]; then
    udisksctl unmount -b "$LOOP_DEV" >/dev/null 2>&1 || true
    udisksctl loop-delete -b "$LOOP_DEV" >/dev/null 2>&1 || true
  fi
}}
trap cleanup EXIT

if [[ -f "$IMAGE" ]] && command -v udisksctl >/dev/null 2>&1; then
  OUT="$(udisksctl loop-setup -r -f "$IMAGE" --no-user-interaction 2>&1 || udisksctl loop-setup -r -f "$IMAGE" 2>&1 || true)"
  LOOP_DEV="$(printf '%s\\n' "$OUT" | grep -oE '/dev/loop[0-9]+' | head -n1 || true)"
  if [[ -n "$LOOP_DEV" ]]; then
    CREATED_LOOP=1
    MNT="$(udisksctl info -b "$LOOP_DEV" 2>/dev/null | sed -n 's/^[[:space:]]*MountPoints:[[:space:]]*//p' | head -n1 || true)"
    if [[ -z "$MNT" ]]; then
      MOUT="$(udisksctl mount -b "$LOOP_DEV" --no-user-interaction 2>&1 || udisksctl mount -b "$LOOP_DEV" 2>&1 || true)"
      MNT="$(printf '%s\\n' "$MOUT" | sed -n 's/^Mounted [^ ]* at //p' | sed 's/\\.$//' | head -n1 || true)"
    fi
    if [[ -n "$MNT" && -d "$MNT" ]]; then
      mkdir -p "$SLOT"
      shopt -s nullglob
      for item in "$MNT"/*; do
        base="$(basename "$item")"
        [[ "$base" == ".windows-label" || "$base" == ".windows-serial" ]] && continue
        ln -s "$item" "$SLOT/$base"
      done
      shopt -u nullglob
      if [[ -z "$LABEL" ]]; then
        LABEL="$(udisksctl info -b "$LOOP_DEV" 2>/dev/null | sed -n 's/^[[:space:]]*IdLabel:[[:space:]]*//p' | head -n1 || true)"
      fi
      [[ -n "$LABEL" ]] && printf '%s' "$LABEL" > "$SLOT/.windows-label"
      PFX="$COMPAT/pfx"
      [[ ! -e "$PFX" && -d "$COMPAT/dosdevices" ]] && PFX="$COMPAT"
      mkdir -p "$PFX/dosdevices"
      ln -sfn "$SLOT" "$PFX/dosdevices/d:"
      rm -f "$PFX/dosdevices/d::"
      export STEAM_COMPAT_MOUNTS="${{STEAM_COMPAT_MOUNTS:+$STEAM_COMPAT_MOUNTS:}}$MNT:$SLOT"
    fi
  fi
fi

"$@"
"""
    script_path.write_text(content, encoding="utf-8")
    script_path.chmod(script_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script_path


def _bvdf_get_int(val: Any) -> int | None:
    if isinstance(val, BvdfScalar):
        return int(val.value)
    if isinstance(val, int):
        return val
    return None


@dataclass(slots=True)
class SteamShortcutInfo:
    """Parsed Steam non-Steam shortcut entry joined with its Proton mapping."""

    appid: int
    app_name: str
    exe_path: Path
    start_dir: Path | None
    launch_options: str = ""
    compat_tool: str = ""
    user_id: str = ""


def _unquote_steam_path(raw: Any) -> Path | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().strip('"').strip("'").strip()
    if not cleaned:
        return None
    return Path(cleaned).expanduser()


def _shortcut_entry_appid(entry: dict[str, Any]) -> int | None:
    """Resolve the unsigned 32-bit Steam AppID for a parsed `shortcuts.vdf` entry."""
    raw_id = _bvdf_get_int(entry.get("appid"))
    if raw_id is not None:
        return raw_id & 0xFFFFFFFF
    exe_p = _unquote_steam_path(entry.get("Exe"))
    if exe_p is None:
        return None
    app_name = str(entry.get("AppName") or "").strip() or exe_p.stem
    exe_field = str(entry.get("Exe") or f'"{exe_p}"')
    return compute_shortcut_appid(exe_field, app_name)


def read_compat_tool_mappings(steam_root: Path | None = None) -> dict[int, str]:
    """Read `CompatToolMapping/<appid>/name` entries from Steam's `config.vdf`."""
    root = (steam_root or default_steam_root()).expanduser()
    cfg_path = root / "config" / "config.vdf"
    if not cfg_path.is_file():
        return {}
    try:
        text = cfg_path.read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return {}
    tokens = _tokenize_tvdf(text)
    roots, _ = _parse_tvdf_block(tokens, 0)
    ctm = _walk_tvdf(roots, ("InstallConfigStore", "Software", "Valve", "Steam", "CompatToolMapping"))
    if ctm is None or not ctm.children:
        return {}
    mappings: dict[int, str] = {}
    for entry in ctm.children:
        if not entry.key.isdigit() or not entry.children:
            continue
        name_node = _find_child(entry.children, "name")
        if name_node is not None and isinstance(name_node.value, str) and name_node.value.strip():
            mappings[int(entry.key) & 0xFFFFFFFF] = name_node.value.strip()
    return mappings


def read_steam_shortcuts(
    steam_root: Path | None = None,
    *,
    user_id: str | None = None,
) -> list[SteamShortcutInfo]:
    """Read non-Steam shortcuts across local Steam users (or a specific `user_id` when given)."""
    root = (steam_root or default_steam_root()).expanduser()
    compat_map = read_compat_tool_mappings(root)
    results: list[SteamShortcutInfo] = []
    seen_appids: set[int] = set()

    uids = [user_id] if user_id else discover_steam_user_ids(root)
    for uid in uids:
        shortcuts_path = root / "userdata" / uid / "config" / "shortcuts.vdf"
        if not shortcuts_path.is_file():
            continue
        try:
            doc = loads_binary_vdf(shortcuts_path.read_bytes())
        except (OSError, ValueError):
            continue
        shortcuts = doc.get("shortcuts")
        if not isinstance(shortcuts, dict):
            continue
        for entry in shortcuts.values():
            if not isinstance(entry, dict):
                continue
            exe_p = _unquote_steam_path(entry.get("Exe"))
            if exe_p is None:
                continue
            app_name = str(entry.get("AppName") or "").strip() or exe_p.stem
            appid = _shortcut_entry_appid(entry)
            if appid is None or appid in seen_appids:
                continue
            seen_appids.add(appid)
            results.append(
                SteamShortcutInfo(
                    appid=appid,
                    app_name=app_name,
                    exe_path=exe_p,
                    start_dir=_unquote_steam_path(entry.get("StartDir")),
                    launch_options=str(entry.get("LaunchOptions") or ""),
                    compat_tool=compat_map.get(appid, ""),
                    user_id=uid,
                )
            )
    return results


def register_non_steam_shortcut(
    *,
    app_name: str,
    exe_path: Path,
    proton_compat_name: str,
    compat_dir: Path | None = None,
    extra_mounts: list[Path] | None = None,
    steam_root: Path | None = None,
    user_id: str | None = None,
    japanese_locale: bool = False,
    use_wined3d: bool = False,
    wrapper_script: Path | None = None,
    icon_path: Path | None = None,
    cunny_launcher: Path | None = None,
    game_id: str = "",
) -> tuple[int, Path, Path]:
    """Create or update a non-Steam shortcut and assign its Proton tool in `config.vdf`.

    Returns `(unsigned_short_appid, shortcuts_vdf_path, config_vdf_path)`.
    """
    root = (steam_root or default_steam_root()).expanduser()
    uid = user_id
    if not uid:
        uids = discover_steam_user_ids(root)
        if not uids:
            raise FileNotFoundError(tr("err_no_steam_user", path=root / "userdata"))
        uid = uids[0]

    exe_resolved = exe_path.expanduser().resolve()
    exe_field = f'"{exe_resolved}"'
    start_dir = f'"{exe_resolved.parent}/"'
    short_appid = compute_shortcut_appid(exe_field, app_name)
    signed_appid = struct.unpack("<i", struct.pack("<I", short_appid))[0]

    launch_options = build_launch_options(
        compat_dir,
        japanese_locale=japanese_locale,
        use_wined3d=use_wined3d,
        extra_mounts=extra_mounts,
        wrapper_script=wrapper_script,
        cunny_launcher=cunny_launcher,
        game_id=game_id,
    )

    shortcuts_path = root / "userdata" / uid / "config" / "shortcuts.vdf"
    if shortcuts_path.is_file():
        doc = loads_binary_vdf(shortcuts_path.read_bytes())
    else:
        doc = {"shortcuts": {}}

    shortcuts = doc.setdefault("shortcuts", {})
    if not isinstance(shortcuts, dict):
        shortcuts = {}
        doc["shortcuts"] = shortcuts

    target_key: str | None = None
    for k, entry in shortcuts.items():
        if not isinstance(entry, dict):
            continue
        existing_id = _bvdf_get_int(entry.get("appid"))
        if existing_id is not None and (existing_id & 0xFFFFFFFF) == short_appid:
            target_key = k
            break
        if entry.get("AppName") == app_name and entry.get("Exe") == exe_field:
            target_key = k
            break

    if target_key is not None:
        entry = shortcuts[target_key]
        entry["appid"] = BvdfScalar(BVDF_INT32, signed_appid)
        entry["AppName"] = app_name
        entry["Exe"] = exe_field
        entry["StartDir"] = start_dir
        entry["LaunchOptions"] = launch_options
        if icon_path is not None:
            entry["icon"] = str(icon_path.resolve())
    else:
        numeric_keys = [int(k) for k in shortcuts.keys() if str(k).isdigit()]
        next_idx = str(max(numeric_keys) + 1) if numeric_keys else "0"
        shortcuts[next_idx] = {
            "appid": BvdfScalar(BVDF_INT32, signed_appid),
            "AppName": app_name,
            "Exe": exe_field,
            "StartDir": start_dir,
            "icon": str(icon_path.resolve()) if icon_path else "",
            "ShortcutPath": "",
            "LaunchOptions": launch_options,
            "IsHidden": BvdfScalar(BVDF_INT32, 0),
            "AllowDesktopConfig": BvdfScalar(BVDF_INT32, 1),
            "AllowOverlay": BvdfScalar(BVDF_INT32, 1),
            "OpenVR": BvdfScalar(BVDF_INT32, 0),
            "Devkit": BvdfScalar(BVDF_INT32, 0),
            "DevkitGameID": "",
            "DevkitOverrideAppID": BvdfScalar(BVDF_INT32, 0),
            "LastPlayTime": BvdfScalar(BVDF_INT32, 0),
            "FlatpakAppID": "",
            "tags": {"0": "Galgame_Manager"},
        }

    _atomic_write_bytes(shortcuts_path, dumps_binary_vdf(doc), backup=True)

    config_path = root / "config" / "config.vdf"
    if config_path.is_file():
        cfg_text = config_path.read_text(encoding="utf-8", errors="surrogateescape")
    else:
        cfg_text = ""
    updated_cfg = update_compat_tool_mapping_text(cfg_text, short_appid, proton_compat_name)
    _atomic_write_bytes(
        config_path,
        updated_cfg.encode("utf-8", errors="surrogateescape"),
        backup=True,
    )

    return short_appid, shortcuts_path, config_path


def update_steam_shortcut_fields(
    appid: int,
    *,
    exe_path: Path | None = None,
    icon_path: Path | None = None,
    launch_options: str | None = None,
    steam_root: Path | None = None,
    user_id: str | None = None,
) -> tuple[bool, bool, bool, bool]:
    """Surgically update `Exe`/`StartDir`, `icon`, and/or `LaunchOptions` on an existing non-Steam shortcut.

    Preserves the existing `appid` (explicitly writing it when absent so `compatdata/<appid>`,
    `CompatToolMapping`, saves, and grid art stay bound), `AppName`, tags, and `config.vdf`.

    Returns `(shortcut_found, exe_changed, icon_changed, launch_options_changed)`.
    """
    root = (steam_root or default_steam_root()).expanduser()
    uids = [user_id] if user_id else discover_steam_user_ids(root)
    if not uids:
        return False, False, False, False

    target_appid = appid & 0xFFFFFFFF
    signed_appid = struct.unpack("<i", struct.pack("<I", target_appid))[0]
    exe_field: str | None = None
    start_dir: str | None = None
    if exe_path is not None:
        exe_resolved = safe_resolve(exe_path)
        exe_field = f'"{exe_resolved}"'
        start_dir = f'"{exe_resolved.parent}/"'
    icon_str = str(safe_resolve(icon_path)) if icon_path is not None else None

    found_any = False
    exe_changed = False
    icon_changed = False
    launch_options_changed = False

    for uid in uids:
        shortcuts_path = root / "userdata" / uid / "config" / "shortcuts.vdf"
        if not shortcuts_path.is_file():
            continue
        try:
            doc = loads_binary_vdf(shortcuts_path.read_bytes())
        except (OSError, ValueError):
            continue
        shortcuts = doc.get("shortcuts")
        if not isinstance(shortcuts, dict):
            continue

        changed = False
        for entry in shortcuts.values():
            if not isinstance(entry, dict):
                continue
            if _shortcut_entry_appid(entry) == target_appid:
                found_any = True
                if exe_field is not None and start_dir is not None:
                    if entry.get("Exe") != exe_field or entry.get("StartDir") != start_dir:
                        if _bvdf_get_int(entry.get("appid")) is None:
                            entry["appid"] = BvdfScalar(BVDF_INT32, signed_appid)
                        entry["Exe"] = exe_field
                        entry["StartDir"] = start_dir
                        changed = True
                        exe_changed = True
                if icon_str is not None and entry.get("icon") != icon_str:
                    entry["icon"] = icon_str
                    changed = True
                    icon_changed = True
                if launch_options is not None and str(entry.get("LaunchOptions") or "") != launch_options:
                    entry["LaunchOptions"] = launch_options
                    changed = True
                    launch_options_changed = True
                break

        if changed:
            _atomic_write_bytes(shortcuts_path, dumps_binary_vdf(doc), backup=True)

    return found_any, exe_changed, icon_changed, launch_options_changed


def unregister_non_steam_shortcut(
    *,
    appid: int | None = None,
    app_name: str = "",
    exe_path: Path | None = None,
    game_dir: Path | None = None,
    steam_root: Path | None = None,
) -> tuple[int, list[int]]:
    """Remove matching non-Steam shortcut(s) from all Steam users, plus CompatToolMapping & grid art.

    Returns `(removed_shortcut_count, matched_unsigned_appids)`.
    """
    root = (steam_root or default_steam_root()).expanduser()
    target_appid = (appid & 0xFFFFFFFF) if appid is not None else None

    target_exe = safe_resolve(exe_path) if exe_path is not None else None
    target_dir = safe_resolve(game_dir) if game_dir is not None else None
    target_name = app_name.strip()

    removed_count = 0
    matched_appids: list[int] = []
    if target_appid is not None:
        matched_appids.append(target_appid)

    def _is_under(child: Path | None, parent: Path | None) -> bool:
        return child is not None and parent is not None and is_subpath(child, parent)

    uids = discover_steam_user_ids(root)
    for uid in uids:
        shortcuts_path = root / "userdata" / uid / "config" / "shortcuts.vdf"
        if not shortcuts_path.is_file():
            continue
        try:
            doc = loads_binary_vdf(shortcuts_path.read_bytes())
        except (OSError, ValueError):
            continue
        shortcuts = doc.get("shortcuts")
        if not isinstance(shortcuts, dict):
            continue

        kept_entries: list[dict[str, Any]] = []
        changed = False
        ordered_items = sorted(
            shortcuts.items(),
            key=lambda kv: (0, int(kv[0])) if str(kv[0]).isdigit() else (1, str(kv[0])),
        )
        for _key, entry in ordered_items:
            if not isinstance(entry, dict):
                continue
            raw_exe = _unquote_steam_path(entry.get("Exe"))
            raw_start = _unquote_steam_path(entry.get("StartDir"))
            entry_exe = safe_resolve(raw_exe) if raw_exe is not None else None
            entry_start = safe_resolve(raw_start) if raw_start is not None else None
            entry_name = str(entry.get("AppName") or "").strip()
            entry_appid = _shortcut_entry_appid(entry)

            is_match = False
            if target_appid is not None and entry_appid == target_appid:
                is_match = True
            elif target_exe is not None and entry_exe == target_exe:
                is_match = True
            elif target_dir is not None and (
                _is_under(entry_exe, target_dir) or _is_under(entry_start, target_dir)
            ):
                is_match = True
            elif target_name and entry_name == target_name and target_exe is None and target_dir is None:
                is_match = True

            if is_match:
                changed = True
                removed_count += 1
                if entry_appid is not None and entry_appid not in matched_appids:
                    matched_appids.append(entry_appid)
            else:
                kept_entries.append(entry)

        if changed:
            doc["shortcuts"] = {str(idx): item for idx, item in enumerate(kept_entries)}
            _atomic_write_bytes(shortcuts_path, dumps_binary_vdf(doc), backup=True)

    # Clean up Steam custom grid images for all matched non-Steam AppIDs across every user
    if matched_appids:
        for uid in uids:
            grid_dir = root / "userdata" / uid / "config" / "grid"
            if not grid_dir.is_dir():
                continue
            for aid in matched_appids:
                prefix = str(aid)
                for art in grid_dir.iterdir():
                    if not art.is_file():
                        continue
                    stem = art.stem
                    if stem == prefix or stem.startswith(f"{prefix}_") or stem == f"{prefix}p":
                        try:
                            art.unlink()
                        except OSError:
                            pass

    # Remove CompatToolMapping entries from Steam config.vdf
    config_path = root / "config" / "config.vdf"
    if config_path.is_file() and matched_appids:
        try:
            cfg_text = config_path.read_text(encoding="utf-8", errors="surrogateescape")
            updated_cfg = cfg_text
            for aid in matched_appids:
                updated_cfg = remove_compat_tool_mapping_text(updated_cfg, aid)
            if updated_cfg != cfg_text:
                _atomic_write_bytes(
                    config_path,
                    updated_cfg.encode("utf-8", errors="surrogateescape"),
                    backup=True,
                )
        except OSError:
            pass

    return removed_count, matched_appids


# --- Native Steam library discovery, playtime reading, LaunchOptions & Steam launch ---

_STEAM_NON_GAME_APPIDS = frozenset(
    {
        228980,   # Steamworks Common Redistributables
        1070560,  # Steam Linux Runtime 1.0 (scout)
        1391110,  # Steam Linux Runtime 2.0 (soldier)
        1628350,  # Steam Linux Runtime 3.0 (sniper)
        1493710,  # Proton Experimental
        1887720,  # Proton 7.0
        2348590,  # Proton 8.0
        2805730,  # Proton 9.0
        2180100,  # Proton Hotfix
        1161040,  # Proton 5.0
        1245040,  # Proton 5.0
        1580130,  # Proton 6.3
        1054830,  # Proton 4.2
        1113280,  # Proton 4.11
        858280,   # Proton 3.7
        961940,   # Proton 3.16
        1826330,  # Proton EasyAntiCheat Runtime
    }
)
_STEAM_TOOL_NAME_PREFIXES = (
    "proton ",
    "steam linux runtime",
    "steamworks common redistributables",
    "steam client",
    "steamvr",
)


@dataclass(slots=True)
class SteamPlaytimeInfo:
    """Playtime statistics read from Steam `localconfig.vdf` / `shortcuts.vdf`."""

    playtime_minutes: int = 0
    playtime_2weeks_minutes: int = 0
    last_played: int = 0


@dataclass(slots=True)
class SteamInstalledGame:
    """An installed native Steam game discovered from `appmanifest_*.acf`."""

    appid: int
    name: str
    install_dir: Path
    library_path: Path
    size_on_disk: int = 0
    last_played: int = 0
    playtime_minutes: int = 0
    playtime_2weeks_minutes: int = 0
    cover_portrait: Path | None = None
    header_image: Path | None = None


def discover_steam_library_folders(steam_root: Path | None = None) -> list[Path]:
    """Return all configured Steam library root directories (always including `steam_root`)."""
    root = safe_resolve((steam_root or default_steam_root()).expanduser())
    folders: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        rp = safe_resolve(p.expanduser())
        if rp not in seen and (rp / "steamapps").is_dir():
            seen.add(rp)
            folders.append(rp)

    _add(root)
    for vdf_path in (root / "steamapps" / "libraryfolders.vdf", root / "config" / "libraryfolders.vdf"):
        if not vdf_path.is_file():
            continue
        try:
            text = vdf_path.read_text(encoding="utf-8", errors="surrogateescape")
        except OSError:
            continue
        tokens = _tokenize_tvdf(text)
        roots, _ = _parse_tvdf_block(tokens, 0)
        lf_node = _find_child(roots, "libraryfolders")
        if lf_node is None or not lf_node.children:
            continue
        for child in lf_node.children:
            if child.children is not None:
                path_node = _find_child(child.children, "path")
                if path_node is not None and isinstance(path_node.value, str) and path_node.value.strip():
                    _add(Path(path_node.value.strip()))
            elif isinstance(child.value, str) and child.key.isdigit() and child.value.strip():
                _add(Path(child.value.strip()))
    return folders


def _safe_int(val: str | None, default: int = 0) -> int:
    if not val:
        return default
    try:
        return int(val.strip())
    except ValueError:
        return default


def read_steam_playtime_map(steam_root: Path | None = None) -> dict[int, SteamPlaytimeInfo]:
    """Read per-appid playtime (`Playtime`, `PlaytimeDisconnected`, `Playtime2wks`, `LastPlayed`) from Steam."""
    root = (steam_root or default_steam_root()).expanduser()
    result: dict[int, SteamPlaytimeInfo] = {}

    for uid in discover_steam_user_ids(root):
        lcfg_path = root / "userdata" / uid / "config" / "localconfig.vdf"
        if lcfg_path.is_file():
            try:
                text = lcfg_path.read_text(encoding="utf-8", errors="surrogateescape")
                tokens = _tokenize_tvdf(text)
                roots, _ = _parse_tvdf_block(tokens, 0)
                apps_node = _walk_tvdf(
                    roots, ("UserLocalConfigStore", "Software", "Valve", "Steam", "apps")
                )
                if apps_node is not None and apps_node.children:
                    for app_node in apps_node.children:
                        if not app_node.key.isdigit() or not app_node.children:
                            continue
                        aid = int(app_node.key) & 0xFFFFFFFF
                        pt = _safe_int(getattr(_find_child(app_node.children, "Playtime"), "value", None))
                        pt_disc = _safe_int(
                            getattr(_find_child(app_node.children, "PlaytimeDisconnected"), "value", None)
                        )
                        total_pt = max(0, pt) + max(0, pt_disc)
                        pt2w = _safe_int(getattr(_find_child(app_node.children, "Playtime2wks"), "value", None))
                        lp = _safe_int(getattr(_find_child(app_node.children, "LastPlayed"), "value", None))
                        prev = result.get(aid)
                        if prev is None or total_pt > prev.playtime_minutes or lp > prev.last_played:
                            result[aid] = SteamPlaytimeInfo(
                                playtime_minutes=max(total_pt, prev.playtime_minutes if prev else 0),
                                playtime_2weeks_minutes=max(pt2w, prev.playtime_2weeks_minutes if prev else 0),
                                last_played=max(lp, prev.last_played if prev else 0),
                            )
            except OSError:
                pass

        shortcuts_path = root / "userdata" / uid / "config" / "shortcuts.vdf"
        if shortcuts_path.is_file():
            try:
                doc = loads_binary_vdf(shortcuts_path.read_bytes())
                shortcuts = doc.get("shortcuts")
                if isinstance(shortcuts, dict):
                    for entry in shortcuts.values():
                        if not isinstance(entry, dict):
                            continue
                        aid = _shortcut_entry_appid(entry)
                        lp = _bvdf_get_int(entry.get("LastPlayTime")) or 0
                        if aid is not None and lp > 0:
                            prev = result.get(aid)
                            if prev is None:
                                result[aid] = SteamPlaytimeInfo(last_played=lp)
                            elif lp > prev.last_played:
                                prev.last_played = lp
            except (OSError, ValueError):
                pass

    return result


def _find_librarycache_assets(
    steam_root: Path, appid: int
) -> tuple[Path | None, Path | None, Path | None]:
    """Return `(portrait_cover, wide_hero, wide_header)` from Steam's local `librarycache`, excluding blur assets."""
    cache_root = steam_root / "appcache" / "librarycache"
    if not cache_root.is_dir():
        return None, None, None
    aid = str(appid)
    sub = cache_root / aid

    def _valid_img(p: Path) -> bool:
        try:
            return p.is_file() and p.stat().st_size > 0 and "blur" not in p.name.lower()
        except OSError:
            return False

    portrait_candidates = [
        sub / "library_600x900.jpg",
        sub / "library_capsule.jpg",
        cache_root / f"{aid}_library_600x900.jpg",
        cache_root / f"{aid}_library_capsule.jpg",
    ]
    hero_candidates = [
        sub / "library_hero.jpg",
        cache_root / f"{aid}_library_hero.jpg",
    ]
    header_candidates = [
        sub / "library_header.jpg",
        sub / "header.jpg",
        cache_root / f"{aid}_library_header.jpg",
        cache_root / f"{aid}_header.jpg",
    ]
    portrait = next((p for p in portrait_candidates if _valid_img(p)), None)
    hero = next((p for p in hero_candidates if _valid_img(p)), None)
    header = next((p for p in header_candidates if _valid_img(p)), None)

    if (portrait is None or hero is None or header is None) and sub.is_dir():
        try:
            found_portrait: list[tuple[int, Path]] = []
            found_hero: list[tuple[int, Path]] = []
            found_header: list[tuple[int, Path]] = []
            for p in sorted(sub.rglob("*")):
                if p.suffix.lower() not in (".jpg", ".jpeg", ".png"):
                    continue
                if not _valid_img(p):
                    continue
                name_low = p.name.lower()
                stem_low = p.stem.lower()
                if "600x900" in name_low:
                    found_portrait.append((0 if stem_low == "library_600x900" else 1, p))
                elif "capsule" in name_low:
                    found_portrait.append((2 if stem_low == "library_capsule" else 3, p))
                elif "library_hero" in name_low:
                    found_hero.append((0 if stem_low in ("library_hero_2x", "library_hero") else 1, p))
                elif (
                    "library_header" in name_low
                    or stem_low == "header"
                    or stem_low.startswith("header_")
                ):
                    found_header.append((0 if stem_low in ("library_header", "header") else 1, p))
            if portrait is None and found_portrait:
                found_portrait.sort(key=lambda item: (item[0], str(item[1])))
                portrait = found_portrait[0][1]
            if hero is None and found_hero:
                found_hero.sort(key=lambda item: (item[0], str(item[1])))
                hero = found_hero[0][1]
            if header is None and found_header:
                found_header.sort(key=lambda item: (item[0], str(item[1])))
                header = found_header[0][1]
        except OSError:
            pass
    return portrait, hero, header


def _find_librarycache_images(steam_root: Path, appid: int) -> tuple[Path | None, Path | None]:
    """Return `(portrait_cover, wide_header_or_hero)` from Steam's local `librarycache`."""
    portrait, hero, header = _find_librarycache_assets(steam_root, appid)
    return portrait, (hero or header)


def discover_installed_steam_games(steam_root: Path | None = None) -> list[SteamInstalledGame]:
    """Scan all Steam library folders for installed Steam games (`appmanifest_*.acf`)."""
    root = (steam_root or default_steam_root()).expanduser()
    libraries = discover_steam_library_folders(root)
    if not libraries:
        return []

    playtimes = read_steam_playtime_map(root)
    games: list[SteamInstalledGame] = []
    seen_appids: set[int] = set()

    for lib in libraries:
        steamapps = lib / "steamapps"
        if not steamapps.is_dir():
            continue
        try:
            manifests = sorted(steamapps.glob("appmanifest_*.acf"))
        except OSError:
            continue
        for acf in manifests:
            try:
                text = acf.read_text(encoding="utf-8", errors="surrogateescape")
            except OSError:
                continue
            tokens = _tokenize_tvdf(text)
            roots, _ = _parse_tvdf_block(tokens, 0)
            state = _find_child(roots, "AppState")
            if state is None or not state.children:
                continue
            appid = _safe_int(getattr(_find_child(state.children, "appid"), "value", None))
            name = str(getattr(_find_child(state.children, "name"), "value", "") or "").strip()
            installdir = str(getattr(_find_child(state.children, "installdir"), "value", "") or "").strip()
            if appid <= 0 or appid in seen_appids or appid in _STEAM_NON_GAME_APPIDS:
                continue
            if not name or not installdir:
                continue
            name_low = name.lower()
            if any(name_low.startswith(pref) for pref in _STEAM_TOOL_NAME_PREFIXES):
                continue
            game_path = safe_resolve(steamapps / "common" / installdir)
            if not game_path.is_dir():
                continue
            seen_appids.add(appid)
            size_on_disk = _safe_int(getattr(_find_child(state.children, "SizeOnDisk"), "value", None))
            last_played = _safe_int(getattr(_find_child(state.children, "LastPlayed"), "value", None))
            pt_info = playtimes.get(appid)
            portrait, header = _find_librarycache_images(root, appid)
            games.append(
                SteamInstalledGame(
                    appid=appid,
                    name=name,
                    install_dir=game_path,
                    library_path=lib,
                    size_on_disk=size_on_disk,
                    last_played=max(last_played, pt_info.last_played if pt_info else 0),
                    playtime_minutes=pt_info.playtime_minutes if pt_info else 0,
                    playtime_2weeks_minutes=pt_info.playtime_2weeks_minutes if pt_info else 0,
                    cover_portrait=portrait,
                    header_image=header,
                )
            )

    games.sort(key=lambda g: (g.last_played, g.playtime_minutes, g.name.lower()), reverse=True)
    return games


def find_steam_game_preview_images(
    *,
    steam_appid: int | None = None,
    is_native_steam: bool = False,
    cover_path: str = "",
    preferred_images: list[str | Path] | None = None,
    steam_root: Path | None = None,
    max_images: int = 6,
) -> list[Path]:
    """Collect wide landscape preview images in priority order:

    1. `preferred_images` (cached VNDB screenshots, then official Steam Store screenshots)
    2. Local player gameplay screenshots (`userdata/<uid>/760/remote/<appid>/screenshots`)
    3. Local Steam wide hero/header fallback (when no screenshots exist yet)
    """
    root = (steam_root or default_steam_root()).expanduser()
    results: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path | None, *, require_known_landscape: bool = False) -> None:
        if p is None or len(results) >= max_images:
            return
        name_low = p.name.lower()
        if "blur" in name_low or "600x900" in name_low or "capsule" in name_low:
            return
        try:
            rp = safe_resolve(p)
            if rp in seen or not rp.is_file() or rp.stat().st_size <= 0:
                return
            with rp.open("rb") as fh:
                dims = inspect_image_dimensions(fh.read(65536))
            if dims is not None:
                if dims[0] <= dims[1]:
                    return
            elif require_known_landscape:
                return
            seen.add(rp)
            results.append(rp)
        except OSError:
            pass

    # 1. Priority: cached VNDB & Steam Store screenshots
    for item in preferred_images or []:
        if not item:
            continue
        _add(Path(item), require_known_landscape=True)

    # 2. Local gameplay screenshots taken by the player in Steam
    uids = discover_steam_user_ids(root) if steam_appid is not None else []
    aid_str = str(steam_appid & 0xFFFFFFFF) if steam_appid is not None else ""
    if steam_appid is not None:
        for uid in uids:
            ss_dir = root / "userdata" / uid / "760" / "remote" / aid_str / "screenshots"
            if ss_dir.is_dir():
                try:
                    shots = sorted(
                        (
                            p
                            for p in ss_dir.iterdir()
                            if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png")
                        ),
                        key=lambda p: p.stat().st_mtime,
                        reverse=True,
                    )
                    for shot in shots:
                        _add(shot)
                except OSError:
                    pass

    # 3. Local Steam wide hero / header fallback when no screenshots are available yet
    if not results and steam_appid is not None:
        for uid in uids:
            grid_dir = root / "userdata" / uid / "config" / "grid"
            if grid_dir.is_dir():
                for stem in (f"{aid_str}_hero", aid_str):
                    for ext in (".png", ".jpg", ".jpeg"):
                        _add(grid_dir / f"{stem}{ext}")
        if is_native_steam:
            _portrait, hero, header = _find_librarycache_assets(root, steam_appid)
            _add(hero)
            _add(header)

    if not results and cover_path:
        _add(Path(cover_path), require_known_landscape=True)
    return results


def _is_cunny_launcher_token(raw_token: str, launcher_name: str = "gm-cunny-launch") -> bool:
    cleaned = raw_token.strip().strip('"').strip("'")
    if not cleaned:
        return False
    return Path(cleaned).name == launcher_name


def has_cunny_launcher(
    launch_options: str,
    launcher_path: Path,
    game_id: str,
) -> bool:
    """Return True when `launch_options` already invokes `launcher_path` with `game_id` before `%command%`."""
    tokens = _split_raw_shell_tokens(launch_options or "")
    if "%command%" not in tokens:
        return False
    prefix = tokens[: tokens.index("%command%")]
    target_path = str(launcher_path.expanduser().resolve())
    for idx, tok in enumerate(prefix):
        unq = tok.strip('"').strip("'")
        if unq == target_path or Path(unq).name == launcher_path.name:
            if idx + 1 < len(prefix) and prefix[idx + 1].strip('"').strip("'") == game_id:
                return True
    return False


def apply_cunny_launcher_to_launch_options(
    launch_options: str,
    launcher_path: Path,
    game_id: str,
) -> str:
    """Inject or update `gm-cunny-launch <game_id>` right before `%command%` in Steam LaunchOptions."""
    tokens = _split_raw_shell_tokens(launch_options or "")
    has_command = "%command%" in tokens
    if has_command:
        cmd_idx = tokens.index("%command%")
        prefix = tokens[:cmd_idx]
        suffix = tokens[cmd_idx + 1 :]
    else:
        prefix = []
        suffix = []
        in_args = False
        for tok in tokens:
            if not in_args and _parse_env_assignment(tok) is not None:
                prefix.append(tok)
            else:
                in_args = True
                suffix.append(tok)

    cleaned_prefix: list[str] = []
    i = 0
    while i < len(prefix):
        if _is_cunny_launcher_token(prefix[i], launcher_path.name):
            i += 1
            if i < len(prefix) and _parse_env_assignment(prefix[i]) is None:
                i += 1
            continue
        cleaned_prefix.append(prefix[i])
        i += 1

    launcher_tok = shlex.quote(str(launcher_path.expanduser().resolve()))
    gid_tok = shlex.quote(game_id)
    return " ".join([*cleaned_prefix, launcher_tok, gid_tok, "%command%", *suffix])


def strip_cunny_launcher_from_launch_options(
    launch_options: str,
    launcher_name: str = "gm-cunny-launch",
) -> str:
    """Remove `gm-cunny-launch <game_id>` from a Steam `LaunchOptions` string, preserving user options."""
    tokens = _split_raw_shell_tokens(launch_options or "")
    if not tokens:
        return ""
    if "%command%" in tokens:
        cmd_idx = tokens.index("%command%")
        prefix = tokens[:cmd_idx]
        suffix = tokens[cmd_idx + 1 :]
    else:
        prefix = tokens
        suffix = []

    cleaned_prefix: list[str] = []
    removed = False
    i = 0
    while i < len(prefix):
        if _is_cunny_launcher_token(prefix[i], launcher_name):
            removed = True
            i += 1
            if i < len(prefix) and _parse_env_assignment(prefix[i]) is None:
                i += 1
            continue
        cleaned_prefix.append(prefix[i])
        i += 1

    if not removed:
        return launch_options
    if not cleaned_prefix and not suffix:
        return ""
    if "%command%" in tokens or cleaned_prefix:
        return " ".join([*cleaned_prefix, "%command%", *suffix])
    return " ".join(suffix)


def strip_cunny_launcher_from_all_steam_games(
    *,
    steam_root: Path | None = None,
    launcher_name: str = "gm-cunny-launch",
    port: int = 8080,
) -> int:
    """Remove `gm-cunny-launch` references from Steam shortcuts, localconfig.vdf, and live CEF."""
    root = (steam_root or default_steam_root()).expanduser()
    updated_count = 0
    uids = discover_steam_user_ids(root)

    # 1. Non-Steam shortcuts (disk + live CEF)
    for sc in read_steam_shortcuts(steam_root=root):
        cleaned = strip_cunny_launcher_from_launch_options(sc.launch_options, launcher_name)
        if cleaned != sc.launch_options:
            update_steam_shortcut_fields(
                sc.appid, launch_options=cleaned, steam_root=root, user_id=sc.user_id
            )
            steam_cef_set_launch_options(sc.appid, cleaned, is_native_steam=False, port=port)
            updated_count += 1

    # 2. Native Steam apps in localconfig.vdf (disk + live CEF)
    for uid in uids:
        lcfg_path = root / "userdata" / uid / "config" / "localconfig.vdf"
        if not lcfg_path.is_file():
            continue
        try:
            text = lcfg_path.read_text(encoding="utf-8", errors="surrogateescape")
        except OSError:
            continue
        tokens = _tokenize_tvdf(text)
        roots, _ = _parse_tvdf_block(tokens, 0)
        apps_node = _walk_tvdf(roots, ("UserLocalConfigStore", "Software", "Valve", "Steam", "apps"))
        if apps_node is None or not apps_node.children:
            continue
        modified_text = text
        for app_node in apps_node.children:
            if not app_node.children or not app_node.key.isdigit():
                continue
            lo_node = _find_child(app_node.children, "LaunchOptions")
            if lo_node is None or not isinstance(lo_node.value, str):
                continue
            cleaned = strip_cunny_launcher_from_launch_options(lo_node.value, launcher_name)
            if cleaned != lo_node.value:
                aid = int(app_node.key)
                modified_text = update_localconfig_launch_options_text(modified_text, aid, cleaned)
                steam_cef_set_launch_options(aid, cleaned, is_native_steam=True, port=port)
                updated_count += 1
        if modified_text != text:
            _atomic_write_bytes(
                lcfg_path,
                modified_text.encode("utf-8", errors="surrogateescape"),
                backup=True,
            )
    return updated_count


def parse_custom_launch_options(custom_opts: str) -> tuple[list[str], list[str]]:
    """Split user custom launch options into `(env_tokens, arg_tokens)`."""
    tokens = _split_raw_shell_tokens(custom_opts or "")
    env_tokens: list[str] = []
    arg_tokens: list[str] = []
    seen_command = False
    for tok in tokens:
        if tok == "%command%":
            seen_command = True
            continue
        if not seen_command and _parse_env_assignment(tok) is not None:
            env_tokens.append(tok)
        else:
            arg_tokens.append(tok)
    return env_tokens, arg_tokens


def compose_game_launch_options(
    existing_launch_options: str,
    *,
    launcher_path: Path | None = None,
    game_id: str = "",
    launch_locale: str = "",
    wined3d_mode: str = "auto",
    custom_launch_options: str = "",
) -> str:
    """Build a clean Steam `LaunchOptions` string combining locale, WineD3D, custom options, and CuNNy."""
    tokens = _split_raw_shell_tokens(existing_launch_options or "")
    if "%command%" in tokens:
        cmd_idx = tokens.index("%command%")
        prefix = tokens[:cmd_idx]
    else:
        prefix = [t for t in tokens if _parse_env_assignment(t) is not None]

    # Preserve Steam-managed environment prefixes (STEAM_COMPAT_DATA_PATH, STEAM_COMPAT_MOUNTS)
    # and any disc-mount wrapper script while replacing managed locale / WineD3D / launcher / custom tokens.
    preserved_env: list[str] = []
    preserved_wrappers: list[str] = []
    i = 0
    while i < len(prefix):
        tok = prefix[i]
        if launcher_path is not None and _is_cunny_launcher_token(tok, launcher_path.name):
            i += 1
            if i < len(prefix) and _parse_env_assignment(prefix[i]) is None:
                i += 1
            continue
        kv = _parse_env_assignment(tok)
        if kv is not None:
            key = kv[0]
            if key in ("STEAM_COMPAT_DATA_PATH", "STEAM_COMPAT_MOUNTS"):
                preserved_env.append(tok)
        else:
            unq = tok.strip('"').strip("'")
            if unq.endswith(".sh") and Path(unq).parent.name == "wrappers":
                preserved_wrappers.append(tok)
        i += 1

    out_prefix: list[str] = list(preserved_env)
    clean_loc = (launch_locale or "").strip()
    if clean_loc:
        out_prefix.append(f"HOST_LC_ALL={clean_loc}")
        out_prefix.append(f"LANG={clean_loc}")

    w_mode = (wined3d_mode or "auto").strip().lower()
    if w_mode in ("on", "1", "true"):
        out_prefix.append("PROTON_USE_WINED3D=1")

    custom_env, custom_args = parse_custom_launch_options(custom_launch_options)
    seen_keys = {
        kv[0]
        for tok in out_prefix
        for kv in (_parse_env_assignment(tok),)
        if kv is not None
    }
    for tok in custom_env:
        kv = _parse_env_assignment(tok)
        if kv is None:
            continue
        key = kv[0]
        if key in seen_keys:
            out_prefix = [
                existing
                for existing in out_prefix
                if (_parse_env_assignment(existing) or ("", ""))[0] != key
            ]
        out_prefix.append(tok)
        seen_keys.add(key)

    out_prefix.extend(preserved_wrappers)
    if launcher_path is not None and game_id:
        out_prefix.append(shlex.quote(str(launcher_path.expanduser().resolve())))
        out_prefix.append(shlex.quote(game_id))

    if not out_prefix and not custom_args:
        return ""
    return " ".join([*out_prefix, "%command%", *custom_args])


def update_steam_compat_tool_mapping(
    appid: int,
    compat_tool: str,
    *,
    steam_root: Path | None = None,
) -> bool:
    """Persist `CompatToolMapping/<appid>` in Steam's `config/config.vdf` (remove when empty)."""
    root = (steam_root or default_steam_root()).expanduser()
    cfg_path = root / "config" / "config.vdf"
    if not cfg_path.is_file():
        return False
    try:
        text = cfg_path.read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return False
    aid = int(appid) & 0xFFFFFFFF
    clean_tool = (compat_tool or "").strip()
    if clean_tool:
        updated = update_compat_tool_mapping_text(text, aid, clean_tool)
    else:
        updated = remove_compat_tool_mapping_text(text, aid)
    if updated != text:
        _atomic_write_bytes(
            cfg_path,
            updated.encode("utf-8", errors="surrogateescape"),
            backup=True,
        )
        return True
    return False


def read_steam_app_launch_options(
    appid: int,
    *,
    steam_root: Path | None = None,
    user_id: str | None = None,
) -> str:
    """Read `LaunchOptions` for a native Steam app from `userdata/<uid>/config/localconfig.vdf`."""
    root = (steam_root or default_steam_root()).expanduser()
    uids = [user_id] if user_id else discover_steam_user_ids(root)
    aid_str = str(appid & 0xFFFFFFFF)
    for uid in uids:
        lcfg_path = root / "userdata" / uid / "config" / "localconfig.vdf"
        if not lcfg_path.is_file():
            continue
        try:
            text = lcfg_path.read_text(encoding="utf-8", errors="surrogateescape")
        except OSError:
            continue
        tokens = _tokenize_tvdf(text)
        roots, _ = _parse_tvdf_block(tokens, 0)
        app_node = _walk_tvdf(
            roots, ("UserLocalConfigStore", "Software", "Valve", "Steam", "apps", aid_str)
        )
        if app_node is not None and app_node.children:
            lo_node = _find_child(app_node.children, "LaunchOptions")
            if lo_node is not None and isinstance(lo_node.value, str):
                return lo_node.value
    return ""


def update_localconfig_launch_options_text(
    localconfig_text: str,
    appid: int,
    launch_options: str,
) -> str:
    """Surgically set `UserLocalConfigStore/Software/Valve/Steam/apps/<appid>/LaunchOptions`."""
    appid_str = str(appid & 0xFFFFFFFF)
    escaped_lo = _escape_tvdf(launch_options)
    tokens = _tokenize_tvdf(localconfig_text)
    roots, _ = _parse_tvdf_block(tokens, 0)

    lo_line = f'\t\t\t\t\t\t"LaunchOptions"\t\t"{escaped_lo}"\n'
    app_block = (
        f'\t\t\t\t\t"{appid_str}"\n'
        f"\t\t\t\t\t{{\n"
        f"{lo_line}"
        f"\t\t\t\t\t}}\n"
    )

    apps_node = _walk_tvdf(roots, ("UserLocalConfigStore", "Software", "Valve", "Steam", "apps"))
    if apps_node is not None and apps_node.children is not None and apps_node.rbrace_pos != -1:
        app_node = _find_child(apps_node.children, appid_str)
        if app_node is not None and app_node.children is not None and app_node.rbrace_pos != -1:
            existing_lo = _find_child(app_node.children, "LaunchOptions")
            if existing_lo is not None:
                rs, re_ = _tvdf_line_span(localconfig_text, existing_lo)
                return localconfig_text[:rs] + lo_line + localconfig_text[re_:]
            return _insert_tvdf_block(localconfig_text, app_node, lo_line)
        return _insert_tvdf_block(localconfig_text, apps_node, app_block)

    steam_node = _walk_tvdf(roots, ("UserLocalConfigStore", "Software", "Valve", "Steam"))
    apps_block = '\t\t\t\t"apps"\n\t\t\t\t{\n' + app_block + "\t\t\t\t}\n"
    if steam_node is not None and steam_node.rbrace_pos != -1:
        return _insert_tvdf_block(localconfig_text, steam_node, apps_block)

    return (
        '"UserLocalConfigStore"\n{\n'
        '\t"Software"\n\t{\n'
        '\t\t"Valve"\n\t\t{\n'
        '\t\t\t"Steam"\n\t\t\t{\n'
        + apps_block
        + "\t\t\t}\n\t\t}\n\t}\n}\n"
    )


def update_steam_app_launch_options(
    appid: int,
    launch_options: str,
    *,
    steam_root: Path | None = None,
    user_id: str | None = None,
) -> bool:
    """Update `LaunchOptions` for a native Steam app in `localconfig.vdf`; return True if modified."""
    root = (steam_root or default_steam_root()).expanduser()
    uids = [user_id] if user_id else discover_steam_user_ids(root)
    if not uids:
        return False
    modified = False
    for uid in uids:
        lcfg_path = root / "userdata" / uid / "config" / "localconfig.vdf"
        if lcfg_path.is_file():
            try:
                text = lcfg_path.read_text(encoding="utf-8", errors="surrogateescape")
            except OSError:
                continue
        else:
            text = ""
        updated = update_localconfig_launch_options_text(text, appid, launch_options)
        if updated != text:
            _atomic_write_bytes(
                lcfg_path,
                updated.encode("utf-8", errors="surrogateescape"),
                backup=True,
            )
            modified = True
    return modified


def compute_steam_rungameid(appid: int, *, is_native_steam: bool) -> str:
    """Compute the `steam://rungameid/<id>` argument for a native Steam game or non-Steam shortcut."""
    if is_native_steam:
        return str(int(appid))
    gameid64 = ((int(appid) & 0xFFFFFFFF) << 32) | 0x02000000
    return str(gameid64)


def launch_via_steam(rungameid: str, *, steam_root: Path | None = None) -> bool:
    """Launch a game through the Steam client via `steam://rungameid/<id>`."""
    steam_bin = _find_steam_bin(steam_root)
    if not steam_bin:
        return False
    env = sanitized_env()
    try:
        subprocess.Popen(
            [steam_bin, f"steam://rungameid/{rungameid}"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except OSError:
        return False


# --- Live Steam Client CEF integration (updates LaunchOptions without restarting Steam) ---


def _ws_send_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
    mask = os.urandom(4)
    header = bytearray([0x80 | (opcode & 0x0F)])
    n = len(payload)
    if n < 126:
        header.append(0x80 | n)
    elif n < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", n))
    header.extend(mask)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def _ws_recv_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise EOFError("WebSocket closed unexpectedly")
        buf.extend(chunk)
    return bytes(buf)


def _ws_recv_message(sock: socket.socket) -> str | None:
    fragments: list[bytes] = []
    while True:
        b1, b2 = _ws_recv_exact(sock, 2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", _ws_recv_exact(sock, 2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _ws_recv_exact(sock, 8))[0]
        mask_key = _ws_recv_exact(sock, 4) if masked else b""
        data = _ws_recv_exact(sock, length) if length else b""
        if masked:
            data = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))
        if opcode == 0x8:  # Close
            return None
        if opcode == 0x9:  # Ping -> Pong
            _ws_send_frame(sock, 0xA, data)
            continue
        if opcode == 0xA:  # Pong
            continue
        if opcode in (0x0, 0x1):
            fragments.append(data)
            if fin:
                return b"".join(fragments).decode("utf-8", errors="replace")


def _steam_cef_find_ws_url(*, port: int = 8080, timeout: float = 1.5) -> str | None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/json", timeout=timeout) as resp:
            pages = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None
    if not isinstance(pages, list):
        return None

    for pred in (
        lambda p: p.get("title") == "SharedJSContext",
        lambda p: str(p.get("url") or "").startswith("https://steamloopback.host/"),
        lambda p: p.get("type") == "page",
    ):
        for item in pages:
            if isinstance(item, dict) and pred(item):
                ws_url = item.get("webSocketDebuggerUrl")
                if isinstance(ws_url, str) and ws_url.startswith("ws://"):
                    return ws_url
    return None


def _steam_cef_eval(
    expression: str,
    *,
    port: int = 8080,
    timeout: float = 3.0,
) -> tuple[bool, Any]:
    """Evaluate a JS expression in Steam's SharedJSContext via local CEF DevTools."""
    ws_url = _steam_cef_find_ws_url(port=port, timeout=min(1.5, timeout))
    if not ws_url:
        return False, None
    parsed = urlparse(ws_url)
    host = parsed.hostname or "127.0.0.1"
    ws_port = parsed.port or port
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    sock: socket.socket | None = None
    try:
        sock = socket.create_connection((host, ws_port), timeout=timeout)
        sock.settimeout(timeout)
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{ws_port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(handshake.encode("ascii"))
        resp_buf = bytearray()
        while b"\r\n\r\n" not in resp_buf:
            chunk = sock.recv(4096)
            if not chunk:
                return False, None
            resp_buf.extend(chunk)
        if b" 101 " not in bytes(resp_buf).split(b"\r\n", 1)[0]:
            return False, None

        req_payload = json.dumps(
            {
                "id": 1,
                "method": "Runtime.evaluate",
                "params": {
                    "expression": expression,
                    "awaitPromise": True,
                    "returnByValue": True,
                },
            }
        ).encode("utf-8")
        _ws_send_frame(sock, 0x1, req_payload)

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw = _ws_recv_message(sock)
            if raw is None:
                return False, None
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if not isinstance(msg, dict) or msg.get("id") != 1:
                continue
            result = msg.get("result")
            if not isinstance(result, dict) or "exceptionDetails" in result:
                return False, None
            val_obj = result.get("result")
            if isinstance(val_obj, dict):
                return True, val_obj.get("value")
            return True, None
        return False, None
    except Exception:
        return False, None
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def steam_cef_get_launch_options(
    appid: int,
    *,
    port: int = 8080,
    timeout: float = 2.0,
) -> str | None:
    """Read live in-memory `LaunchOptions` from a running Steam client, or None if unavailable."""
    aid = int(appid) & 0xFFFFFFFF
    js = f"""(async () => {{
  if (typeof SteamClient === "undefined" || !SteamClient?.Apps?.RegisterForAppDetails) return null;
  return await new Promise((resolve) => {{
    let done = false;
    let handle = null;
    const finish = (val) => {{
      if (done) return;
      done = true;
      try {{ handle && handle.unregister && handle.unregister(); }} catch {{}}
      resolve(val);
    }};
    try {{
      handle = SteamClient.Apps.RegisterForAppDetails({aid}, (d) => {{
        if (d && typeof d.strLaunchOptions === "string") {{
          finish(d.strLaunchOptions);
        }} else if (d) {{
          finish("");
        }}
      }});
    }} catch {{
      finish(null);
    }}
    setTimeout(() => finish(null), 1200);
  }});
}})()"""
    ok, val = _steam_cef_eval(js, port=port, timeout=timeout)
    if ok and isinstance(val, str):
        return val
    return None


def steam_cef_set_launch_options(
    appid: int,
    launch_options: str,
    *,
    is_native_steam: bool,
    port: int = 8080,
    timeout: float = 3.0,
) -> bool:
    """Update `LaunchOptions` live in a running Steam client without restarting Steam."""
    aid = int(appid) & 0xFFFFFFFF
    lo_json = json.dumps(launch_options)
    native_js = "true" if is_native_steam else "false"
    js = f"""(async () => {{
  if (typeof SteamClient === "undefined" || !SteamClient?.Apps) return false;
  const apps = SteamClient.Apps;
  const aid = {aid};
  const target = {lo_json};
  const isNative = {native_js};
  try {{
    if (isNative) {{
      if (typeof apps.SetAppLaunchOptions !== "function") return false;
      apps.SetAppLaunchOptions(aid, target);
    }} else if (typeof apps.SetShortcutLaunchOptions === "function") {{
      apps.SetShortcutLaunchOptions(aid, target);
    }} else if (typeof apps.SetAppLaunchOptions === "function") {{
      apps.SetAppLaunchOptions(aid, target);
    }} else {{
      return false;
    }}
  }} catch {{
    return false;
  }}
  if (typeof apps.RegisterForAppDetails !== "function") return true;
  return await new Promise((resolve) => {{
    let done = false;
    let handle = null;
    const finish = (v) => {{
      if (done) return;
      done = true;
      try {{ handle && handle.unregister && handle.unregister(); }} catch {{}}
      resolve(v);
    }};
    try {{
      handle = apps.RegisterForAppDetails(aid, (d) => {{
        if (d && d.strLaunchOptions === target) {{
          finish(true);
        }}
      }});
    }} catch {{
      finish(true);
    }}
    setTimeout(() => finish(false), 1200);
  }});
}})()"""
    ok, val = _steam_cef_eval(js, port=port, timeout=timeout)
    return bool(ok and val is True)


def steam_cef_add_shortcut(
    app_name: str,
    exe_path: Path,
    start_dir: Path | None,
    launch_options: str,
    *,
    compat_tool: str = "",
    port: int = 8080,
    timeout: float = 3.0,
) -> int | None:
    """Register a non-Steam shortcut live in a running Steam client without restarting Steam."""
    exe_str = str(exe_path.expanduser().resolve())
    start_str = str((start_dir or exe_path.parent).expanduser().resolve())
    js = f"""(async () => {{
  if (typeof SteamClient === "undefined" || !SteamClient?.Apps?.AddShortcut) return null;
  const apps = SteamClient.Apps;
  try {{
    const aid = await apps.AddShortcut({json.dumps(app_name)}, {json.dumps(exe_str)}, {json.dumps(start_str)}, {json.dumps(launch_options)});
    if (typeof aid !== "number" || aid <= 0) return null;
    if ({json.dumps(launch_options)} && typeof apps.SetShortcutLaunchOptions === "function") {{
      try {{ apps.SetShortcutLaunchOptions(aid, {json.dumps(launch_options)}); }} catch {{}}
    }}
    if ({json.dumps(compat_tool)} && typeof apps.SpecifyCompatTool === "function") {{
      try {{ apps.SpecifyCompatTool(aid, {json.dumps(compat_tool)}); }} catch {{}}
    }}
    return aid >>> 0;
  }} catch {{
    return null;
  }}
}})()"""
    ok, val = _steam_cef_eval(js, port=port, timeout=timeout)
    if ok and isinstance(val, int) and val > 0:
        return val & 0xFFFFFFFF
    return None


def steam_cef_get_compat_tool(
    appid: int,
    *,
    port: int = 8080,
    timeout: float = 2.0,
) -> str | None:
    """Read live in-memory `strCompatToolName` from a running Steam client, or None if unavailable."""
    aid = int(appid) & 0xFFFFFFFF
    js = f"""(async () => {{
  if (typeof SteamClient === "undefined" || !SteamClient?.Apps?.RegisterForAppDetails) return null;
  return await new Promise((resolve) => {{
    let done = false;
    let handle = null;
    const finish = (val) => {{
      if (done) return;
      done = true;
      try {{ handle && handle.unregister && handle.unregister(); }} catch {{}}
      resolve(val);
    }};
    try {{
      handle = SteamClient.Apps.RegisterForAppDetails({aid}, (d) => {{
        if (d) finish(typeof d.strCompatToolName === "string" ? d.strCompatToolName : "");
      }});
    }} catch {{
      finish(null);
    }}
    setTimeout(() => finish(null), 1200);
  }});
}})()"""
    ok, val = _steam_cef_eval(js, port=port, timeout=timeout)
    if ok and isinstance(val, str):
        return val
    return None


def steam_cef_set_compat_tool(
    appid: int,
    compat_tool: str,
    *,
    port: int = 8080,
    timeout: float = 3.0,
) -> bool:
    """Update Proton compatibility tool live in a running Steam client without restarting Steam."""
    aid = int(appid) & 0xFFFFFFFF
    target = (compat_tool or "").strip()
    target_js = json.dumps(target)
    js = f"""(async () => {{
  if (typeof SteamClient === "undefined" || !SteamClient?.Apps?.SpecifyCompatTool) return false;
  const apps = SteamClient.Apps;
  const aid = {aid};
  const target = {target_js};
  try {{
    apps.SpecifyCompatTool(aid, target);
  }} catch {{
    return false;
  }}
  if (typeof apps.RegisterForAppDetails !== "function") return true;
  return await new Promise((resolve) => {{
    let done = false;
    let handle = null;
    const finish = (v) => {{
      if (done) return;
      done = true;
      try {{ handle && handle.unregister && handle.unregister(); }} catch {{}}
      resolve(v);
    }};
    try {{
      handle = apps.RegisterForAppDetails(aid, (d) => {{
        if (d && (d.strCompatToolName || "") === target) {{
          finish(true);
        }}
      }});
    }} catch {{
      finish(true);
    }}
    setTimeout(() => finish(false), 1200);
  }});
}})()"""
    ok, val = _steam_cef_eval(js, port=port, timeout=timeout)
    return bool(ok and val is True)


def steam_cef_set_shortcut_exe(
    appid: int,
    exe_path: Path,
    *,
    start_dir: Path | None = None,
    port: int = 8080,
    timeout: float = 3.0,
) -> bool:
    """Update a non-Steam shortcut's target `.exe` (and start dir) live via Steam CEF."""
    aid = int(appid) & 0xFFFFFFFF
    exe_str = str(exe_path.expanduser().resolve())
    start_str = str((start_dir or exe_path.parent).expanduser().resolve())
    js = f"""(async () => {{
  if (typeof SteamClient === "undefined" || !SteamClient?.Apps?.SetShortcutExe) return false;
  const apps = SteamClient.Apps;
  try {{
    apps.SetShortcutExe({aid}, {json.dumps(exe_str)});
    if (typeof apps.SetShortcutStartDir === "function") {{
      apps.SetShortcutStartDir({aid}, {json.dumps(start_str)});
    }}
    return true;
  }} catch {{
    return false;
  }}
}})()"""
    ok, val = _steam_cef_eval(js, port=port, timeout=timeout)
    return bool(ok and val is True)


def ensure_live_steam_compat_tool(
    appid: int,
    compat_tool: str,
    *,
    steam_root: Path | None = None,
    port: int = 8080,
) -> tuple[bool, bool]:
    """Sync Proton compatibility tool to Steam live via CEF (no restart), falling back to `config.vdf`.

    Returns `(live_ready, wrote_vdf)`.
    """
    clean_tool = (compat_tool or "").strip()
    live_cur = steam_cef_get_compat_tool(appid, port=port)
    if live_cur is not None:
        if live_cur == clean_tool:
            return True, False
        if steam_cef_set_compat_tool(appid, clean_tool, port=port):
            return True, False
    wrote = update_steam_compat_tool_mapping(appid, clean_tool, steam_root=steam_root)
    return False, wrote


def ensure_live_steam_game_launch_options(
    appid: int,
    *,
    is_native_steam: bool,
    launcher_path: Path | None = None,
    game_id: str = "",
    launch_locale: str = "",
    wined3d_mode: str = "auto",
    custom_launch_options: str = "",
    steam_root: Path | None = None,
    user_id: str | None = None,
    port: int = 8080,
) -> tuple[bool, bool, str]:
    """Apply full game LaunchOptions (locale, WineD3D, custom args, CuNNy) live to Steam without restart.

    Returns `(live_ready, wrote_vdf, final_launch_options)`.
    """
    live_lo = steam_cef_get_launch_options(appid, port=port)
    if live_lo is not None:
        new_lo = compose_game_launch_options(
            live_lo,
            launcher_path=launcher_path,
            game_id=game_id,
            launch_locale=launch_locale,
            wined3d_mode=wined3d_mode,
            custom_launch_options=custom_launch_options,
        )
        if new_lo == live_lo:
            return True, False, new_lo
        if steam_cef_set_launch_options(
            appid, new_lo, is_native_steam=is_native_steam, port=port
        ):
            return True, False, new_lo

    if is_native_steam:
        cur_lo = read_steam_app_launch_options(appid, steam_root=steam_root, user_id=user_id)
        new_lo = compose_game_launch_options(
            cur_lo,
            launcher_path=launcher_path,
            game_id=game_id,
            launch_locale=launch_locale,
            wined3d_mode=wined3d_mode,
            custom_launch_options=custom_launch_options,
        )
        wrote = False
        if new_lo != cur_lo:
            wrote = update_steam_app_launch_options(
                appid, new_lo, steam_root=steam_root, user_id=user_id
            )
        return False, wrote, new_lo

    shortcuts = read_steam_shortcuts(steam_root=steam_root, user_id=user_id)
    matched_sc = next((sc for sc in shortcuts if sc.appid == (appid & 0xFFFFFFFF)), None)
    cur_lo = matched_sc.launch_options if matched_sc is not None else ""
    new_lo = compose_game_launch_options(
        cur_lo,
        launcher_path=launcher_path,
        game_id=game_id,
        launch_locale=launch_locale,
        wined3d_mode=wined3d_mode,
        custom_launch_options=custom_launch_options,
    )
    wrote = False
    if matched_sc is not None and new_lo != cur_lo:
        _found, _exe_c, _icon_c, wrote = update_steam_shortcut_fields(
            appid, launch_options=new_lo, steam_root=steam_root, user_id=user_id
        )
    return False, wrote, new_lo


def steam_cef_is_app_running(
    appid: int,
    *,
    port: int = 8080,
    timeout: float = 1.5,
) -> bool | None:
    """Return True/False if Steam CEF reports `appid` as running/launching, or None if unavailable."""
    aid = int(appid) & 0xFFFFFFFF
    js = f"""(async () => {{
  const aid = {aid};
  if (typeof appStore !== "undefined" && typeof appStore.GetAppOverviewByAppID === "function") {{
    try {{
      const ov = appStore.GetAppOverviewByAppID(aid);
      if (ov) {{
        if (typeof ov.BIsRunning === "function" && ov.BIsRunning()) return true;
        const st = Number(ov.display_status);
        // Steam display_status: 1=Launching, 4=Running, 35=Updating/Preparing before launch
        if (st === 1 || st === 4) return true;
        return false;
      }}
    }} catch {{}}
  }}
  return null;
}})()"""
    ok, val = _steam_cef_eval(js, port=port, timeout=timeout)
    if ok and isinstance(val, bool):
        return val
    return None


def is_steam_game_process_running(appid: int | None, *, exe_name: str = "") -> bool:
    """Fast local `/proc` check for a running Steam/Proton game matching `appid` or `exe_name`."""
    aid_str = str(int(appid) & 0xFFFFFFFF) if appid is not None else ""
    exe_low = (exe_name or "").strip().lower()
    if not aid_str and not exe_low:
        return False
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return False
    my_pid = str(os.getpid())
    env_markers = (
        f"SteamAppId={aid_str}".encode("ascii"),
        f"STEAM_COMPAT_APP_ID={aid_str}".encode("ascii"),
    ) if aid_str else ()
    reaper_marker = f"AppId={aid_str}".encode("ascii") if aid_str else b""
    try:
        entries = os.listdir("/proc")
    except OSError:
        return False
    for pid in entries:
        if not pid.isdigit() or pid == my_pid:
            continue
        pdir = proc_root / pid
        try:
            cmd_raw = (pdir / "cmdline").read_bytes()
        except OSError:
            continue
        if not cmd_raw:
            continue
        if reaper_marker and b"SteamLaunch" in cmd_raw and reaper_marker in cmd_raw:
            return True
        if exe_low and exe_low.encode("utf-8", "ignore") in cmd_raw.lower():
            # Confirm it is a Windows/Wine/Proton game process rather than a shell helper or editor.
            if b".exe" in cmd_raw.lower():
                return True
        if env_markers:
            try:
                env_raw = (pdir / "environ").read_bytes()
            except OSError:
                continue
            if any(m in env_raw for m in env_markers):
                if b"reaper" in cmd_raw or b"proton" in cmd_raw.lower() or b".exe" in cmd_raw.lower() or b"gm-cunny-launch" in cmd_raw:
                    return True
    return False


def ensure_live_steam_launch_options(
    appid: int,
    launcher_path: Path,
    game_id: str,
    *,
    is_native_steam: bool,
    steam_root: Path | None = None,
    user_id: str | None = None,
    port: int = 8080,
) -> tuple[bool, bool]:
    """Ensure `gm-cunny-launch <game_id>` is active in Steam LaunchOptions.

    When Steam is running with CEF debugging enabled (default on SteamOS), updates
    Steam's in-memory LaunchOptions directly so upscaling takes effect immediately
    without restarting Steam. Falls back to editing `localconfig.vdf` / `shortcuts.vdf`
    on disk otherwise.

    Returns `(live_ready, wrote_vdf)`.
    """
    live_lo = steam_cef_get_launch_options(appid, port=port)
    if live_lo is not None:
        if has_cunny_launcher(live_lo, launcher_path, game_id):
            return True, False
        new_lo = apply_cunny_launcher_to_launch_options(live_lo, launcher_path, game_id)
        if steam_cef_set_launch_options(
            appid, new_lo, is_native_steam=is_native_steam, port=port
        ):
            return True, False

    if is_native_steam:
        cur_lo = read_steam_app_launch_options(appid, steam_root=steam_root, user_id=user_id)
        if not has_cunny_launcher(cur_lo, launcher_path, game_id):
            new_lo = apply_cunny_launcher_to_launch_options(cur_lo, launcher_path, game_id)
            update_steam_app_launch_options(
                appid, new_lo, steam_root=steam_root, user_id=user_id
            )
            return False, True
        return False, False

    shortcuts = read_steam_shortcuts(steam_root=steam_root, user_id=user_id)
    matched_sc = next((sc for sc in shortcuts if sc.appid == (appid & 0xFFFFFFFF)), None)
    if matched_sc is not None and not has_cunny_launcher(
        matched_sc.launch_options, launcher_path, game_id
    ):
        new_lo = apply_cunny_launcher_to_launch_options(
            matched_sc.launch_options, launcher_path, game_id
        )
        update_steam_shortcut_fields(
            appid, launch_options=new_lo, steam_root=steam_root, user_id=user_id
        )
        return False, True
    return False, False


def steam_cef_read_playtime_map(
    appids: list[int],
    *,
    port: int = 8080,
    timeout: float = 3.5,
) -> dict[int, SteamPlaytimeInfo]:
    """Read live Steam playtime (including non-Steam shortcuts via `RegisterForAppDetails`) from CEF."""
    unique_ids = sorted({int(a) & 0xFFFFFFFF for a in appids if a is not None})
    if not unique_ids:
        return {}
    js = f"""(async () => {{
  const ids = {json.dumps(unique_ids)};
  const out = [];
  const hasAppStore = typeof appStore !== "undefined" && typeof appStore.GetAppOverviewByAppID === "function";
  const hasDetails = typeof SteamClient !== "undefined" && typeof SteamClient?.Apps?.RegisterForAppDetails === "function";
  for (const id of ids) {{
    let forever = 0;
    let twoWeeks = 0;
    let lastPlayed = 0;
    if (hasAppStore) {{
      try {{
        const ov = appStore.GetAppOverviewByAppID(id);
        if (ov) {{
          forever = Math.max(forever, Number(ov.minutes_playtime_forever) || 0);
          twoWeeks = Math.max(twoWeeks, Number(ov.minutes_playtime_last_two_weeks) || 0);
          lastPlayed = Math.max(lastPlayed, Number(ov.rt_last_time_played) || 0);
        }}
      }} catch {{}}
    }}
    if (hasDetails) {{
      const d = await new Promise((resolve) => {{
        let done = false;
        let handle = null;
        const finish = (v) => {{
          if (done) return;
          done = true;
          try {{ handle && handle.unregister && handle.unregister(); }} catch {{}}
          resolve(v);
        }};
        try {{
          handle = SteamClient.Apps.RegisterForAppDetails(id, (info) => {{
            if (info) finish(info);
          }});
        }} catch {{
          finish(null);
        }}
        setTimeout(() => finish(null), 500);
      }});
      if (d) {{
        forever = Math.max(forever, Number(d.nPlaytimeForever) || 0);
        lastPlayed = Math.max(lastPlayed, Number(d.rtLastTimePlayed) || 0);
      }}
    }}
    if (forever > 0 || twoWeeks > 0 || lastPlayed > 0) {{
      out.push({{ id, forever: Math.floor(forever), twoWeeks: Math.floor(twoWeeks), lastPlayed: Math.floor(lastPlayed) }});
    }}
  }}
  return out;
}})()"""
    ok, val = _steam_cef_eval(js, port=port, timeout=timeout)
    if not ok or not isinstance(val, list):
        return {}
    result: dict[int, SteamPlaytimeInfo] = {}
    for item in val:
        if not isinstance(item, dict):
            continue
        try:
            aid = int(item["id"]) & 0xFFFFFFFF
            result[aid] = SteamPlaytimeInfo(
                playtime_minutes=max(0, int(item.get("forever") or 0)),
                playtime_2weeks_minutes=max(0, int(item.get("twoWeeks") or 0)),
                last_played=max(0, int(item.get("lastPlayed") or 0)),
            )
        except (KeyError, TypeError, ValueError):
            continue
    return result


def read_live_steam_playtime_map(
    appids: list[int] | None = None,
    *,
    steam_root: Path | None = None,
    port: int = 8080,
) -> dict[int, SteamPlaytimeInfo]:
    """Read Steam playtime from VDF and enrich with live Steam CEF data (accurate for non-Steam shortcuts)."""
    merged = read_steam_playtime_map(steam_root)
    if appids and steam_root is None and is_steam_running():
        live = steam_cef_read_playtime_map(appids, port=port)
        for aid, info in live.items():
            prev = merged.get(aid)
            if prev is None:
                merged[aid] = info
            else:
                merged[aid] = SteamPlaytimeInfo(
                    playtime_minutes=max(prev.playtime_minutes, info.playtime_minutes),
                    playtime_2weeks_minutes=max(
                        prev.playtime_2weeks_minutes, info.playtime_2weeks_minutes
                    ),
                    last_played=max(prev.last_played, info.last_played),
                )
    return merged
