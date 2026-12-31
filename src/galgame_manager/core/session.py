"""End-to-end installation session orchestrator.

Workflow:
1. Install inside a temporary staging prefix (cloned from a cached Proton template
   with HiDPI scaling matched to screen, Japanese locale/fonts, and CD-ROM drives).
2. Flush wineserver, snapshot the clean registry diff (standard Windows regedit v5.00),
   and move ONLY the clean game folder to `save_dir` (e.g. `~/Documents/Galgame/<Game>`).
3. Register the Non-Steam shortcut in Steam (without overriding `STEAM_COMPAT_DATA_PATH`;
   optionally restarting Steam when `restart_steam=True` so changes take effect immediately).
4. Initialize & verify `steamapps/compatdata/<appid>/pfx/` for that exact AppID
   (cloning the cached base template or running wineboot / brief probe launch),
   then import the rewritten `.reg` backup, Japanese fonts, `C:\\` compatibility symlink,
   InstallShield metadata, and any new `users/steamuser` config files, and read back the
   hives to confirm the keys landed.
5. Delete the temporary staging prefix and unmount all temporary discs.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

from ..config import cache_dir, data_dir, default_prefixes_dir, default_steam_root
from ..i18n import get_language, tr
from .cunny import ensure_cunny_steam_launcher
from .disc_image import CancelCheck, ProgressCallback
from .library import GameLibrary, _rmtree_force, safe_folder_name, slugify_game_name
from .metadata import (
    TitleMatch,
    cover_cache_path,
    find_cached_preview_path,
    select_vndb_landscape_screenshot_urls,
)
from .models import (
    CURRENT_META_VERSION,
    ExecutableCandidate,
    InstallConfig,
    InstallerCandidate,
    ManagedGame,
    MountMode,
    MountedDisc,
    ProtonTool,
    text_matches_language,
)
from .mounter import (
    DiscMountManager,
    discs_have_payload_conflicts,
    find_installer_candidates,
)
from .prefix import (
    IGNORED_EXE_RE,
    PrefixSnapshot,
    _score_exe_candidate,
    build_cdrom_reg_text,
    build_dpi_reg_text,
    clear_wine_drive_symlink,
    copy_new_user_files,
    detect_installed_game_dir,
    enable_casefold,
    export_reg_diff,
    find_new_executables,
    locate_proton_game_dir,
    merge_reg_files,
    normalize_reg_file,
    prepare_japanese_fonts,
    resolve_wineprefix,
    set_wine_drive_symlink,
    take_prefix_snapshot,
    unix_path_to_windows_c,
    unix_path_to_windows_z,
    verify_reg_imported,
    write_utf16le_reg,
)
from .proton import ProtonRunner
from .steam import (
    compute_shortcut_appid,
    create_disc_mount_wrapper,
    register_non_steam_shortcut,
    steam_restart_guard,
)
from .steam_artwork import (
    SteamArtworkBundle,
    fetch_steam_artwork,
    install_steam_grid_artwork,
)
from .utils import is_subpath, safe_resolve, terminate_process_group

LogCallback = Callable[[str], None]

_TEMPLATE_LOCK = threading.Lock()
_TEMPLATE_READY_MARKER = ".template_ready"
_TEMPLATE_VERSION = 7
_PREBAKED_CDROM_DRIVES = ("d", "e", "f", "g")
_PREBAKED_CDROM_SET = set(_PREBAKED_CDROM_DRIVES)
_PREBAKED_HIGH_DPI_EXES = (
    r"D:\setup.exe",
    r"D:\install.exe",
    r"D:\installer.exe",
    r"D:\autorun.exe",
    r"D:\start.exe",
)
_PREBAKED_HIGH_DPI_SET = {p.lower() for p in _PREBAKED_HIGH_DPI_EXES}


def _prefix_template_dir(
    proton: ProtonTool,
    *,
    japanese_locale: bool = True,
    install_jp_fonts: bool = False,
    template_kind: str = "base",
    staging_dpi: int = 96,
    template_root: Path | None = None,
) -> Path:
    """Compute a deterministic cache directory for a pre-initialized Proton prefix template."""
    resolved_root = proton.root_dir.expanduser().resolve()
    script_sig = ""
    try:
        st = proton.proton_script.stat()
        script_sig = f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        pass
    ver_sig = ""
    ver_file = resolved_root / "version"
    if ver_file.is_file():
        try:
            ver_sig = ver_file.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            pass
    dpi_part = max(96, int(staging_dpi or 96)) if template_kind == "staging" else 0
    fingerprint = (
        f"v{_TEMPLATE_VERSION}|{template_kind}|{resolved_root}|{script_sig}|{ver_sig}"
        f"|jp={int(japanese_locale)}|fonts={int(install_jp_fonts)}|dpi={dpi_part}"
    )
    digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:16]
    safe_name = slugify_game_name(proton.compat_name or proton.display_name)[:32]
    base = template_root or (cache_dir() / "prefix_templates")
    return base / f"{safe_name}_{template_kind}_{digest}"


def _is_template_valid(template_dir: Path) -> bool:
    if not (template_dir / _TEMPLATE_READY_MARKER).is_file():
        return False
    pfx = resolve_wineprefix(template_dir)
    return (
        (pfx / "system.reg").is_file()
        and (pfx / "user.reg").is_file()
        and (pfx / "drive_c").is_dir()
    )


def _copy_prefix_tree(src: Path, dst: Path) -> None:
    """Fast-clone `src` prefix directory into `dst`, preserving symlinks and casefold flags."""
    dst.mkdir(parents=True, exist_ok=True)
    src_pfx = src / "pfx"
    if src_pfx.is_dir() and not src_pfx.is_symlink():
        enable_casefold(dst / "pfx" / "drive_c")
    elif (src / "drive_c").is_dir():
        enable_casefold(dst / "drive_c")

    cp_bin = shutil.which("cp")
    copied = False
    if cp_bin is not None:
        res = subprocess.run(
            [cp_bin, "-a", "--reflink=auto", f"{src}/.", str(dst)],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            copied = True

    if not copied:
        shutil.copytree(
            src,
            dst,
            symlinks=True,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(_TEMPLATE_READY_MARKER, "pfx.lock"),
        )

    for transient in (_TEMPLATE_READY_MARKER, "pfx.lock"):
        try:
            (dst / transient).unlink(missing_ok=True)
        except OSError:
            pass


def _publish_template_dir(tmp_dir: Path, tpl_dir: Path) -> None:
    try:
        (tmp_dir / "pfx.lock").unlink(missing_ok=True)
    except OSError:
        pass
    (tmp_dir / _TEMPLATE_READY_MARKER).write_text(f"{_TEMPLATE_VERSION}\n", encoding="utf-8")
    if tpl_dir.exists():
        try:
            _rmtree_force(tpl_dir)
        except OSError:
            shutil.rmtree(tpl_dir, ignore_errors=True)
    os.replace(str(tmp_dir), str(tpl_dir))


def _ensure_base_template_locked(
    *,
    runner: ProtonRunner,
    proton: ProtonTool,
    japanese_locale: bool,
    install_jp_fonts: bool,
    template_root: Path | None,
    emit: LogCallback,
) -> Path | None:
    tpl_dir = _prefix_template_dir(
        proton,
        japanese_locale=japanese_locale,
        install_jp_fonts=install_jp_fonts,
        template_kind="base",
        template_root=template_root,
    )
    if _is_template_valid(tpl_dir):
        return tpl_dir

    tpl_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = tpl_dir.parent / f".tmp_{tpl_dir.name}_{os.getpid()}_{int(time.time())}"
    try:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        enable_casefold(tmp_dir / "pfx" / "drive_c")
        emit(tr("log_template_build", proton=proton.display_name))
        boot = runner.run_sync(
            proton,
            tmp_dir,
            ["wineboot.exe", "-u"],
            verb="waitforexitandrun",
            japanese_locale=japanese_locale,
            installer_mode=True,
        )
        if boot.returncode != 0:
            emit(tr("log_wineboot_rc", code=boot.returncode))
            detail = (boot.stderr or boot.stdout or "").strip()
            if detail:
                emit(detail[-400:])
        tmp_pfx = resolve_wineprefix(tmp_dir)
        runner.wait_wineserver(proton, tmp_pfx, compat_dir=tmp_dir, timeout=10.0)
        if not ((tmp_pfx / "system.reg").is_file() and (tmp_pfx / "user.reg").is_file()):
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return None

        # Pre-bake Japanese fonts, FontSubstitutes, and ClearType into the clean base template.
        if install_jp_fonts:
            with tempfile.TemporaryDirectory(prefix="galgame_tpl_fonts_") as reg_td:
                font_reg = prepare_japanese_fonts(
                    tmp_pfx,
                    Path(reg_td) / "jp_fonts.reg",
                    extra_font_dirs=[data_dir() / "fonts"],
                    log=emit,
                )
                if font_reg is not None:
                    _import_reg_into(
                        runner,
                        proton,
                        tmp_dir,
                        font_reg,
                        japanese_locale=japanese_locale,
                        log=emit,
                    )
                    runner.wait_wineserver(proton, tmp_pfx, compat_dir=tmp_dir, timeout=10.0)

        _publish_template_dir(tmp_dir, tpl_dir)
        return tpl_dir
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return None


def _ensure_staging_template_locked(
    *,
    runner: ProtonRunner,
    proton: ProtonTool,
    japanese_locale: bool,
    install_jp_fonts: bool,
    staging_dpi: int,
    template_root: Path | None,
    emit: LogCallback,
) -> Path | None:
    tpl_dir = _prefix_template_dir(
        proton,
        japanese_locale=japanese_locale,
        install_jp_fonts=install_jp_fonts,
        template_kind="staging",
        staging_dpi=staging_dpi,
        template_root=template_root,
    )
    if _is_template_valid(tpl_dir):
        return tpl_dir

    base_tpl = _ensure_base_template_locked(
        runner=runner,
        proton=proton,
        japanese_locale=japanese_locale,
        install_jp_fonts=install_jp_fonts,
        template_root=template_root,
        emit=emit,
    )
    if base_tpl is None:
        return None

    tmp_dir = tpl_dir.parent / f".tmp_{tpl_dir.name}_{os.getpid()}_{int(time.time())}"
    try:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        _copy_prefix_tree(base_tpl, tmp_dir)
        tmp_pfx = resolve_wineprefix(tmp_dir)

        with tempfile.TemporaryDirectory(prefix="galgame_tpl_stage_") as reg_td:
            reg_root = Path(reg_td)
            regs: list[Path] = [
                write_utf16le_reg(build_cdrom_reg_text(list(_PREBAKED_CDROM_DRIVES)), reg_root / "cdrom.reg")
            ]
            if staging_dpi > 96:
                regs.append(
                    write_utf16le_reg(
                        build_dpi_reg_text(staging_dpi, high_dpi_exes=list(_PREBAKED_HIGH_DPI_EXES)),
                        reg_root / "dpi.reg",
                    )
                )
            _import_reg_list(
                runner,
                proton,
                tmp_dir,
                regs,
                reg_root / "staging_template.reg",
                japanese_locale=japanese_locale,
                log=emit,
            )
            runner.wait_wineserver(proton, tmp_pfx, compat_dir=tmp_dir, timeout=10.0)

        _publish_template_dir(tmp_dir, tpl_dir)
        return tpl_dir
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return None


def clone_prefix_from_template(
    *,
    runner: ProtonRunner,
    proton: ProtonTool,
    target_compat: Path,
    japanese_locale: bool = True,
    install_jp_fonts: bool = False,
    template_kind: str = "base",
    staging_dpi: int = 96,
    template_root: Path | None = None,
    log: LogCallback | None = None,
) -> bool:
    """Initialize `target_compat` by cloning a clean cached Proton template prefix.

    - `template_kind="base"` pre-bakes `wineboot.exe -u` + Japanese fonts + ClearType
      (reused by Steam `compatdata/<appid>` prefixes).
    - `template_kind="staging"` derives from `base` and also pre-bakes installer DPI,
      `HIGHDPIAWARE`, and `D:`-`G:` CD-ROM mappings so subsequent installs skip both `wineboot`
      and `regedit` cold starts entirely.
    """
    emit = log or (lambda _m: None)

    with _TEMPLATE_LOCK:
        if template_kind == "staging":
            tpl_dir = _ensure_staging_template_locked(
                runner=runner,
                proton=proton,
                japanese_locale=japanese_locale,
                install_jp_fonts=install_jp_fonts,
                staging_dpi=max(96, int(staging_dpi or 96)),
                template_root=template_root,
                emit=emit,
            )
        else:
            tpl_dir = _ensure_base_template_locked(
                runner=runner,
                proton=proton,
                japanese_locale=japanese_locale,
                install_jp_fonts=install_jp_fonts,
                template_root=template_root,
                emit=emit,
            )
    if tpl_dir is None:
        return False

    try:
        _copy_prefix_tree(tpl_dir, target_compat)
        target_pfx = resolve_wineprefix(target_compat)
        if (target_pfx / "system.reg").is_file() and (target_pfx / "user.reg").is_file():
            emit(tr("log_template_clone", path=target_compat, proton=proton.display_name))
            return True
    except OSError:
        return False
    return False


def _remove_empty_dir(path: Path) -> None:
    if path.exists() and path.is_dir() and not any(path.iterdir()):
        path.rmdir()


def _import_reg_list(
    runner: ProtonRunner,
    proton: ProtonTool,
    compat_dir: Path,
    reg_paths: list[Path],
    merged_path: Path,
    *,
    japanese_locale: bool = True,
    appid: str = "0",
    extra_mounts: list[Path] | None = None,
    log: LogCallback | None = None,
) -> bool:
    if not reg_paths:
        return False
    target_reg = reg_paths[0] if len(reg_paths) == 1 else merge_reg_files(reg_paths, merged_path)
    _import_reg_into(
        runner,
        proton,
        compat_dir,
        target_reg,
        japanese_locale=japanese_locale,
        appid=appid,
        extra_mounts=extra_mounts,
        log=log,
    )
    return True


def _pick_unique_dir(desired: Path) -> Path:
    if not desired.exists():
        return desired
    try:
        if desired.is_dir() and not any(desired.iterdir()):
            return desired
    except OSError:
        pass
    for n in range(2, 1000):
        cand = desired.with_name(f"{desired.name}_{n}")
        if not cand.exists():
            return cand
    return desired.with_name(f"{desired.name}_{int(time.time())}")


def _is_inside_home(path: Path) -> bool:
    return is_subpath(safe_resolve(path), safe_resolve(Path.home()))


def apply_title_match_metadata(
    record: ManagedGame,
    match: TitleMatch | None,
    *,
    cover_portrait_path: Path | None = None,
    lang: str | None = None,
    force: bool = False,
) -> bool:
    """Populate `record` with matched VNDB cover and localized metadata; return True if updated."""
    changed = False
    code = (lang or get_language() or "zh").strip().lower()
    if (
        cover_portrait_path is not None
        and cover_portrait_path.is_file()
        and cover_portrait_path.stat().st_size > 0
    ):
        cov_str = str(cover_portrait_path)
        if not record.cover_portrait:
            record.cover_portrait = cov_str
            changed = True
        if record.covers_by_lang.get(code) != cov_str:
            record.covers_by_lang[code] = cov_str
            changed = True
    if match is not None:
        name_low = record.name.strip().lower()
        match_names = {
            t.strip().lower()
            for t in (
                match.official_title,
                match.romanized,
                *(match.titles.values() if isinstance(match.titles, dict) else ()),
            )
            if isinstance(t, str) and t.strip()
        }
        if force or name_low in match_names:
            if not record.cover_portrait:
                for u in match.ordered_cover_urls():
                    for key_u in (u, f"portrait_crop:{u}"):
                        cached_p = cover_cache_path(key_u)
                        if cached_p.is_file() and cached_p.stat().st_size > 0:
                            record.cover_portrait = str(cached_p)
                            record.covers_by_lang.setdefault(code, str(cached_p))
                            changed = True
                            break
                    if record.cover_portrait:
                        break
            if match.released and not record.released:
                record.released = match.released
                changed = True
            if match.developer and not record.developer:
                record.developer = match.developer
                changed = True
            if match.titles:
                for lk, tv in match.titles.items():
                    if tv and record.titles.get(lk) != tv:
                        record.titles[lk] = tv
                        changed = True
            if match.developers:
                for lk, dv in match.developers.items():
                    if dv and record.developers.get(lk) != dv:
                        record.developers[lk] = dv
                        changed = True
            if match.description and not record.description and text_matches_language(match.description, "en"):
                record.description = match.description
                changed = True
            if match.descriptions:
                for lang_k, desc_v in match.descriptions.items():
                    if (
                        desc_v
                        and text_matches_language(desc_v, lang_k)
                        and record.descriptions.get(lang_k) != desc_v
                    ):
                        record.descriptions[lang_k] = desc_v
                        changed = True
            if record.description and "en" not in record.descriptions and text_matches_language(record.description, "en"):
                record.descriptions["en"] = record.description
                changed = True
            if match.screenshots and not record.valid_preview_images():
                cached_previews: list[str] = []
                for s_url in select_vndb_landscape_screenshot_urls(match.screenshots, max_count=4):
                    cp = find_cached_preview_path(s_url)
                    if cp is not None:
                        s_path = str(cp)
                        if s_path not in cached_previews:
                            cached_previews.append(s_path)
                            if len(cached_previews) >= 4:
                                break
                if cached_previews:
                    record.preview_images = cached_previews
                    changed = True
            if record.meta_version < CURRENT_META_VERSION:
                record.meta_version = CURRENT_META_VERSION
                changed = True
    return changed


def _allocate_unique_game_id(library: GameLibrary, base_slug: str, dest_dir: Path) -> str:
    """Return `base_slug` or a suffixed variant that does not collide with another game folder."""
    existing_ids = {g.game_id: g for g in library.list_games()}
    prev = existing_ids.get(base_slug)
    if prev is None:
        return base_slug
    prev_dir = safe_resolve(Path(prev.game_dir)) if prev.game_dir else None
    if prev_dir == safe_resolve(dest_dir):
        return base_slug
    for n in range(2, 1000):
        cand = f"{base_slug}_{n}"
        if cand not in existing_ids:
            return cand
    return f"{base_slug}_{int(time.time())}"


def _register_or_create_pending_compat(
    *,
    add_to_steam: bool,
    display_name: str,
    record_id: str,
    final_exe: Path,
    dest_dir: Path,
    proton: ProtonTool,
    runner: ProtonRunner,
    steam_root: Path,
    steam_user_id: str | None = None,
    restart_steam: bool = False,
    reg_backup: Path | None = None,
    old_install_rel: str = "",
    steam_japanese_locale: bool = False,
    prefix_japanese_locale: bool = True,
    use_wined3d: bool = False,
    install_jp_fonts: bool = True,
    wrapper_script: Path | None = None,
    staging_pfx: Path | None = None,
    before_user_files: set[Path] | None = None,
    winetricks_verbs: list[str] | None = None,
    extra_reg_files: list[Path] | None = None,
    title_match: TitleMatch | None = None,
    cover_portrait_path: Path | None = None,
    fetch_artwork: bool = True,
    log: LogCallback | None = None,
) -> tuple[int | None, Path, bool]:
    """Register in Steam + bootstrap `compatdata/<appid>`, or initialize a pending local prefix."""
    emit = log or (lambda _m: None)
    extra_mounts = None if _is_inside_home(dest_dir) else [dest_dir]

    if add_to_steam:
        # Fetch custom Steam artwork BEFORE stopping Steam to minimize Steam downtime.
        artwork_bundle: SteamArtworkBundle | None = None
        if fetch_artwork:
            try:
                artwork_bundle = fetch_steam_artwork(
                    display_name,
                    game_dir=dest_dir,
                    exe_path=final_exe,
                    title_match=title_match,
                    cover_portrait_path=cover_portrait_path,
                    lang=get_language(),
                    log=emit,
                )
            except Exception:
                artwork_bundle = None

        with steam_restart_guard(steam_root, restart_steam=restart_steam, log=emit):
            exe_resolved = final_exe.expanduser().resolve()
            expected_appid = compute_shortcut_appid(f'"{exe_resolved}"', display_name)
            written_art: dict[str, Path] = {}
            if artwork_bundle is not None:
                try:
                    written_art = install_steam_grid_artwork(
                        expected_appid,
                        artwork_bundle,
                        steam_root=steam_root,
                        user_id=steam_user_id,
                    )
                    if written_art:
                        emit(
                            tr(
                                "log_steam_artwork_saved",
                                count=len(written_art),
                                slots=", ".join(sorted(written_art)),
                            )
                        )
                except Exception:
                    written_art = {}

            cunny_launcher = None
            try:
                cunny_launcher = ensure_cunny_steam_launcher()
            except Exception:
                cunny_launcher = None

            appid, _, _ = register_non_steam_shortcut(
                app_name=display_name,
                exe_path=final_exe,
                proton_compat_name=proton.compat_name,
                compat_dir=None,  # Let Steam use its own compatdata/<appid>
                extra_mounts=extra_mounts,
                steam_root=steam_root,
                user_id=steam_user_id,
                japanese_locale=steam_japanese_locale,
                use_wined3d=use_wined3d,
                wrapper_script=wrapper_script,
                icon_path=written_art.get("icon"),
                cunny_launcher=cunny_launcher,
                game_id=record_id,
            )
            steam_compat = steam_root / "steamapps" / "compatdata" / str(appid)
            emit(tr("log_steam_added", appid=appid, compat=proton.compat_name))

            bootstrap_and_import_steam_compat(
                runner=runner,
                proton=proton,
                steam_compat=steam_compat,
                appid=appid,
                exe_path=final_exe,
                game_dir=dest_dir,
                reg_backup=reg_backup,
                old_install_rel=old_install_rel,
                japanese_locale=prefix_japanese_locale,
                install_jp_fonts=install_jp_fonts,
                staging_pfx=staging_pfx,
                before_user_files=before_user_files,
                winetricks_verbs=winetricks_verbs,
                extra_reg_files=extra_reg_files,
                log=emit,
            )
            return appid, steam_compat, True

    pending = data_dir() / "pending_prefixes" / record_id
    pending.parent.mkdir(parents=True, exist_ok=True)
    if pending.exists():
        shutil.rmtree(pending)
    bootstrap_and_import_steam_compat(
        runner=runner,
        proton=proton,
        steam_compat=pending,
        appid=0,
        exe_path=final_exe,
        game_dir=dest_dir,
        reg_backup=reg_backup,
        old_install_rel=old_install_rel,
        japanese_locale=prefix_japanese_locale,
        install_jp_fonts=install_jp_fonts,
        staging_pfx=staging_pfx,
        before_user_files=before_user_files,
        winetricks_verbs=winetricks_verbs,
        extra_reg_files=extra_reg_files,
        log=emit,
    )
    emit(tr("log_compat_pending", path=pending))
    return None, pending, False


def _import_reg_into(
    runner: ProtonRunner,
    proton: ProtonTool,
    compat_dir: Path,
    utf16_reg: Path,
    *,
    japanese_locale: bool = True,
    appid: str = "0",
    extra_mounts: list[Path] | None = None,
    log: LogCallback | None = None,
) -> int:
    emit = log or (lambda _m: None)
    win_reg = unix_path_to_windows_z(utf16_reg)
    mounts = [*(extra_mounts or []), utf16_reg.resolve().parent]
    res = runner.run_sync(
        proton,
        compat_dir,
        ["regedit.exe", "/S", win_reg],
        verb="waitforexitandrun",
        mounts=mounts,
        japanese_locale=japanese_locale,
        installer_mode=True,
        appid=appid,
    )
    if res.returncode != 0:
        emit(tr("log_regedit_rc", name=utf16_reg.name, code=res.returncode))
        detail = (res.stderr or res.stdout or "").strip()
        if detail:
            emit(detail[-400:])
    return res.returncode


def bootstrap_and_import_steam_compat(
    *,
    runner: ProtonRunner,
    proton: ProtonTool,
    steam_compat: Path,
    appid: int,
    exe_path: Path,
    game_dir: Path,
    reg_backup: Path | None = None,
    old_install_rel: str = "",
    japanese_locale: bool = True,
    install_jp_fonts: bool = True,
    staging_pfx: Path | None = None,
    before_user_files: set[Path] | None = None,
    winetricks_verbs: list[str] | None = None,
    extra_reg_files: list[Path] | None = None,
    log: LogCallback | None = None,
) -> tuple[int, int]:
    """Ensure `compatdata/<appid>` exists & is initialized, then import registry & fonts.

    Returns `(verified_sections, total_sections)` for `reg_backup`.
    """
    emit = log or (lambda _m: None)
    steam_compat = steam_compat.expanduser().resolve()
    steam_compat.mkdir(parents=True, exist_ok=True)
    appid_str = str(appid)
    target_pfx = resolve_wineprefix(steam_compat)
    extra_mounts = None if _is_inside_home(game_dir) else [game_dir]

    # 1. Initialize compatdata/<appid> cleanly via cached base template (with JP fonts baked in).
    fonts_prebaked = False
    if not (target_pfx / "system.reg").is_file():
        cloned = clone_prefix_from_template(
            runner=runner,
            proton=proton,
            target_compat=steam_compat,
            japanese_locale=japanese_locale,
            install_jp_fonts=install_jp_fonts,
            template_kind="base",
            log=emit,
        )
        target_pfx = resolve_wineprefix(steam_compat)
        if cloned and (target_pfx / "system.reg").is_file():
            fonts_prebaked = bool(install_jp_fonts)
        else:
            enable_casefold(target_pfx / "drive_c")
            emit(tr("log_compat_init", appid=appid))
            runner.run_sync(
                proton,
                steam_compat,
                ["wineboot.exe", "-u"],
                verb="waitforexitandrun",
                mounts=extra_mounts,
                japanese_locale=japanese_locale,
                installer_mode=True,
                appid=appid_str,
            )
            target_pfx = resolve_wineprefix(steam_compat)
            runner.wait_wineserver(proton, target_pfx, compat_dir=steam_compat, timeout=10.0)

    # 2. If system.reg still didn't appear, launch the game briefly and terminate it once created.
    target_pfx = resolve_wineprefix(steam_compat)
    if not (target_pfx / "system.reg").is_file() and exe_path.is_file():
        emit(tr("log_compat_probe_launch"))
        proc = runner.spawn(
            proton,
            steam_compat,
            [str(exe_path)],
            verb="run",
            mounts=extra_mounts,
            japanese_locale=japanese_locale,
            appid=appid_str,
            cwd=exe_path.parent,
            start_new_session=True,
        )
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            target_pfx = resolve_wineprefix(steam_compat)
            if (target_pfx / "system.reg").is_file() and (target_pfx / "user.reg").is_file():
                break
            if proc.poll() is not None:
                break
            time.sleep(0.3)
        terminate_process_group(proc, term_timeout=4.0, kill_timeout=1.0)
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        runner.wait_wineserver(proton, target_pfx, compat_dir=steam_compat, kill=True, timeout=5.0)
        runner.wait_wineserver(proton, target_pfx, compat_dir=steam_compat, timeout=5.0)

    target_pfx = resolve_wineprefix(steam_compat)
    (target_pfx / "drive_c").mkdir(parents=True, exist_ok=True)
    if not (target_pfx / "system.reg").is_file():
        emit(tr("log_compat_missing", path=steam_compat))
    else:
        emit(tr("log_compat_ready", appid=appid))

    # 3. Create compatibility symlink from old C:\<old_install_rel> -> clean game_dir.
    if old_install_rel:
        rel_parts = [p for p in old_install_rel.replace("\\", "/").split("/") if p and p != "."]
        if rel_parts and ".." not in rel_parts and not Path(old_install_rel).is_absolute():
            link_path = target_pfx / "drive_c" / Path(*rel_parts)
            if link_path.is_symlink() and not link_path.exists():
                try:
                    link_path.unlink()
                except OSError:
                    pass
            if not link_path.exists() and not link_path.is_symlink():
                link_path.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(str(game_dir.resolve()), str(link_path))

    # 3b. Preserve InstallShield metadata created in staging so future InstallShield update patches
    #     can find `setup.ilg` / product metadata and auto-detect the install folder.
    if staging_pfx is not None and staging_pfx.is_dir():
        for pf_name in ("Program Files", "Program Files (x86)"):
            src_is = staging_pfx / "drive_c" / pf_name / "InstallShield Installation Information"
            if src_is.is_dir():
                dst_is = target_pfx / "drive_c" / pf_name / "InstallShield Installation Information"
                try:
                    shutil.copytree(src_is, dst_is, dirs_exist_ok=True)
                except OSError:
                    pass

    # 4. Copy any new user config/save files created in staging `users/steamuser`.
    if staging_pfx is not None and staging_pfx.is_dir():
        copied = copy_new_user_files(staging_pfx, target_pfx, before_user_files)
        if copied > 0:
            emit(tr("log_user_files_copied", count=copied))

    # 5. Merge Japanese font substitution (when not already pre-baked) + rewritten .reg backup.
    imported_any_reg = False
    with tempfile.TemporaryDirectory(prefix="galgame_manager_reg_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        regs_to_import: list[Path] = []
        if install_jp_fonts and not fonts_prebaked:
            font_reg = prepare_japanese_fonts(
                target_pfx,
                tmp_path / "jp_fonts.reg",
                extra_font_dirs=[data_dir() / "fonts"],
                log=emit,
            )
            if font_reg is not None:
                regs_to_import.append(font_reg)
        if extra_reg_files:
            for idx, reg_path in enumerate(extra_reg_files):
                if reg_path.is_file():
                    regs_to_import.append(normalize_reg_file(reg_path, tmp_path / f"user_{idx}.reg"))
        if reg_backup is not None and reg_backup.is_file():
            regs_to_import.append(reg_backup)

        imported_any_reg = _import_reg_list(
            runner,
            proton,
            steam_compat,
            regs_to_import,
            tmp_path / "combined_import.reg",
            japanese_locale=japanese_locale,
            appid=appid_str,
            log=emit,
        )

    if winetricks_verbs:
        emit(tr("log_winetricks_run", verbs=", ".join(winetricks_verbs)))
        wt_res = runner.run_winetricks(proton, target_pfx, winetricks_verbs, compat_dir=steam_compat)
        if wt_res.returncode != 0:
            emit(tr("log_winetricks_warn", err=(wt_res.stderr or wt_res.stdout).strip()[:300]))
        imported_any_reg = True

    if reg_backup is not None and reg_backup.is_file():
        runner.wait_wineserver(proton, target_pfx, compat_dir=steam_compat, timeout=10.0)
        matched, total = verify_reg_imported(target_pfx, reg_backup)
        if total > 0:
            if matched == total:
                emit(tr("log_reg_verified", matched=matched, total=total, appid=appid))
            else:
                emit(tr("log_reg_verify_warn", matched=matched, total=total))
        return matched, total

    if imported_any_reg:
        runner.wait_wineserver(proton, target_pfx, compat_dir=steam_compat, timeout=8.0)
    return 0, 0


class InstallSession:
    """Coordinates disc mounting, staging install, clean folder move, and compatdata import."""

    def __init__(
        self,
        config: InstallConfig,
        *,
        extra_bin_dirs: list[Path] | None = None,
        udisksctl_path: Path | None = None,
        sevenzip_path: Path | None = None,
        library: GameLibrary | None = None,
        log: LogCallback | None = None,
    ) -> None:
        self.config = config
        self.log = log or (lambda _m: None)
        bins = [data_dir() / "bin", *(extra_bin_dirs or [])]
        work_dir = config.work_dir or (
            cache_dir() / "sessions" / f"{config.slug}_{os.getpid()}_{int(time.time())}"
        )
        self.mounter = DiscMountManager(
            work_dir,
            extra_bin_dirs=bins,
            udisksctl_path=udisksctl_path,
            sevenzip_path=sevenzip_path,
            log=self.log,
        )
        self._external_staging_dir: Path | None = None
        if config.compat_dir is not None:
            self.staging_compat = config.compat_dir.expanduser().resolve()
        else:
            self.staging_compat = self._choose_staging_compat_dir(config.save_dir, config.slug)
        self.runner = ProtonRunner(
            steam_root=config.steam_root,
            extra_bin_dirs=bins,
            backend=config.runner_backend,
            log=self.log,
        )
        self.library = library or GameLibrary()
        self.mounted_discs: list[MountedDisc] = []
        self.installer_candidates: list[InstallerCandidate] = []
        self.effective_mount_mode: MountMode = config.mount_mode
        self.active_disc_index: int = 1
        self.mapped_drives: list[str] = []
        self.pfx: Path | None = None
        self.before_snapshot: PrefixSnapshot | None = None
        self.after_snapshot: PrefixSnapshot | None = None
        self.process: subprocess.Popen[str] | None = None
        self.merged_conflicts: list[str] = []

    def prepare(
        self,
        *,
        progress: ProgressCallback | None = None,
        is_cancelled: CancelCheck | None = None,
    ) -> list[InstallerCandidate]:
        """Pre-mount all discs, bootstrap temporary prefix, configure DPI, fonts, and drives."""
        cfg = self.config
        self.log(tr("log_prepare_start", name=cfg.game_name, count=len(cfg.discs)))
        self.mounted_discs = self.mounter.mount_all(
            cfg.discs,
            backend=cfg.mount_backend,
            keep_converted_iso=cfg.keep_converted_iso,
            progress=progress,
            is_cancelled=is_cancelled,
        )
        if not self.mounted_discs:
            raise RuntimeError(tr("log_no_disc_mounted"))

        # 1. Bootstrap temporary Proton prefix via pre-baked staging template (or wineboot fallback).
        self.staging_compat.mkdir(parents=True, exist_ok=True)
        effective_dpi = max(96, int(cfg.installer_dpi or 96))
        staging_prebaked = clone_prefix_from_template(
            runner=self.runner,
            proton=cfg.proton,
            target_compat=self.staging_compat,
            japanese_locale=cfg.japanese_locale,
            install_jp_fonts=cfg.install_jp_fonts,
            template_kind="staging",
            staging_dpi=effective_dpi,
            log=self.log,
        )
        if not staging_prebaked:
            enable_casefold(self.staging_compat / "pfx" / "drive_c")
            self.log(tr("log_bootstrap_prefix", path=self.staging_compat, proton=cfg.proton.display_name))
            boot = self.runner.run_sync(
                cfg.proton,
                self.staging_compat,
                ["wineboot.exe", "-u"],
                verb="waitforexitandrun",
                mounts=self.mounter.compat_mount_paths(),
                japanese_locale=cfg.japanese_locale,
                installer_mode=True,
            )
            if boot.returncode != 0:
                self.log(tr("log_wineboot_rc", code=boot.returncode))
                detail = (boot.stderr or boot.stdout or "").strip()
                if detail:
                    self.log(detail[-400:])

        self.pfx = resolve_wineprefix(self.staging_compat)
        (self.pfx / "dosdevices").mkdir(parents=True, exist_ok=True)
        (self.pfx / "drive_c").mkdir(parents=True, exist_ok=True)

        reg_dir = self.mounter.work_dir / "reg"
        regs_to_import: list[Path] = []

        # 2. Resolve effective mount mode & map disc drives inside dosdevices.
        mode = cfg.mount_mode
        if mode == MountMode.AUTO:
            if len(self.mounted_discs) >= 2 and not discs_have_payload_conflicts(self.mounted_discs):
                mode = MountMode.MERGED
            else:
                mode = MountMode.HOT_SWAP
        self.effective_mount_mode = mode

        if mode == MountMode.MULTI_DRIVE:
            for md in self.mounted_discs:
                letter = chr(ord("d") + md.index - 1)
                if letter <= "y":
                    set_wine_drive_symlink(self.pfx, letter, md.slot_dir)
                    self.mapped_drives.append(letter)
                    self.log(tr("log_map_multi", letter=letter.upper(), idx=md.index, label=md.volume_label))
        elif mode == MountMode.MERGED:
            merged_dir, conflicts = self.mounter.prepare_merged_slot()
            self.merged_conflicts = conflicts
            set_wine_drive_symlink(self.pfx, "d", merged_dir)
            self.mapped_drives.append("d")
            self.active_disc_index = 1
            self.log(tr("log_map_merged", path=merged_dir))
            # Also expose Disc 2, Disc 3, ... simultaneously as E:, F:, ... CD-ROM drives
            # with their untouched volume labels/serials so installers scanning CD-ROM drives
            # for Disc 2 (e.g. Leaf / WA2) detect it automatically.
            for md in self.mounted_discs[1:]:
                letter = chr(ord("d") + md.index - 1)
                if letter <= "y":
                    set_wine_drive_symlink(self.pfx, letter, md.slot_dir)
                    self.mapped_drives.append(letter)
                    self.log(tr("log_map_multi", letter=letter.upper(), idx=md.index, label=md.volume_label))
            if conflicts:
                preview = ", ".join(conflicts[:5]) + (" ..." if len(conflicts) > 5 else "")
                self.log(tr("log_merged_conflicts", count=len(conflicts), names=preview))
        else:
            first = self.mounted_discs[0]
            active_dir, _ = self.mounter.prepare_active_slot(first, merged=False)
            set_wine_drive_symlink(self.pfx, "d", active_dir)
            self.mapped_drives.append("d")
            self.active_disc_index = 1
            self.log(tr("log_map_hotswap", label=first.volume_label))

        if not staging_prebaked or any(d not in _PREBAKED_CDROM_SET for d in self.mapped_drives):
            cdrom_reg = write_utf16le_reg(build_cdrom_reg_text(self.mapped_drives), reg_dir / "cdrom.reg")
            regs_to_import.append(cdrom_reg)

        # 3. Discover installer candidates on Disc 1 (or active/merged slot) early so per-exe
        #    HIGHDPIAWARE overrides can be included when not already pre-baked.
        scan_root = (
            self.mounter.merged_slot
            if mode == MountMode.MERGED and self.mounter.merged_slot
            else (self.mounter.active_slot or self.mounted_discs[0].slot_dir)
        )
        preferred_installer = self.mounted_discs[0].image.preferred_installer if self.mounted_discs else ""
        self.installer_candidates = find_installer_candidates(
            scan_root,
            preferred_installer=preferred_installer,
        )

        # 4. Apply installer DPI scaling + HIGHDPIAWARE + ClearType if not already pre-baked.
        if effective_dpi > 96:
            primary_exes: list[str] = []
            if cfg.installer_override:
                ov = cfg.installer_override.replace("/", "\\")
                primary_exes.append(ov if ov.lower().startswith("d:\\") else "D:\\" + ov.lstrip("\\"))
            elif self.installer_candidates:
                primary_exes.append(self.installer_candidates[0].windows_path)
            extra_exes = [p for p in primary_exes if p.lower() not in _PREBAKED_HIGH_DPI_SET]
            if not staging_prebaked or extra_exes:
                dpi_reg = write_utf16le_reg(
                    build_dpi_reg_text(effective_dpi, high_dpi_exes=primary_exes),
                    reg_dir / "dpi.reg",
                )
                regs_to_import.append(dpi_reg)
            self.log(tr("log_apply_dpi", dpi=effective_dpi, pct=round(effective_dpi * 100 / 96)))

        # 5. Optional Japanese fonts + FontSubstitutes + ClearType (skipped when pre-baked).
        if cfg.install_jp_fonts and not staging_prebaked:
            font_reg = prepare_japanese_fonts(
                self.pfx,
                reg_dir / "jp_fonts.reg",
                extra_font_dirs=[data_dir() / "fonts"],
                log=self.log,
            )
            if font_reg is not None:
                regs_to_import.append(font_reg)

        # 6. Optional user-supplied .reg files.
        for idx, reg_path in enumerate(cfg.reg_files_to_import):
            norm = normalize_reg_file(reg_path, reg_dir / f"user_{idx}.reg")
            self.log(tr("log_import_user_reg", name=reg_path.name))
            regs_to_import.append(norm)

        # Import any remaining registry files in a single Proton regedit.exe invocation.
        ran_wine_in_prepare = not staging_prebaked
        if _import_reg_list(
            self.runner,
            cfg.proton,
            self.staging_compat,
            regs_to_import,
            reg_dir / "prepare_combined.reg",
            japanese_locale=cfg.japanese_locale,
            extra_mounts=self.mounter.compat_mount_paths(),
            log=self.log,
        ):
            ran_wine_in_prepare = True

        # 7. Optional winetricks presets.
        if cfg.winetricks_verbs:
            self.log(tr("log_winetricks_run", verbs=", ".join(cfg.winetricks_verbs)))
            wt_res = self.runner.run_winetricks(cfg.proton, self.pfx, cfg.winetricks_verbs)
            if wt_res.returncode != 0:
                self.log(tr("log_winetricks_warn", err=(wt_res.stderr or wt_res.stdout).strip()[:300]))
            ran_wine_in_prepare = True

        # 8. Flush wineserver BEFORE snapshotting only when Wine actually ran in staging_compat.
        if ran_wine_in_prepare:
            self.runner.wait_wineserver(cfg.proton, self.pfx, compat_dir=self.staging_compat, timeout=8.0)
        self.before_snapshot = take_prefix_snapshot(self.pfx)

        if not self.installer_candidates:
            self.log(tr("log_no_installer_found"))
        else:
            self.log(
                tr(
                    "log_installer_found",
                    path=self.installer_candidates[0].windows_path,
                    source=self.installer_candidates[0].source,
                )
            )
        return self.installer_candidates

    def launch_installer(self, installer_rel_path: str | None = None) -> subprocess.Popen[str]:
        """Launch the Windows installer using its `D:\\...` path."""
        if self.pfx is None or not self.mounted_discs:
            raise RuntimeError("prepare() must be called before launch_installer().")

        rel = installer_rel_path or self.config.installer_override
        if not rel:
            if not self.installer_candidates:
                raise FileNotFoundError(tr("log_no_installer_found"))
            rel = self.installer_candidates[0].relative_path

        if rel.lower().startswith(("d:\\", "d:/")):
            win_cmd = rel.replace("/", "\\")
            rel_clean = rel[3:].replace("\\", "/")
        else:
            rel_clean = rel.replace("\\", "/").lstrip("/")
            win_cmd = "D:\\" + rel_clean.replace("/", "\\")

        args = ["msiexec", "/i", win_cmd] if win_cmd.lower().endswith(".msi") else [win_cmd]

        disc_cwd = self.pfx / "dosdevices" / "d:"
        sub_parent = (disc_cwd / rel_clean).parent
        cwd = sub_parent if sub_parent.is_dir() else (disc_cwd if disc_cwd.is_dir() else None)

        self.log(tr("log_launch_installer", cmd=win_cmd))
        self.process = self.runner.spawn(
            self.config.proton,
            self.staging_compat,
            args,
            verb="waitforexitandrun",
            mounts=self.mounter.compat_mount_paths(),
            japanese_locale=self.config.japanese_locale,
            use_wined3d=self.config.use_wined3d,
            installer_mode=True,
            extra_env=self.config.extra_env,
            cwd=cwd,
            start_new_session=True,
        )
        return self.process

    def swap_disc(self, disc_index: int) -> MountedDisc:
        """Atomically swap active disc `D:` in-place to `disc_index` (1-based) without unmounting.

        Updates `slot_active` in-place (preserving its directory inode) so installers whose
        Unix `cwd` is pinned to `D:\\` immediately see the swapped disc's files and volume label.
        """
        if self.pfx is None:
            raise RuntimeError("Prefix is not initialized.")
        target = next((m for m in self.mounted_discs if m.index == disc_index), None)
        if target is None:
            raise ValueError(f"Invalid disc index: {disc_index}")
        # Switch slot_active in-place to the pure target disc (preserving cwd inode)
        # with target's exact files, .windows-label, and .windows-serial.
        active_dir, _ = self.mounter.prepare_active_slot(target, merged=False)
        set_wine_drive_symlink(self.pfx, "d", active_dir)
        self.active_disc_index = disc_index
        self.log(
            tr(
                "log_swapped_disc",
                idx=target.index,
                name=target.image.display_name,
                label=target.volume_label,
            )
        )
        return target

    def launch_winecfg(self) -> subprocess.Popen[str]:
        """Open `winecfg` inside the active temporary prefix."""
        return self.runner.spawn(
            self.config.proton,
            self.staging_compat,
            ["winecfg.exe"],
            verb="runinprefix",
            mounts=self.mounter.compat_mount_paths(),
            japanese_locale=self.config.japanese_locale,
        )

    def terminate_installer(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.log(tr("log_terminating"))
            terminate_process_group(self.process, term_timeout=5.0, kill_timeout=2.0)
            if self.pfx is not None and self.pfx.is_dir():
                self.runner.wait_wineserver(
                    self.config.proton,
                    self.pfx,
                    compat_dir=self.staging_compat,
                    kill=True,
                    timeout=5.0,
                )

    def scan_installed_executables(self) -> tuple[list[ExecutableCandidate], int]:
        """Flush wineserver, diff the staging prefix, and count clean new registry values."""
        if self.pfx is None or self.before_snapshot is None:
            return [], 0
        self.runner.wait_wineserver(self.config.proton, self.pfx, compat_dir=self.staging_compat, timeout=10.0)
        self.after_snapshot = take_prefix_snapshot(self.pfx)
        candidates = find_new_executables(self.pfx, self.before_snapshot, self.after_snapshot)

        probe_diff = self.mounter.work_dir / "reg" / "staging_diff.reg"
        changed = export_reg_diff(self.before_snapshot, self.after_snapshot, probe_diff, filter_noise=True)
        if changed > 0:
            self.log(tr("log_reg_diff_found", count=changed))
        return candidates, changed

    def _move_game_out_of_staging(
        self,
        selected_exe: Path,
        dest_dir: Path,
    ) -> tuple[Path, str | None, str]:
        """Move only the clean installed game folder into `dest_dir`.

        Returns `(final_exe, old_win_dir, old_install_rel)`.
        """
        assert self.pfx is not None
        drive_c = (self.pfx / "drive_c").resolve()
        exe_resolved = selected_exe.resolve()
        try:
            exe_resolved.relative_to(drive_c)
        except ValueError:
            return exe_resolved, None, ""

        src_game_dir = detect_installed_game_dir(drive_c, exe_resolved, self.before_snapshot)
        if src_game_dir is not None:
            rel_exe = exe_resolved.relative_to(src_game_dir)
            old_win_dir = unix_path_to_windows_c(drive_c, src_game_dir)
            old_rel = str(src_game_dir.relative_to(drive_c))
            dest_dir.parent.mkdir(parents=True, exist_ok=True)
            _remove_empty_dir(dest_dir)
            self.log(tr("log_moving_game", src=src_game_dir, dst=dest_dir))
            shutil.move(str(src_game_dir), str(dest_dir))
            final_exe = (dest_dir / rel_exe).resolve()
            return final_exe, old_win_dir, old_rel

        parent = exe_resolved.parent
        dest_dir.mkdir(parents=True, exist_ok=True)
        before_dirs = self.before_snapshot.dirs if self.before_snapshot and self.before_snapshot.dirs else set()
        before_exes = self.before_snapshot.exes if self.before_snapshot else set()
        for entry in list(parent.iterdir()):
            resolved = entry.resolve()
            if entry.is_dir() and resolved in before_dirs:
                continue
            if entry.is_file() and entry.suffix.lower() == ".exe" and resolved in before_exes:
                continue
            self.log(tr("log_moving_game", src=entry, dst=dest_dir / entry.name))
            shutil.move(str(entry), str(dest_dir / entry.name))
        final_exe = (dest_dir / exe_resolved.name).resolve()
        old_win_dir = unix_path_to_windows_c(drive_c, parent)
        return final_exe, old_win_dir, ""

    def finalize_steam_and_library(
        self,
        exe_path: Path,
        *,
        add_to_steam: bool = True,
        steam_user_id: str | None = None,
        steam_app_name: str | None = None,
        restart_steam: bool = False,
        title_match: TitleMatch | None = None,
        cover_portrait_path: Path | None = None,
        fetch_artwork: bool = True,
    ) -> ManagedGame:
        """Move clean game folder, register in Steam, initialize compatdata, and import registry."""
        if self.pfx is None:
            raise RuntimeError("Prefix is not initialized.")
        cfg = self.config
        display_name = (steam_app_name or "").strip() or cfg.game_name
        steam_root = (cfg.steam_root or default_steam_root()).expanduser()

        # 1. Move clean game folder to save_dir.
        dest_dir = _pick_unique_dir(cfg.save_dir.expanduser().resolve())
        final_exe, old_win_dir, old_install_rel = self._move_game_out_of_staging(exe_path, dest_dir)
        if old_win_dir is None and not old_install_rel:
            dest_dir = final_exe.parent

        # Resolve unique game_id BEFORE writing registry backups, wrapper scripts, or pending prefixes.
        record_id = _allocate_unique_game_id(self.library, cfg.slug, dest_dir)

        # 2. Export cleaned standard .reg (rewritten to Z:\... plus untouched raw backup).
        reg_backup: Path | None = None
        if self.before_snapshot is not None and self.after_snapshot is not None:
            backup_dir = data_dir() / "reg_backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup_path = backup_dir / f"{record_id}.reg"
            raw_backup = backup_dir / f"{record_id}_raw.reg"
            count = export_reg_diff(
                self.before_snapshot,
                self.after_snapshot,
                backup_path,
                filter_noise=True,
                old_win_dir=old_win_dir,
                new_unix_dir=dest_dir,
            )
            if count > 0:
                export_reg_diff(
                    self.before_snapshot,
                    self.after_snapshot,
                    raw_backup,
                    filter_noise=True,
                )
                reg_backup = backup_path
                self.log(tr("log_reg_saved", count=count, path=backup_path))

        # 3. Optionally prepare runtime disc-mount wrapper, then register in Steam & bootstrap compatdata.
        wrapper_script: Path | None = None
        if (
            add_to_steam
            and cfg.keep_disc_on_launch
            and self.mounted_discs
            and not self.mounted_discs[0].image.is_local_dir
        ):
            short_appid = compute_shortcut_appid(f'"{final_exe}"', display_name)
            steam_compat = steam_root / "steamapps" / "compatdata" / str(short_appid)
            first = self.mounted_discs[0]
            persistent_iso = first.image.primary_path
            if not first.image.can_direct_mount and cfg.keep_converted_iso:
                cand = first.image.primary_path.parent / f"{first.image.primary_path.stem}.galgame_manager.iso"
                if cand.is_file():
                    persistent_iso = cand
            if first.image.can_direct_mount or persistent_iso != first.image.primary_path:
                wrapper_script = create_disc_mount_wrapper(
                    record_id,
                    persistent_iso,
                    steam_compat,
                    volume_label=first.volume_label,
                )

        appid, final_compat, uses_steam_compat = _register_or_create_pending_compat(
            add_to_steam=add_to_steam,
            display_name=display_name,
            record_id=record_id,
            final_exe=final_exe,
            dest_dir=dest_dir,
            proton=cfg.proton,
            runner=self.runner,
            steam_root=steam_root,
            steam_user_id=steam_user_id,
            restart_steam=restart_steam,
            reg_backup=reg_backup,
            old_install_rel=old_install_rel,
            steam_japanese_locale=cfg.steam_japanese_locale,
            prefix_japanese_locale=cfg.japanese_locale,
            use_wined3d=cfg.use_wined3d,
            install_jp_fonts=cfg.install_jp_fonts,
            wrapper_script=wrapper_script,
            staging_pfx=self.pfx,
            before_user_files=self.before_snapshot.user_files if self.before_snapshot else None,
            winetricks_verbs=cfg.winetricks_verbs or None,
            extra_reg_files=cfg.reg_files_to_import or None,
            title_match=title_match,
            cover_portrait_path=cover_portrait_path,
            fetch_artwork=fetch_artwork,
            log=self.log,
        )

        record = ManagedGame(
            game_id=record_id,
            name=display_name,
            compat_dir=str(final_compat.resolve()),
            exe_path=str(final_exe),
            proton_compat_name=cfg.proton.compat_name,
            steam_appid=appid,
            game_dir=str(dest_dir),
            reg_backup=str(reg_backup) if reg_backup else None,
            old_install_rel=old_install_rel,
            uses_steam_compat=uses_steam_compat,
            japanese_locale=cfg.steam_japanese_locale,
            use_wined3d=cfg.use_wined3d,
            disc_images=[str(d.primary_path) for d in cfg.discs],
            wrapper_script=str(wrapper_script) if wrapper_script else None,
        )
        apply_title_match_metadata(record, title_match, cover_portrait_path=cover_portrait_path)
        self.library.upsert(record)
        return record

    def _choose_staging_compat_dir(self, save_dir: Path, slug: str) -> Path:
        """Keep staging prefix on the same filesystem as `save_dir` when on another mount.

        Avoids a multi-gigabyte cross-device copy during `shutil.move` when
        installing to an SD card or external drive (turns move into an O(1) rename).
        """
        default_staging = self.mounter.work_dir / "staging_compat"
        try:
            save_parent = save_dir.expanduser().resolve().parent
            anchor = save_parent
            while not anchor.exists() and anchor != anchor.parent:
                anchor = anchor.parent
            work_anchor = self.mounter.work_dir
            while not work_anchor.exists() and work_anchor != work_anchor.parent:
                work_anchor = work_anchor.parent
            if anchor.exists() and work_anchor.exists():
                if os.stat(anchor).st_dev != os.stat(work_anchor).st_dev and os.access(anchor, os.W_OK):
                    save_parent.mkdir(parents=True, exist_ok=True)
                    ext = save_parent / f".galgame_staging_{slug}_{os.getpid()}"
                    self._external_staging_dir = ext
                    return ext
        except OSError:
            pass
        return default_staging

    def cleanup(self) -> list[str]:
        """Terminate any active installer, remove drive symlinks, unmount discs, and delete staging."""
        self.terminate_installer()
        if self.process is not None and self.process.stdout is not None:
            try:
                self.process.stdout.close()
            except OSError:
                pass
        if self.pfx is not None and self.pfx.exists():
            for letter in list(self.mapped_drives):
                clear_wine_drive_symlink(self.pfx, letter)
        self.mapped_drives.clear()
        errors = self.mounter.cleanup()
        if self._external_staging_dir is not None and self._external_staging_dir.exists():
            try:
                shutil.rmtree(self._external_staging_dir)
            except OSError as exc:
                errors.append(tr("err_rm_work", err=exc))
        if errors:
            for err in errors:
                self.log(tr("log_cleanup_warn", err=err))
        else:
            self.log(tr("log_cleanup_done"))
        return errors


def _safe_file_size(path: Path) -> int:
    try:
        return path.stat().st_size if path.is_file() else 0
    except OSError:
        return 0


def scan_game_folder_executables(folder: Path, *, max_depth: int = 3) -> list[ExecutableCandidate]:
    """Scan an existing game folder for `.exe` candidates ranked by likelihood."""
    root = folder.expanduser().resolve()
    if not root.is_dir():
        return []
    root_depth = len(root.parts)
    candidates: list[ExecutableCandidate] = []
    seen: set[Path] = set()
    for dirpath, dirnames, filenames in os.walk(root):
        cur = Path(dirpath)
        if len(cur.parts) - root_depth >= max_depth:
            dirnames[:] = []
        for fname in filenames:
            if not fname.lower().endswith(".exe"):
                continue
            p = (cur / fname).resolve()
            if p in seen or not p.is_file():
                continue
            seen.add(p)
            score = _score_exe_candidate(p, from_shortcut=False)
            candidates.append(
                ExecutableCandidate(
                    exe_path=p,
                    display_name=p.stem,
                    source="new_exe",
                    score=score,
                )
            )
    candidates.sort(
        key=lambda c: (c.score, _safe_file_size(c.exe_path)),
        reverse=True,
    )
    return candidates


_PATCHED_EXE_HINT_RE = re.compile(
    r"(?:^|[_\-\.\s])(cn|chs|cht|zh|sc|tc|han|hanhua|patch|mod|crack|nodvd)(?:$|[_\-\.\s\d])"
    r"|[\u4e00-\u9fff]",
    re.IGNORECASE,
)


def collect_game_executables(game: ManagedGame) -> list[ExecutableCandidate]:
    """Collect launchable `.exe` candidates for an installed game across game and Proton folders.

    `source` is `"current"`, `"game_dir"`, or `"proton_dir"`. The current executable appears
    first when present, followed by newly added or localized executables (such as `CN.exe`)
    and other candidates ranked by likelihood.
    """
    results: list[ExecutableCandidate] = []
    seen: set[Path] = set()

    current_exe = safe_resolve(Path(game.exe_path)) if game.exe_path else None
    has_current = False
    if current_exe is not None and current_exe.is_file():
        seen.add(current_exe)
        has_current = True
        results.append(
            ExecutableCandidate(
                exe_path=current_exe,
                display_name=current_exe.name,
                source="current",
                score=10_000,
            )
        )

    scan_dirs: list[tuple[Path, str]] = []
    seen_dirs: set[Path] = set()

    def _add_scan_dir(path: Path | None, source_tag: str) -> None:
        if path is None:
            return
        resolved = safe_resolve(path)
        if resolved.is_dir() and resolved not in seen_dirs:
            seen_dirs.add(resolved)
            scan_dirs.append((resolved, source_tag))

    if game.game_dir:
        _add_scan_dir(Path(game.game_dir), "game_dir")
    if current_exe is not None:
        _add_scan_dir(current_exe.parent, "game_dir")
    proton_dir = locate_proton_game_dir(
        compat_dir=game.compat_dir,
        steam_appid=game.steam_appid,
        old_install_rel=game.old_install_rel,
        game_dir=game.game_dir,
        exe_path=game.exe_path,
        game_name=game.name,
    )
    _add_scan_dir(proton_dir, "proton_dir")

    others: list[ExecutableCandidate] = []
    for folder, source_tag in scan_dirs:
        for cand in scan_game_folder_executables(folder, max_depth=3):
            rp = safe_resolve(cand.exe_path)
            if rp in seen:
                continue
            seen.add(rp)
            score = cand.score
            if _PATCHED_EXE_HINT_RE.search(rp.stem) and not IGNORED_EXE_RE.search(rp.stem):
                score += 45
            others.append(
                ExecutableCandidate(
                    exe_path=rp,
                    display_name=rp.name,
                    source=source_tag,
                    score=score,
                )
            )

    others.sort(
        key=lambda c: (c.score, _safe_file_size(c.exe_path)),
        reverse=True,
    )
    if has_current:
        results.extend(others)
        return results
    return others


def import_existing_game(
    source_dir: Path,
    selected_exe: Path,
    *,
    display_name: str,
    proton: ProtonTool,
    add_to_steam: bool = True,
    steam_user_id: str | None = None,
    steam_root: Path | None = None,
    save_root: Path | None = None,
    library: GameLibrary | None = None,
    runner: ProtonRunner | None = None,
    restart_steam: bool = True,
    install_jp_fonts: bool = True,
    title_match: TitleMatch | None = None,
    cover_portrait_path: Path | None = None,
    fetch_artwork: bool = True,
    log: LogCallback | None = None,
) -> ManagedGame:
    """Move an existing game folder into the Galgame library directory and register it."""
    emit = log or (lambda _m: None)
    src_dir = source_dir.expanduser().resolve()
    exe_resolved = selected_exe.expanduser().resolve()
    if not src_dir.is_dir():
        raise FileNotFoundError(str(src_dir))
    if not exe_resolved.is_file():
        raise FileNotFoundError(str(exe_resolved))

    clean_name = display_name.strip() or src_dir.name
    dest_root = (save_root or default_prefixes_dir()).expanduser().resolve()
    dest_root.mkdir(parents=True, exist_ok=True)

    if src_dir == dest_root or src_dir in dest_root.parents:
        raise ValueError(tr("import_invalid_root"))

    rel_exe: Path | None = None
    try:
        rel_exe = exe_resolved.relative_to(src_dir)
    except ValueError:
        rel_exe = None

    if src_dir.parent == dest_root:
        dest_dir = src_dir
    else:
        desired = dest_root / safe_folder_name(clean_name)
        dest_dir = _pick_unique_dir(desired)
        _remove_empty_dir(dest_dir)
        emit(tr("log_moving_game", src=src_dir, dst=dest_dir))
        shutil.move(str(src_dir), str(dest_dir))
        dest_dir = dest_dir.resolve()

    final_exe = (dest_dir / rel_exe).resolve() if rel_exe is not None else exe_resolved
    if not final_exe.is_file():
        raise FileNotFoundError(str(final_exe))

    lib = library or GameLibrary()
    slug = _allocate_unique_game_id(lib, slugify_game_name(clean_name), dest_dir)

    s_root = (steam_root or default_steam_root()).expanduser()
    p_runner = runner or ProtonRunner(
        steam_root=s_root,
        extra_bin_dirs=[data_dir() / "bin"],
        log=emit,
    )
    appid, final_compat, uses_steam_compat = _register_or_create_pending_compat(
        add_to_steam=add_to_steam,
        display_name=clean_name,
        record_id=slug,
        final_exe=final_exe,
        dest_dir=dest_dir,
        proton=proton,
        runner=p_runner,
        steam_root=s_root,
        steam_user_id=steam_user_id,
        restart_steam=restart_steam,
        steam_japanese_locale=False,
        prefix_japanese_locale=True,
        use_wined3d=False,
        install_jp_fonts=install_jp_fonts,
        title_match=title_match,
        cover_portrait_path=cover_portrait_path,
        fetch_artwork=fetch_artwork,
        log=emit,
    )

    record = ManagedGame(
        game_id=slug,
        name=clean_name,
        compat_dir=str(final_compat.resolve()),
        exe_path=str(final_exe),
        proton_compat_name=proton.compat_name,
        steam_appid=appid,
        game_dir=str(dest_dir),
        reg_backup=None,
        old_install_rel="",
        uses_steam_compat=uses_steam_compat,
        japanese_locale=False,
        use_wined3d=False,
        disc_images=[],
        wrapper_script=None,
    )
    apply_title_match_metadata(record, title_match, cover_portrait_path=cover_portrait_path)
    lib.upsert(record)
    return record
