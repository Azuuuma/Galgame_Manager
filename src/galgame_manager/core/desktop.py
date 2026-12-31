"""Desktop entry and hicolor vector icon management (standard library only)."""

from __future__ import annotations

import shutil
import stat
import subprocess
from pathlib import Path

from ..config import data_dir, xdg_data_home
from ..i18n import TRANSLATIONS
from .utils import atomic_write_text


def _escape_desktop_exec_arg(value: str) -> str:
    """Escape a single argument for inclusion inside double quotes in a `.desktop` Exec line."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    # `.desktop` string values unescape `\` once before Exec tokenization, and `%` starts field codes.
    return escaped.replace("\\", "\\\\").replace("%", "%%")


def app_icon_svg_path() -> Path:
    """Return the bundled scalable SVG icon path."""
    return Path(__file__).resolve().parents[1] / "assets" / "app_icon.svg"


def ensure_hicolor_app_icon(*, update_cache: bool = False) -> str:
    """Install the scalable SVG icon into the user's hicolor icon theme.

    Returns the icon theme name (`galgame_manager` or fallback `media-optical`).
    """
    svg_src = app_icon_svg_path()
    if not svg_src.is_file():
        return "media-optical"

    xdg_data = xdg_data_home()
    hicolor = xdg_data / "icons" / "hicolor"
    svg_dst = hicolor / "scalable" / "apps" / "galgame_manager.svg"
    try:
        src_bytes = svg_src.read_bytes()
        if not svg_dst.is_file() or svg_dst.read_bytes() != src_bytes:
            svg_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(svg_src, svg_dst)
        # Remove legacy pre-rasterized PNGs so KWin/Qt always renders the crisp vector SVG.
        for sz in (64, 128, 256, 512):
            stale_png = hicolor / f"{sz}x{sz}" / "apps" / "galgame_manager.png"
            if stale_png.is_file():
                stale_png.unlink(missing_ok=True)
        if update_cache and shutil.which("gtk-update-icon-cache"):
            subprocess.run(
                ["gtk-update-icon-cache", "-f", "-t", str(hicolor)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        return "galgame_manager"
    except OSError:
        return "media-optical"


def _desktop_entry_content(launch_sh: Path, icon_name: str) -> str:
    name_en = TRANSLATIONS["en"]["app_title"]
    name_zh = TRANSLATIONS["zh"]["app_title"]
    name_ja = TRANSLATIONS["ja"]["app_title"]
    comment_en = TRANSLATIONS["en"]["desktop_comment"]
    comment_zh = TRANSLATIONS["zh"]["desktop_comment"]
    comment_ja = TRANSLATIONS["ja"]["desktop_comment"]
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={name_en}\n"
        f"Name[zh_CN]={name_zh}\n"
        f"Name[zh]={name_zh}\n"
        f"Name[ja]={name_ja}\n"
        f"Comment={comment_en}\n"
        f"Comment[zh_CN]={comment_zh}\n"
        f"Comment[zh]={comment_zh}\n"
        f"Comment[ja]={comment_ja}\n"
        f'Exec=bash "{_escape_desktop_exec_arg(str(launch_sh))}"\n'
        f"Icon={icon_name}\n"
        "Terminal=false\n"
        "Categories=Game;Utility;\n"
        "StartupNotify=true\n"
        "StartupWMClass=Galgame_Manager\n"
    )


def create_desktop_shortcuts(*, only_existing: bool = False) -> list[Path]:
    """Create or refresh `.desktop` launchers in Applications menu and Desktop."""
    app_home = data_dir()
    launch_sh = app_home / "app" / "launch.sh"
    if not launch_sh.is_file():
        repo_root = Path(__file__).resolve().parents[3]
        if (repo_root / "launch.sh").is_file():
            launch_sh = repo_root / "launch.sh"

    icon_name = ensure_hicolor_app_icon(update_cache=True)
    content = _desktop_entry_content(launch_sh, icon_name)

    xdg_data = xdg_data_home()
    apps_dir = xdg_data / "applications"
    app_entry = apps_dir / "galgame_manager.desktop"
    desktop = Path.home() / "Desktop"
    desk_entry = desktop / "Galgame_Manager.desktop"

    written: list[Path] = []
    if not only_existing or app_entry.is_file():
        atomic_write_text(app_entry, content)
        app_entry.chmod(app_entry.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        written.append(app_entry)
        if shutil.which("update-desktop-database"):
            subprocess.run(
                ["update-desktop-database", str(apps_dir)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )

    if desktop.is_dir() and (not only_existing or desk_entry.is_file()):
        atomic_write_text(desk_entry, content)
        desk_entry.chmod(desk_entry.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        written.append(desk_entry)
    return written
