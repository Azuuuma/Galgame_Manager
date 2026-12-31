"""Shared data models for Galgame_Manager."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
import re
import time

_HIRAGANA_RE = re.compile(r"[\u3041-\u3096]")
_KATAKANA_RE = re.compile(r"[\u30a1-\u30fa]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_RE = re.compile(r"[A-Za-z]")
# High-frequency Simplified Chinese characters absent from standard Japanese Joyo kanji.
_ZH_MARKER_RE = re.compile(r"[\u8fd9\u4eec\u4e3a\u4e2a\u8bf4\u6ca1\u8fd8\u5bf9\u8fdb\u7ecf\u8fc7\u53d1\u73b0]")

CURRENT_META_VERSION = 4


def text_matches_language(text: str, lang: str) -> bool:
    """Return True when `text` genuinely contains prose in target UI language `lang`."""
    s = (text or "").strip()
    if not s:
        return False
    code = (lang or "en").strip().lower()
    hira = len(_HIRAGANA_RE.findall(s))
    kata = len(_KATAKANA_RE.findall(s))
    cjk = len(_CJK_RE.findall(s))
    kana = hira + kata
    total_east = kana + cjk
    if code == "ja":
        if total_east == 0 or kana < 2:
            return False
        if total_east < 24:
            # Allow concise kanji-heavy Japanese blurbs unless clearly Chinese prose quoting Japanese names.
            zh_hits = len(_ZH_MARKER_RE.findall(s))
            if zh_hits >= 2 and hira * 100 < total_east * 18:
                return False
            return True
        # Genuine Japanese prose always carries a substantial share of hiragana particles/inflections,
        # preventing Chinese synopses that quote Japanese names or titles from passing as Japanese.
        return hira >= 4 and (
            hira * 100 >= total_east * 18
            or (hira * 100 >= total_east * 10 and kana * 100 >= total_east * 35)
        )
    if code == "zh":
        return cjk >= 2 and hira < max(4, cjk // 6) and kana < max(5, cjk // 4)
    if code == "en":
        latin = len(_LATIN_RE.findall(s))
        return latin >= 4 and latin > total_east
    return True


def select_localized_description(
    description: str,
    descriptions: dict[str, str] | None,
    lang: str,
    *,
    strict: bool = False,
) -> str:
    """Return localized synopsis for `lang` (`zh`/`ja`/`en`).

    When `strict=True`, only returns a synopsis matching `lang` (never another language).
    When `strict=False`, falls back to `description` or any other available language entry.
    """
    code = (lang or "en").strip().lower()
    if isinstance(descriptions, dict):
        localized = descriptions.get(code, "")
        if isinstance(localized, str) and localized.strip():
            if text_matches_language(localized, code):
                return localized.strip()
    if strict:
        if code == "en":
            fallback = description.strip() if isinstance(description, str) else ""
            if fallback and text_matches_language(fallback, "en"):
                return fallback
        return ""
    fallback = description.strip() if isinstance(description, str) else ""
    if fallback:
        return fallback
    if isinstance(descriptions, dict):
        for cand_lang in ("en", "ja", "zh", *descriptions.keys()):
            val = descriptions.get(cand_lang, "")
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


class MountMode(str, Enum):
    """How pre-mounted discs are exposed inside the Wine/Proton prefix."""

    AUTO = "auto"
    """Merge non-conflicting multi-disc images on D: automatically; fall back to hot-swap on conflicts."""

    HOT_SWAP = "hot_swap"
    """Map D: to a persistent active slot updated in-place across discs mid-install."""

    MULTI_DRIVE = "multi_drive"
    """Map each disc simultaneously to D:, E:, F:, ... as CD-ROM drives."""

    MERGED = "merged"
    """Merge all discs into a single zero-copy symlink tree on D:."""


class MountBackend(str, Enum):
    """How an individual disc image is turned into a readable directory."""

    AUTO = "auto"
    """Prefer built-in silent FUSE mount; fall back to 7zz extraction or udisksctl if needed."""

    UDISKS = "udisks"
    """Mount via udisksctl loop-setup + mount (requires direct or converted ISO)."""

    EXTRACT = "extract"
    """Extract real files to a temporary directory via 7zz."""


class RunnerBackend(str, Enum):
    """How Proton is launched on SteamOS."""

    AUTO = "auto"
    """Prefer Steam Linux Runtime (sniper/soldier) + Proton, fallback to umu-run."""

    STEAM_PROTON = "steam_proton"
    """Invoke Steam's Proton via SteamLinuxRuntime _v2-entry-point directly."""

    UMU = "umu"
    """Invoke Proton via umu-run."""


@dataclass(slots=True)
class SectorLayout:
    """Detected sector geometry of a disc image."""

    sector_size: int
    data_offset: int
    mode_name: str
    filesystem: str  # "ISO9660", "UDF", "ISO9660+UDF", "LOCAL", "UNKNOWN"
    pre_skip: int = 0
    mds_media_type: str | None = None
    mds_sector_size: int | None = None

    @property
    def is_standard_iso(self) -> bool:
        return self.sector_size == 2048 and self.data_offset == 0 and self.pre_skip == 0


@dataclass(slots=True)
class DiscImage:
    """A logical installation source (optical disc image or local EXE installer folder)."""

    primary_path: Path
    data_files: list[Path]
    descriptor_path: Path | None = None
    display_name: str = ""
    volume_label: str = ""
    total_size: int = 0
    layout: SectorLayout | None = None
    notes: list[str] = field(default_factory=list)
    is_local_dir: bool = False
    preferred_installer: str = ""

    @property
    def is_split(self) -> bool:
        return (not self.is_local_dir) and len(self.data_files) > 1

    @property
    def can_direct_mount(self) -> bool:
        if self.is_local_dir:
            return True
        if self.is_split or self.layout is None:
            return False
        if self.layout.filesystem == "UNKNOWN":
            return False
        return self.layout.is_standard_iso

    @property
    def format_tag(self) -> str:
        if self.is_local_dir:
            return "EXE"
        exts = [p.suffix.lower().lstrip(".") for p in self.data_files]
        if self.descriptor_path is not None:
            dext = self.descriptor_path.suffix.lower().lstrip(".")
            if dext not in exts:
                exts.insert(0, dext)
        tag = "/".join(dict.fromkeys(exts)).upper() or "RAW"
        if self.is_split:
            tag += f" x{len(self.data_files)}"
        return tag


@dataclass(slots=True)
class MountedDisc:
    """A prepared, readable disc belonging to an active install session."""

    index: int  # 1-based disc index
    image: DiscImage
    mount_point: Path  # read-only FUSE/udisksctl mount, extracted dir, or local EXE dir
    slot_dir: Path  # writable wrapper dir with .windows-label (or merged target)
    volume_label: str
    backend_used: str  # "dir" | "fuse" | "udisks" | "extract"
    loop_device: str | None = None
    converted_iso: Path | None = None
    extracted_dir: Path | None = None
    fuse_process: object | None = None


@dataclass(slots=True)
class InstallerCandidate:
    """A candidate installer executable discovered inside Disc 1."""

    relative_path: str  # relative to disc root using forward slashes, e.g. "setup.exe"
    source: str  # "autorun.inf" | "selected_exe" | "root_scan" | "subdir_scan"
    score: int = 0

    @property
    def windows_path(self) -> str:
        return "D:\\" + self.relative_path.replace("/", "\\").lstrip("\\")


@dataclass(slots=True)
class ProtonTool:
    """A discovered Proton or custom compatibility tool installation."""

    display_name: str
    compat_name: str  # Name written into Steam config.vdf CompatToolMapping
    root_dir: Path
    proton_script: Path
    is_custom: bool = False
    required_runtime_appid: str | None = None


@dataclass(slots=True)
class InstallConfig:
    """User configuration for an installation session."""

    game_name: str
    slug: str
    discs: list[DiscImage]
    save_dir: Path
    proton: ProtonTool
    compat_dir: Path | None = None
    mount_mode: MountMode = MountMode.HOT_SWAP
    mount_backend: MountBackend = MountBackend.AUTO
    runner_backend: RunnerBackend = RunnerBackend.AUTO
    installer_dpi: int | None = None
    japanese_locale: bool = True
    steam_japanese_locale: bool = False
    install_jp_fonts: bool = True
    winetricks_verbs: list[str] = field(default_factory=list)
    use_wined3d: bool = False
    extra_env: dict[str, str] = field(default_factory=dict)
    keep_converted_iso: bool = False
    keep_disc_on_launch: bool = False
    installer_override: str | None = None
    work_dir: Path | None = None
    steam_root: Path | None = None
    reg_files_to_import: list[Path] = field(default_factory=list)


@dataclass(slots=True)
class ExecutableCandidate:
    """A candidate game executable discovered inside drive_c after installation."""

    exe_path: Path
    display_name: str
    source: str  # "shortcut" | "new_exe" | "current" | "game_dir" | "proton_dir"
    score: int = 0
    shortcut_path: Path | None = None


@dataclass(slots=True)
class ManagedGame:
    """Metadata persisted for a game installed by Galgame_Manager."""

    game_id: str
    name: str
    compat_dir: str
    exe_path: str
    proton_compat_name: str
    steam_appid: int | None = None
    game_dir: str = ""
    reg_backup: str | None = None
    old_install_rel: str = ""
    uses_steam_compat: bool = True
    japanese_locale: bool = True
    launch_locale: str = ""
    custom_launch_options: str = ""
    use_wined3d: bool = False
    disc_images: list[str] = field(default_factory=list)
    wrapper_script: str | None = None
    created_at: str = ""
    cover_portrait: str = ""
    covers_by_lang: dict[str, str] = field(default_factory=dict)
    preview_images: list[str] = field(default_factory=list)
    released: str = ""
    developer: str = ""
    developers: dict[str, str] = field(default_factory=dict)
    titles: dict[str, str] = field(default_factory=dict)
    description: str = ""
    descriptions: dict[str, str] = field(default_factory=dict)
    cunny_res: str = "global"
    cunny_fps: str = "global"
    cunny_wined3d: str = "auto"
    meta_version: int = 0
    is_steam_game: bool = False
    custom_cover: str = ""
    cover_source: str = ""
    playtime_minutes: int = 0
    last_played: int = 0
    local_playtime_seconds: int = 0
    local_playtime_minutes: int = 0
    local_last_played: int = 0
    local_play_sessions: list[list[int]] = field(default_factory=list)
    launch_mode: str = ""

    def record_local_session(self, elapsed_seconds: int, finished_ts: int | None = None) -> int:
        """Record a completed local launch session; return updated total `local_playtime_minutes`."""
        secs = max(0, int(elapsed_seconds))
        now = int(finished_ts if finished_ts is not None else time.time())
        if secs <= 0:
            return self.local_playtime_minutes
        # Sync seconds floor from legacy local_playtime_minutes if needed
        base_secs = max(int(self.local_playtime_seconds or 0), int(self.local_playtime_minutes or 0) * 60)
        total_secs = base_secs + secs
        self.local_playtime_seconds = total_secs
        self.local_playtime_minutes = total_secs // 60
        if now > self.local_last_played:
            self.local_last_played = now
        cutoff = now - 14 * 86400
        cleaned: list[list[int]] = []
        for item in self.local_play_sessions or []:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                ts_i, dur_i = int(item[0]), int(item[1])
                if ts_i >= cutoff and dur_i > 0:
                    cleaned.append([ts_i, dur_i])
        cleaned.append([now, secs])
        self.local_play_sessions = cleaned[-200:]
        return self.local_playtime_minutes

    def local_playtime_2weeks_minutes(self, now_ts: int | None = None) -> int:
        """Return total minutes played locally within the last 14 days."""
        now = int(now_ts if now_ts is not None else time.time())
        cutoff = now - 14 * 86400
        recent_secs = 0
        for item in self.local_play_sessions or []:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                ts_i, dur_i = int(item[0]), int(item[1])
                if ts_i >= cutoff and dur_i > 0:
                    recent_secs += dur_i
        return recent_secs // 60

    @property
    def is_native_steam_game(self) -> bool:
        """Return True when this record represents a native Steam store app rather than a non-Steam shortcut."""
        return bool(self.is_steam_game) or (
            self.steam_appid is not None and 0 < int(self.steam_appid) < 0x80000000
        )

    def title_for(self, lang: str) -> str:
        """Return localized display title for `lang`, falling back to `name`."""
        code = (lang or "en").strip().lower()
        if isinstance(self.titles, dict):
            val = self.titles.get(code, "")
            if isinstance(val, str) and val.strip():
                return val.strip()
        return self.name

    def developer_for(self, lang: str) -> str:
        """Return localized developer/brand name for `lang`, falling back to `developer`."""
        code = (lang or "en").strip().lower()
        if isinstance(self.developers, dict):
            val = self.developers.get(code, "")
            if isinstance(val, str) and val.strip():
                return val.strip()
        return self.developer

    def cover_for(self, lang: str, *, strict: bool = False) -> str:
        """Return user-chosen custom cover or cached portrait cover path for `lang`."""
        if self.custom_cover and Path(self.custom_cover).is_file():
            return self.custom_cover
        code = (lang or "en").strip().lower()
        if isinstance(self.covers_by_lang, dict):
            p = self.covers_by_lang.get(code, "")
            if isinstance(p, str) and p.strip() and Path(p).is_file():
                return p.strip()
        if strict:
            return ""
        if self.cover_portrait and Path(self.cover_portrait).is_file():
            return self.cover_portrait
        if isinstance(self.covers_by_lang, dict):
            for val in self.covers_by_lang.values():
                if isinstance(val, str) and val.strip() and Path(val).is_file():
                    return val.strip()
        return ""

    def valid_preview_images(self) -> list[str]:
        """Return existing cached landscape preview image paths in priority order."""
        out: list[str] = []
        seen: set[str] = set()
        for raw in self.preview_images or []:
            if not isinstance(raw, str):
                continue
            s = raw.strip()
            if not s or s in seen:
                continue
            try:
                p = Path(s)
                if p.is_file() and p.stat().st_size > 0:
                    seen.add(s)
                    out.append(s)
            except OSError:
                continue
        return out

    def description_for(self, lang: str, *, strict: bool = False) -> str:
        """Return localized synopsis for `lang` (`zh`/`ja`/`en`)."""
        return select_localized_description(
            self.description,
            self.descriptions,
            lang,
            strict=strict,
        )
