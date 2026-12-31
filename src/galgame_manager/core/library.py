"""Persistent metadata library of games installed by Galgame_Manager."""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
import shutil
import sys
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path

from ..config import cache_dir, data_dir, default_prefixes_dir, default_steam_root
from .models import ManagedGame, text_matches_language
from .prefix import (
    PROTECTED_WIN_DIRS,
    _score_exe_candidate,
    locate_proton_game_dir,
    resolve_wineprefix,
)
from .cunny import ensure_cunny_steam_launcher
from .steam import (
    SteamInstalledGame,
    SteamShortcutInfo,
    apply_cunny_launcher_to_launch_options,
    compute_shortcut_appid,
    detect_launch_options_locale,
    ensure_live_steam_launch_options,
    has_cunny_launcher,
    is_steam_running,
    read_compat_tool_mappings,
    read_steam_app_launch_options,
    read_steam_shortcuts,
    relaunch_steam,
    shutdown_steam,
    steam_restart_guard,
    unregister_non_steam_shortcut,
    update_steam_app_launch_options,
)
from .utils import atomic_write_text, is_subpath, safe_resolve

_MANAGED_GAME_FIELDS = {f.name for f in fields(ManagedGame)}
_LIBRARY_LOCK = threading.RLock()

SLUG_INVALID_RE = re.compile(r"[^\w\-]+", re.UNICODE)
FOLDER_INVALID_RE = re.compile(r'[/\\:*?"<>|\x00-\x1f]+')
LEGACY_PREFIX_SKIP_DIRS = {
    "windows",
    "winnt",
    "users",
    "programdata",
    "common files",
    "internet explorer",
    "windows media player",
    "windows nt",
    "installshield installation information",
    "steam",
}


def _parse_launch_option_env(launch_options: str) -> tuple[Path | None, str, str, bool]:
    """Return `(custom_compat_dir, wrapper_script, launch_locale, use_wined3d)`."""
    custom_compat: Path | None = None
    wrapper_script = ""
    launch_locale = detect_launch_options_locale(launch_options)
    use_wined3d = False
    if not launch_options.strip():
        return custom_compat, wrapper_script, launch_locale, use_wined3d
    try:
        tokens = shlex.split(launch_options)
    except ValueError:
        tokens = launch_options.split()
    for tok in tokens:
        if tok.startswith("STEAM_COMPAT_DATA_PATH="):
            val = tok.split("=", 1)[1].strip()
            if val:
                custom_compat = Path(val).expanduser()
        elif tok == "PROTON_USE_WINED3D=1":
            use_wined3d = True
        elif tok.endswith(".sh") and Path(tok).expanduser().is_file():
            wrapper_script = str(safe_resolve(Path(tok)))
    return custom_compat, wrapper_script, launch_locale, use_wined3d


def _select_folder_scan_root(subdir: Path) -> Path:
    if (subdir / "pfx" / "drive_c").is_dir():
        return subdir / "pfx" / "drive_c"
    if (subdir / "drive_c").is_dir():
        return subdir / "drive_c"
    return subdir


def _find_best_exe_in_folder(folder: Path, *, max_depth: int = 3, is_prefix: bool = False) -> Path | None:
    root = safe_resolve(folder)
    if not root.is_dir():
        return None
    root_depth = len(root.parts)
    best: list[tuple[int, int, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        cur = Path(dirpath)
        if is_prefix:
            dirnames[:] = [d for d in dirnames if d.lower() not in LEGACY_PREFIX_SKIP_DIRS]
        if len(cur.parts) - root_depth >= max_depth:
            dirnames[:] = []
        for fname in filenames:
            if not fname.lower().endswith(".exe"):
                continue
            p = safe_resolve(cur / fname)
            if not p.is_file():
                continue
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            best.append((_score_exe_candidate(p, from_shortcut=False), size, p))
    if not best:
        return None
    best.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return best[0][2]


def _find_steam_grid_portrait_cover(steam_root: Path, appid: int | None) -> str:
    """Return an existing local Steam grid portrait cover (`<appid>p.png|.jpg`) if present."""
    if appid is None:
        return ""
    aid = str(int(appid) & 0xFFFFFFFF)
    userdata = steam_root / "userdata"
    if not userdata.is_dir():
        return ""
    try:
        for udir in sorted(userdata.iterdir()):
            grid_dir = udir / "config" / "grid"
            if not grid_dir.is_dir():
                continue
            for ext in (".png", ".jpg", ".jpeg"):
                cand = grid_dir / f"{aid}p{ext}"
                if cand.is_file() and cand.stat().st_size > 0:
                    return str(safe_resolve(cand))
    except OSError:
        pass
    return ""


def _find_reg_backup_for_names(names: list[str]) -> str:
    reg_root = data_dir() / "reg_backups"
    if not reg_root.is_dir():
        return ""
    seen: set[str] = set()
    for name in names:
        if not name:
            continue
        for cand_stem in (name, slugify_game_name(name), safe_folder_name(name)):
            if not cand_stem or cand_stem in seen:
                continue
            seen.add(cand_stem)
            cand = reg_root / f"{cand_stem}.reg"
            if cand.is_file():
                return str(cand)
    return ""


def _detect_old_install_rel(
    compat_dir: Path,
    steam_appid: int | None,
    game_dir: Path,
    exe_path: Path,
    game_name: str,
) -> str:
    if not compat_dir.is_dir():
        return ""
    located = locate_proton_game_dir(
        compat_dir=compat_dir,
        steam_appid=steam_appid,
        game_dir=str(game_dir),
        exe_path=str(exe_path),
        game_name=game_name,
    )
    if located is None:
        return ""
    pfx = resolve_wineprefix(compat_dir)
    drive_c = safe_resolve(pfx / "drive_c")
    try:
        rel = str(located.relative_to(drive_c)).replace("\\", "/").strip("/")
    except ValueError:
        try:
            rel = str(safe_resolve(located).relative_to(drive_c)).replace("\\", "/").strip("/")
        except ValueError:
            return ""
    if not rel or rel.lower() in PROTECTED_WIN_DIRS:
        return ""
    return rel


def slugify_game_name(name: str) -> str:
    cleaned = SLUG_INVALID_RE.sub("_", name.strip()).strip("_").lower()
    if not cleaned:
        cleaned = f"game_{int(datetime.now(timezone.utc).timestamp())}"
    return cleaned[:64]


def safe_folder_name(name: str) -> str:
    """Keep a readable official Japanese/English title while stripping unsafe path chars."""
    cleaned = FOLDER_INVALID_RE.sub(" ", name.strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        return slugify_game_name(name)
    return cleaned[:120]


STEAM_GAMES_BACKUP_FILENAME = ".galgame_manager_steam_games.json"


class GameLibrary:
    """Stores installed game records in `<XDG_DATA_HOME>/Galgame_Manager/library.json`."""

    def __init__(self, path: Path | None = None, *, steam_backup_path: Path | None = None) -> None:
        self.path = path or (data_dir() / "library.json")
        if steam_backup_path is not None:
            self.steam_backup_path: Path | None = steam_backup_path
        elif path is None:
            self.steam_backup_path = default_prefixes_dir() / STEAM_GAMES_BACKUP_FILENAME
        else:
            self.steam_backup_path = None

    def _read_raw(self) -> dict:
        if not self.path.is_file():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def list_ignored_dirs(self) -> set[str]:
        with _LIBRARY_LOCK:
            raw = self._read_raw()
        items = raw.get("ignored_dirs", [])
        if not isinstance(items, list):
            return set()
        return {str(safe_resolve(Path(p))) for p in items if isinstance(p, str) and p.strip()}

    def list_games(self) -> list[ManagedGame]:
        with _LIBRARY_LOCK:
            raw = self._read_raw()
        items = raw.get("games", [])
        if not isinstance(items, list):
            return []
        games: list[ManagedGame] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                normalized = {k: v for k, v in item.items() if k in _MANAGED_GAME_FIELDS}
                # Preserve legacy v0.1/v0.2 records that stored the prefix inside compat_dir.
                if "uses_steam_compat" not in normalized:
                    normalized["uses_steam_compat"] = False
                raw_descs = normalized.get("descriptions")
                if isinstance(raw_descs, dict):
                    normalized["descriptions"] = {
                        k_norm: v.strip()
                        for k, v in raw_descs.items()
                        if isinstance(k, str)
                        and isinstance(v, str)
                        and (k_norm := k.strip().lower())
                        and v.strip()
                        and text_matches_language(v, k_norm)
                    }
                elif "descriptions" in normalized:
                    normalized["descriptions"] = {}
                for map_field in ("titles", "developers", "covers_by_lang"):
                    raw_map = normalized.get(map_field)
                    if isinstance(raw_map, dict):
                        normalized[map_field] = {
                            k.strip().lower(): v.strip()
                            for k, v in raw_map.items()
                            if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
                        }
                    elif map_field in normalized:
                        normalized[map_field] = {}
                games.append(ManagedGame(**normalized))
            except TypeError:
                continue
        return games

    def _sync_steam_backup(self, games: list[ManagedGame]) -> None:
        if self.steam_backup_path is None:
            return
        steam_items = [asdict(g) for g in games if g.is_native_steam_game]
        payload: dict[str, object] = {"version": 1, "games": steam_items}
        try:
            self.steam_backup_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(
                self.steam_backup_path,
                json.dumps(payload, ensure_ascii=False, indent=2),
            )
        except OSError:
            pass

    @staticmethod
    def _load_steam_backup_records(backup_path: Path) -> list[ManagedGame]:
        if not backup_path.is_file():
            return []
        try:
            raw = json.loads(backup_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        items = raw.get("games", []) if isinstance(raw, dict) else []
        if not isinstance(items, list):
            return []
        restored: list[ManagedGame] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                normalized = {k: v for k, v in item.items() if k in _MANAGED_GAME_FIELDS}
                rec = ManagedGame(**normalized)
                if rec.is_native_steam_game:
                    restored.append(rec)
            except TypeError:
                continue
        return restored

    def _restore_steam_backup_games(
        self,
        backup_path: Path,
        *,
        steam_root: Path | None = None,
    ) -> list[ManagedGame]:
        if not backup_path.is_file():
            return []
        existing_games = self.list_games()
        ignored_dirs = self.list_ignored_dirs()
        used_ids = {g.game_id for g in existing_games}
        existing_steam_appids = {
            g.steam_appid for g in existing_games if g.steam_appid is not None and g.is_native_steam_game
        }
        installed_steam_by_appid: dict[int, SteamInstalledGame] | None = None
        restored: list[ManagedGame] = []
        for rec in self._load_steam_backup_records(backup_path):
            if rec.game_id in used_ids:
                continue
            if rec.steam_appid is not None and rec.steam_appid in existing_steam_appids:
                continue
            if rec.game_dir and str(safe_resolve(Path(rec.game_dir))) in ignored_dirs:
                continue
            dir_exists = bool(rec.game_dir and Path(rec.game_dir).is_dir())
            if installed_steam_by_appid is None:
                from .steam import discover_installed_steam_games

                installed_steam_by_appid = {
                    sg.appid: sg for sg in discover_installed_steam_games(steam_root)
                }
            sg_live = installed_steam_by_appid.get(rec.steam_appid) if rec.steam_appid is not None else None
            if not dir_exists and sg_live is None:
                continue
            if sg_live is not None:
                if not dir_exists:
                    rec.game_dir = str(sg_live.install_dir)
                if (not rec.cover_portrait or not Path(rec.cover_portrait).is_file()) and (
                    sg_live.cover_portrait is not None and sg_live.cover_portrait.is_file()
                ):
                    rec.cover_portrait = str(sg_live.cover_portrait)
            used_ids.add(rec.game_id)
            if rec.steam_appid is not None:
                existing_steam_appids.add(rec.steam_appid)
            restored.append(rec)
        if not restored:
            return []
        with _LIBRARY_LOCK:
            latest_games = self.list_games()
            latest_ignored = self.list_ignored_dirs()
            latest_ids = {g.game_id for g in latest_games}
            latest_steam_appids = {
                g.steam_appid for g in latest_games if g.steam_appid is not None and g.is_native_steam_game
            }
            to_add = [
                g
                for g in restored
                if g.game_id not in latest_ids
                and not (g.is_native_steam_game and g.steam_appid in latest_steam_appids)
                and (not g.game_dir or str(safe_resolve(Path(g.game_dir))) not in latest_ignored)
            ]
            if to_add:
                self.save_games(latest_games + to_add, ignored_dirs=latest_ignored)
            return to_add

    def save_games(self, games: list[ManagedGame], *, ignored_dirs: set[str] | None = None) -> None:
        with _LIBRARY_LOCK:
            keep_ignored = self.list_ignored_dirs() if ignored_dirs is None else ignored_dirs
            payload: dict[str, object] = {"version": 1, "games": [asdict(g) for g in games]}
            if keep_ignored:
                payload["ignored_dirs"] = sorted(keep_ignored)
            atomic_write_text(self.path, json.dumps(payload, ensure_ascii=False, indent=2))
            self._sync_steam_backup(games)

    def get(self, game_id: str) -> ManagedGame | None:
        """Return the managed game matching `game_id`, or `None` if absent."""
        return next((g for g in self.list_games() if g.game_id == game_id), None)

    def update_game(
        self,
        game_id: str,
        updater: Callable[[ManagedGame], bool | None],
    ) -> ManagedGame | None:
        """Atomically load, mutate, and persist one record under `_LIBRARY_LOCK`.

        If `updater(game)` returns `False`, changes are not persisted.
        """
        with _LIBRARY_LOCK:
            games = self.list_games()
            target: ManagedGame | None = None
            for g in games:
                if g.game_id == game_id:
                    target = g
                    break
            if target is None:
                return None
            if updater(target) is not False:
                self.save_games(games)
            return target

    def upsert(self, game: ManagedGame) -> None:
        with _LIBRARY_LOCK:
            if not game.created_at:
                game.created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            games = [g for g in self.list_games() if g.game_id != game.game_id]
            games.insert(0, game)
            ignored = self.list_ignored_dirs()
            for raw_dir in (
                game.game_dir,
                "" if game.uses_steam_compat else game.compat_dir,
                str(Path(game.exe_path).parent) if game.exe_path else "",
            ):
                if raw_dir:
                    ignored.discard(str(safe_resolve(Path(raw_dir))))
            self.save_games(games, ignored_dirs=ignored)

    def remove(self, game_id: str, *, add_to_ignored: bool = True) -> bool:
        with _LIBRARY_LOCK:
            games = self.list_games()
            removed = [g for g in games if g.game_id == game_id]
            kept = [g for g in games if g.game_id != game_id]
            if not removed:
                return False
            ignored = self.list_ignored_dirs()
            if add_to_ignored:
                for g in removed:
                    if g.game_dir:
                        ignored.add(str(safe_resolve(Path(g.game_dir))))
                    elif not g.uses_steam_compat and g.compat_dir:
                        ignored.add(str(safe_resolve(Path(g.compat_dir))))
                    elif g.exe_path:
                        ignored.add(str(safe_resolve(Path(g.exe_path).parent)))
            self.save_games(kept, ignored_dirs=ignored)
            return True

    def discover_installed_games(
        self,
        *,
        games_root: Path | None = None,
        steam_root: Path | None = None,
        default_proton: str = "",
    ) -> list[ManagedGame]:
        """Auto-detect previously installed games under `games_root` (default `~/Documents/Galgame`).

        Reconstructs Steam AppID, Proton selection, compatdata path, and `old_install_rel`
        from Steam's `shortcuts.vdf` / `config.vdf` / `compatdata`, and falls back to
        scanning executables for standalone folders. Skips folders already tracked in
        `library.json` or explicitly removed by the user.
        """
        root = safe_resolve(games_root or default_prefixes_dir())
        backup_path = self.steam_backup_path or (root / STEAM_GAMES_BACKUP_FILENAME)
        restored_steam = self._restore_steam_backup_games(backup_path, steam_root=steam_root)
        if not root.is_dir():
            return restored_steam

        existing_games = self.list_games()
        ignored_dirs = self.list_ignored_dirs()

        known_dirs: set[Path] = set()
        known_exes: set[Path] = set()
        used_ids: set[str] = set()
        for g in existing_games:
            used_ids.add(g.game_id)
            if g.game_dir:
                known_dirs.add(safe_resolve(Path(g.game_dir)))
            if g.exe_path:
                ep = safe_resolve(Path(g.exe_path))
                known_exes.add(ep)
                known_dirs.add(ep.parent)
            if g.compat_dir:
                cp = safe_resolve(Path(g.compat_dir))
                if is_subpath(cp, root):
                    known_dirs.add(cp)
        for ign in ignored_dirs:
            known_dirs.add(safe_resolve(Path(ign)))

        try:
            subdirs = [
                safe_resolve(p)
                for p in root.iterdir()
                if p.is_dir() and not p.name.startswith(".")
            ]
        except OSError:
            return restored_steam
        if not subdirs:
            return restored_steam

        untracked_dirs = [d for d in subdirs if d not in known_dirs]
        if not untracked_dirs:
            return restored_steam

        s_root = safe_resolve(steam_root or default_steam_root())
        shortcuts = read_steam_shortcuts(s_root)
        compat_map = read_compat_tool_mappings(s_root)

        # Map each immediate child directory under `games_root` to its best matching Steam shortcut.
        dir_shortcuts: dict[Path, SteamShortcutInfo] = {}
        for sc in shortcuts:
            sc_exe = safe_resolve(sc.exe_path)
            sc_start = safe_resolve(sc.start_dir) if sc.start_dir is not None else None
            matched_dir: Path | None = None
            for d in untracked_dirs:
                if is_subpath(sc_exe, d) or (sc_start is not None and is_subpath(sc_start, d)):
                    matched_dir = d
                    break
            if matched_dir is None:
                continue
            prev = dir_shortcuts.get(matched_dir)
            if prev is None or (not prev.exe_path.is_file() and sc_exe.is_file()):
                dir_shortcuts[matched_dir] = sc

        # Sort newest folders first so recently installed games appear near the top.
        def _safe_mtime(path: Path) -> float:
            try:
                return path.stat().st_mtime
            except OSError:
                return 0.0

        untracked_dirs.sort(key=_safe_mtime, reverse=True)

        discovered: list[ManagedGame] = []
        compat_base = safe_resolve(s_root / "steamapps" / "compatdata")

        for subdir in untracked_dirs:
            sc = dir_shortcuts.get(subdir)
            is_legacy_prefix = (subdir / "pfx" / "drive_c").is_dir() or (subdir / "drive_c").is_dir()

            if sc is not None:
                exe_p = safe_resolve(sc.exe_path)
                if not exe_p.is_file():
                    fallback_exe = _find_best_exe_in_folder(
                        _select_folder_scan_root(subdir),
                        max_depth=4 if is_legacy_prefix else 3,
                        is_prefix=is_legacy_prefix,
                    )
                    if fallback_exe is None:
                        continue
                    exe_p = fallback_exe
                if exe_p in known_exes:
                    continue

                name = sc.app_name or subdir.name
                custom_compat, wrapper_script, launch_locale, use_wined3d = _parse_launch_option_env(
                    sc.launch_options
                )
                jp_locale = launch_locale == "ja_JP.UTF-8"
                steam_appid: int | None = sc.appid
                if custom_compat is not None:
                    compat_dir = safe_resolve(custom_compat)
                    uses_steam_compat = is_subpath(compat_dir, compat_base)
                else:
                    compat_dir = compat_base / str(sc.appid)
                    uses_steam_compat = True
                proton_name = sc.compat_tool or compat_map.get(sc.appid, "") or default_proton
            else:
                exe_p_opt = _find_best_exe_in_folder(
                    _select_folder_scan_root(subdir),
                    max_depth=4 if is_legacy_prefix else 3,
                    is_prefix=is_legacy_prefix,
                )
                if exe_p_opt is None:
                    continue
                exe_p = exe_p_opt
                if exe_p in known_exes:
                    continue

                name = subdir.name
                wrapper_script = ""
                launch_locale = ""
                jp_locale = False
                use_wined3d = False
                cand_appid = compute_shortcut_appid(f'"{exe_p}"', name)
                cand_compat = compat_base / str(cand_appid)
                if not is_legacy_prefix and cand_compat.is_dir():
                    steam_appid = cand_appid
                    compat_dir = cand_compat
                    uses_steam_compat = True
                    proton_name = compat_map.get(cand_appid, "") or default_proton
                else:
                    steam_appid = None
                    compat_dir = subdir
                    uses_steam_compat = False
                    proton_name = default_proton

            base_slug = slugify_game_name(name)
            game_id = base_slug
            if game_id in used_ids:
                idx = 2
                while f"{base_slug}_{idx}" in used_ids:
                    idx += 1
                game_id = f"{base_slug}_{idx}"
            used_ids.add(game_id)
            known_exes.add(exe_p)

            old_install_rel = (
                _detect_old_install_rel(compat_dir, steam_appid, subdir, exe_p, name)
                if uses_steam_compat
                else ""
            )
            reg_backup = _find_reg_backup_for_names([game_id, name, subdir.name])
            seeded_cover = _find_steam_grid_portrait_cover(s_root, steam_appid)
            try:
                created_at = datetime.fromtimestamp(subdir.stat().st_mtime, tz=timezone.utc).isoformat(
                    timespec="seconds"
                )
            except OSError:
                created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

            discovered.append(
                ManagedGame(
                    game_id=game_id,
                    name=name,
                    compat_dir=str(compat_dir),
                    exe_path=str(exe_p),
                    proton_compat_name=proton_name,
                    steam_appid=steam_appid,
                    game_dir="" if is_legacy_prefix else str(subdir),
                    reg_backup=reg_backup,
                    old_install_rel=old_install_rel,
                    uses_steam_compat=uses_steam_compat,
                    japanese_locale=jp_locale,
                    launch_locale=launch_locale,
                    use_wined3d=use_wined3d,
                    wrapper_script=wrapper_script,
                    created_at=created_at,
                    cover_portrait=seeded_cover,
                )
            )

        if discovered:
            with _LIBRARY_LOCK:
                latest_games = self.list_games()
                latest_ignored = self.list_ignored_dirs()
                latest_ids = {g.game_id for g in latest_games}
                to_add = [
                    g
                    for g in discovered
                    if g.game_id not in latest_ids
                    and (not g.game_dir or str(safe_resolve(Path(g.game_dir))) not in latest_ignored)
                ]
                if to_add:
                    self.save_games(latest_games + to_add, ignored_dirs=latest_ignored)
                return restored_steam + to_add
        return restored_steam + discovered


@dataclass(slots=True)
class DeleteGameResult:
    deleted_paths: list[Path] = field(default_factory=list)
    removed_steam_shortcuts: int = 0
    errors: list[str] = field(default_factory=list)


def _is_safe_delete_dir(target: Path, *, steam_root: Path) -> bool:
    """Guard against accidentally deleting home, Steam root, Documents, or top-level Galgame folder."""
    resolved = (safe_resolve(target.parent) / target.name) if target.is_symlink() else safe_resolve(target)
    if len(resolved.parts) < 4:
        return False
    home = safe_resolve(Path.home())
    s_root = safe_resolve(steam_root)
    protected = {
        Path("/"),
        home,
        safe_resolve(home / "Documents"),
        safe_resolve(home / "Downloads"),
        safe_resolve(home / "Desktop"),
        safe_resolve(default_prefixes_dir()),
        safe_resolve(data_dir()),
        safe_resolve(cache_dir()),
        s_root,
        safe_resolve(s_root / "steamapps"),
        safe_resolve(s_root / "steamapps" / "compatdata"),
        safe_resolve(s_root / "steamapps" / "common"),
        safe_resolve(s_root / "userdata"),
        safe_resolve(s_root / "config"),
    }
    if resolved in protected:
        return False
    # Never delete an ancestor of home or Steam root
    if is_subpath(home, resolved) or is_subpath(s_root, resolved):
        return False
    # If inside compatdata, require it to be a direct child whose name is a non-Steam AppID (>= 2^31)
    compat_base = safe_resolve(s_root / "steamapps" / "compatdata")
    if is_subpath(resolved, compat_base):
        if resolved.parent != compat_base or not resolved.name.isdigit():
            return False
        if int(resolved.name) < 0x80000000:
            return False
    return True


def _rmtree_force(path: Path) -> None:
    def _retry(func, p, _exc) -> None:
        parent = os.path.dirname(p)
        if parent and not os.path.islink(parent):
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass
        if not os.path.islink(p):
            try:
                os.chmod(p, 0o700)
            except OSError:
                pass
        func(p)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_retry)
    else:
        shutil.rmtree(path, onerror=_retry)


def _collect_game_cover_and_preview_paths(game: ManagedGame) -> set[Path]:
    """Return all cached cover and preview image paths referenced by `game`."""
    paths: set[Path] = set()
    for raw_cov in (game.custom_cover, game.cover_portrait):
        if raw_cov:
            paths.add(safe_resolve(Path(raw_cov)))
    if isinstance(game.covers_by_lang, dict):
        for cov_p in game.covers_by_lang.values():
            if cov_p:
                paths.add(safe_resolve(Path(cov_p)))
    for prev_p in game.preview_images or []:
        if isinstance(prev_p, str) and prev_p.strip():
            paths.add(safe_resolve(Path(prev_p.strip())))
    return paths


def delete_managed_game(
    library: GameLibrary,
    game: ManagedGame,
    *,
    steam_root: Path | None = None,
    restart_steam: bool = False,
    log: Callable[[str], None] | None = None,
) -> DeleteGameResult:
    """Completely uninstall a managed game and its app/Steam artifacts.

    For native Steam games (`is_native_steam_game`), NEVER deletes original game files,
    Steam compatdata, or Steam shortcuts — only removes the entry from `library.json`
    and cleans up unshared app-owned cached/custom covers.
    """
    emit = log or (lambda _msg: None)
    result = DeleteGameResult()
    s_root = safe_resolve(steam_root or default_steam_root())

    exe_p = Path(game.exe_path).expanduser() if game.exe_path else None
    game_dir_p = Path(game.game_dir).expanduser() if game.game_dir else None

    if game.is_native_steam_game:
        other_covers: set[Path] = set()
        for g in library.list_games():
            if g.game_id == game.game_id:
                continue
            other_covers.update(_collect_game_cover_and_preview_paths(g))
        game_cover_paths = _collect_game_cover_and_preview_paths(game)
        cover_allowed_parents = (safe_resolve(data_dir() / "covers"), safe_resolve(cache_dir() / "covers"))
        for cov_fp in game_cover_paths:
            if cov_fp not in other_covers and cov_fp.is_file() and any(
                is_subpath(cov_fp, parent) for parent in cover_allowed_parents
            ):
                try:
                    cov_fp.unlink()
                except OSError:
                    pass
        library.remove(game.game_id, add_to_ignored=False)
        return result

    with steam_restart_guard(
        s_root,
        restart_steam=restart_steam,
        log=emit,
        is_running_fn=is_steam_running,
        shutdown_fn=shutdown_steam,
        relaunch_fn=relaunch_steam,
    ):
        # 1. Remove Non-Steam shortcut(s), CompatToolMapping, and custom grid art
        try:
            removed_cnt, matched_appids = unregister_non_steam_shortcut(
                appid=game.steam_appid,
                app_name=game.name,
                exe_path=exe_p,
                game_dir=game_dir_p,
                steam_root=s_root,
            )
            result.removed_steam_shortcuts = removed_cnt
        except Exception as exc:
            matched_appids = [game.steam_appid & 0xFFFFFFFF] if game.steam_appid is not None else []
            result.errors.append(f"Steam: {exc}")

        # 2. Collect unique directories to remove: game body + Proton compatdata
        dirs_to_delete: list[Path] = []
        seen_dirs: set[Path] = set()

        def _queue_dir(raw: Path | None) -> None:
            if raw is None:
                return
            expanded = raw.expanduser()
            if expanded.is_symlink():
                # Unlink the symlink itself rather than resolving and deleting its target directory.
                link_path = safe_resolve(expanded.parent) / expanded.name
                if link_path in seen_dirs:
                    return
                if not _is_safe_delete_dir(link_path, steam_root=s_root):
                    return
                seen_dirs.add(link_path)
                dirs_to_delete.append(link_path)
                return
            res = safe_resolve(expanded)
            if res in seen_dirs:
                return
            if not res.exists():
                return
            if not _is_safe_delete_dir(res, steam_root=s_root):
                return
            seen_dirs.add(res)
            dirs_to_delete.append(res)

        if game_dir_p is not None:
            _queue_dir(game_dir_p)
        if game.compat_dir:
            _queue_dir(Path(game.compat_dir).expanduser())
        compat_base = s_root / "steamapps" / "compatdata"
        for aid in matched_appids:
            if aid >= 0x80000000:
                _queue_dir(compat_base / str(aid))

        # Delete directories (skip children of an already-queued parent)
        dirs_to_delete.sort(key=lambda p: len(p.parts))
        deleted_roots: list[Path] = []
        for target in dirs_to_delete:
            if any(is_subpath(target, parent) for parent in deleted_roots):
                continue
            try:
                if target.is_symlink() or target.is_file():
                    target.unlink()
                elif target.is_dir():
                    _rmtree_force(target)
                deleted_roots.append(target)
                result.deleted_paths.append(target)
            except OSError as exc:
                result.errors.append(f"{target}: {exc}")

        # 3. Clean up app-owned auxiliary files (wrapper script, registry backups, unshared cached covers)
        other_covers: set[Path] = set()
        for g in library.list_games():
            if g.game_id == game.game_id:
                continue
            other_covers.update(_collect_game_cover_and_preview_paths(g))
        reg_backup_dir = safe_resolve(data_dir() / "reg_backups")
        aux_files: list[tuple[Path, tuple[Path, ...]]] = []
        if game.wrapper_script:
            aux_files.append((safe_resolve(Path(game.wrapper_script)), (safe_resolve(data_dir() / "wrappers"),)))
        if game.reg_backup:
            reg_fp = safe_resolve(Path(game.reg_backup))
            aux_files.append((reg_fp, (reg_backup_dir,)))
            aux_files.append((reg_fp.with_name(f"{reg_fp.stem}_raw.reg"), (reg_backup_dir,)))
        if reg_backup_dir.is_dir() and game.game_id:
            for patch_reg in reg_backup_dir.glob(f"{glob.escape(game.game_id)}_patch_*.reg"):
                aux_files.append((safe_resolve(patch_reg), (reg_backup_dir,)))
        game_cover_paths = _collect_game_cover_and_preview_paths(game)
        cover_allowed_parents = (safe_resolve(data_dir() / "covers"), safe_resolve(cache_dir() / "covers"))
        for cov_fp in game_cover_paths:
            if cov_fp not in other_covers:
                aux_files.append((cov_fp, cover_allowed_parents))
        for fp, allowed_parents in aux_files:
            if fp.is_file() and any(is_subpath(fp, parent) for parent in allowed_parents):
                try:
                    fp.unlink()
                except OSError:
                    pass

        # 4. Remove from library.json (do not ignore the path when files were actually removed)
        still_exists = (
            game_dir_p is not None and (game_dir_p.exists() or game_dir_p.is_symlink())
        ) or (
            not game.uses_steam_compat
            and bool(game.compat_dir)
            and (
                Path(game.compat_dir).expanduser().exists()
                or Path(game.compat_dir).expanduser().is_symlink()
            )
        )
        library.remove(game.game_id, add_to_ignored=still_exists)

    return result


def import_steam_game(
    library: GameLibrary,
    steam_game: SteamInstalledGame,
    *,
    steam_root: Path | None = None,
    default_proton: str = "",
) -> ManagedGame:
    """Import an already-installed native Steam game into `library` without moving or modifying its files."""
    s_root = safe_resolve(steam_root or default_steam_root())
    compat_map = read_compat_tool_mappings(s_root)

    existing_games = library.list_games()
    for g in existing_games:
        if g.steam_appid == steam_game.appid and g.is_native_steam_game:
            return g

    used_ids = {g.game_id for g in existing_games}
    base_slug = f"steam_{steam_game.appid}"
    game_id = base_slug
    if game_id in used_ids:
        idx = 2
        while f"{base_slug}_{idx}" in used_ids:
            idx += 1
        game_id = f"{base_slug}_{idx}"

    compat_cand = steam_game.library_path / "steamapps" / "compatdata" / str(steam_game.appid)
    if not compat_cand.is_dir():
        fallback_compat = s_root / "steamapps" / "compatdata" / str(steam_game.appid)
        if fallback_compat.is_dir():
            compat_cand = fallback_compat

    best_exe = _find_best_exe_in_folder(steam_game.install_dir, max_depth=3, is_prefix=False)
    cover_str = str(steam_game.cover_portrait) if (
        steam_game.cover_portrait is not None and steam_game.cover_portrait.is_file()
    ) else ""

    record = ManagedGame(
        game_id=game_id,
        name=steam_game.name,
        compat_dir=str(compat_cand),
        exe_path=str(best_exe) if best_exe is not None else "",
        proton_compat_name=compat_map.get(steam_game.appid, "") or default_proton,
        steam_appid=steam_game.appid,
        game_dir=str(steam_game.install_dir),
        uses_steam_compat=True,
        japanese_locale=False,
        launch_locale="",
        use_wined3d=False,
        cover_portrait=cover_str,
        is_steam_game=True,
        playtime_minutes=steam_game.playtime_minutes,
        last_played=steam_game.last_played,
    )
    library.upsert(record)
    try:
        launcher = ensure_cunny_steam_launcher()
        if steam_root is None and is_steam_running():
            ensure_live_steam_launch_options(
                steam_game.appid,
                launcher,
                game_id,
                is_native_steam=True,
                steam_root=s_root,
            )
        else:
            cur_lo = read_steam_app_launch_options(steam_game.appid, steam_root=s_root)
            if not has_cunny_launcher(cur_lo, launcher, game_id):
                new_lo = apply_cunny_launcher_to_launch_options(cur_lo, launcher, game_id)
                update_steam_app_launch_options(steam_game.appid, new_lo, steam_root=s_root)
    except OSError:
        pass
    return record
