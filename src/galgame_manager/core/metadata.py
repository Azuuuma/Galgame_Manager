"""Online official title & cover lookup (VNDB, YMGal) and local PE metadata helper.

Resolves official titles, developers, screenshots, and portrait covers via VNDB
Kana API v2 and YMGal Open API (Chinese direct-access),
and localizes synopses using multi-backend translation plus Wikipedia fallback.
"""

from __future__ import annotations

import hashlib
import json
import re
import struct
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable

from ..config import __version__, data_dir
from ..i18n import settings_path
from .models import select_localized_description, text_matches_language
from .utils import (
    atomic_write_bytes,
    atomic_write_text,
    close_http_error,
    load_json_dict,
    update_json_setting,
)

VNDB_API_URL = "https://api.vndb.org/kana/vn"
VNDB_RELEASE_API_URL = "https://api.vndb.org/kana/release"
YMGAL_TOKEN_URL = (
    "https://www.ymgal.games/oauth/token"
    "?grant_type=client_credentials&client_id=ymgal&client_secret=luna0327&scope=public"
)
YMGAL_SEARCH_URL = "https://www.ymgal.games/open/archive/search-game"
YMGAL_ARCHIVE_URL = "https://www.ymgal.games/open/archive"

METADATA_SOURCE_AUTO = "auto"
METADATA_SOURCE_YMGAL = "ymgal"
METADATA_SOURCE_VNDB = "vndb"
METADATA_SOURCE_OPTIONS: tuple[str, ...] = (
    METADATA_SOURCE_AUTO,
    METADATA_SOURCE_YMGAL,
    METADATA_SOURCE_VNDB,
)
COVER_SOURCE_VNDB = METADATA_SOURCE_VNDB
COVER_SOURCE_YMGAL = METADATA_SOURCE_YMGAL
COVER_SOURCE_OPTIONS: tuple[str, ...] = (
    COVER_SOURCE_VNDB,
    COVER_SOURCE_YMGAL,
)


def normalize_cover_source(raw: str | None) -> str:
    """Normalize per-game cover source (`vndb` default, or `ymgal`)."""
    key = (raw or "").strip().lower()
    if key in COVER_SOURCE_OPTIONS:
        return key
    return COVER_SOURCE_VNDB


_YMGAL_TOKEN_LOCK = threading.Lock()
_YMGAL_TOKEN_STATE: tuple[str, float] = ("", 0.0)


def _is_ascii_like(text: str) -> bool:
    return bool(text) and all(ord(ch) < 128 for ch in text) and any(ch.isalpha() for ch in text)


def normalize_metadata_source(raw: str | None) -> str:
    """Normalize persisted metadata source (`auto`, `ymgal`, or `vndb`)."""
    key = (raw or "").strip().lower()
    if key in METADATA_SOURCE_OPTIONS:
        return key
    return METADATA_SOURCE_AUTO


def get_metadata_source(path: Path | None = None) -> str:
    """Return persisted metadata source setting (defaults to `'auto'`)."""
    raw = load_json_dict(path or settings_path())
    return normalize_metadata_source(str(raw.get("metadata_source") or ""))


def set_metadata_source(source: str, path: Path | None = None) -> str:
    """Persist metadata source preference into `settings.json`."""
    normalized = normalize_metadata_source(source)
    update_json_setting(path or settings_path(), "metadata_source", normalized)
    return normalized


def resolve_effective_metadata_source(
    lang: str | None = None,
    source: str | None = None,
    *,
    path: Path | None = None,
) -> str:
    """Resolve active metadata backend for `lang` (`zh` -> YMGal, `ja`/`en` -> VNDB)."""
    configured = normalize_metadata_source(
        source if source is not None else get_metadata_source(path=path)
    )
    if configured != METADATA_SOURCE_AUTO:
        return configured
    code = (lang or "").strip().lower()
    if code == "zh":
        return METADATA_SOURCE_YMGAL
    return METADATA_SOURCE_VNDB
VNDB_FIELDS = (
    "id,title,alttitle,aliases,olang,released,description,platforms,"
    "developers.name,developers.original,"
    "titles.lang,titles.title,titles.latin,titles.official,titles.main,"
    "image.url,image.thumbnail,image.dims,"
    "screenshots.url,screenshots.dims,screenshots.sexual,screenshots.violence"
)

GENERIC_NAMES = {
    "game", "bin", "bin32", "bin64", "data", "system", "exe", "app", "start",
    "launch", "launcher", "setup", "install", "installer", "uninstall",
    "application", "main", "program", "program files", "program files (x86)",
    "siglusengine", "siglus", "reallive", "kirikiri", "krkr", "bgi", "ethornell",
    "cmvs", "entis", "softpal", "pal", "yuris", "qlie", "majiro", "cat system 2",
    "catsystem2", "cs2", "advhd", "willplus", "artemis", "artemis engine",
    "neko", "nscripter", "onscripter", "renpy", "unity", "unityplayer",
    "nwjs", "electron", "microsoft", "windows", "inno setup", "nullsoft",
    "installshield", "galgame", "disc", "disc1", "disc2", "disk1", "disk2",
    "downloads", "documents", "desktop", "home", "deck", "games", "iso", "roms",
    "dvd", "dvd1", "dvd2", "cd", "cd1", "cd2", "image", "images", "mdf", "mds",
    "gal", "galgames", "vn", "visual novel", "tmp", "temp", "media", "mnt", "run",
    "directx", "redist", "support", "manual", "readme", "autorun", "autorun.inf",
    "setup launcher", "installshield setup launcher", "windows installer",
}

# Matches common Japanese and English launch suffixes on desktop shortcuts.
SHORTCUT_SUFFIX_RE = re.compile(
    r"(?:\s*(?:\u3092\u8d77\u52d5|\u306e\u8d77\u52d5|\u3092\u30d7\u30ec\u30a4|\u3092\u904a\u3076|"
    r"\u3092\u59cb\u3081\u308b|\u306e\u958b\u59cb|\u30b2\u30fc\u30e0\u8d77\u52d5|"
    r"[\-\s]+(?:start|play|launch|game)))$",
    re.IGNORECASE,
)
VOL_SUFFIX_RE = re.compile(r"[\s_\-\.]*(?:disc|disk|cd|dvd)?[\s_\-\.]*\d+$", re.IGNORECASE)
NORM_STRIP_RE = re.compile(
    r"[\s\-_.:/\u005c!?'\"`~\(\)\[\]\*+\uff1a\u30fb\uff01\uff1f\u301c\uff5e\uff08\uff09\u3010\u3011\uff0a"
    r"\uff0d\u2010\u2012\u2013\u2014\u2015\u2212]+"
)

HttpOpener = Callable[[urllib.request.Request, float], Any]


class TitleLookupError(RuntimeError):
    """Raised when the online title lookup fails due to network or API errors."""


@dataclass(slots=True)
class VndbScreenshot:
    """A full-resolution screenshot entry returned by VNDB."""

    url: str
    width: int = 0
    height: int = 0
    sexual: float = 0.0
    violence: float = 0.0

    @property
    def pixel_area(self) -> int:
        return max(0, self.width) * max(0, self.height)


@dataclass(slots=True)
class CoverCandidate:
    """A VNDB cover image URL candidate with optional dimensions."""

    url: str
    width: int = 0
    height: int = 0

    @property
    def known_portrait(self) -> bool:
        return self.width > 0 and self.height > 0 and self.height > self.width

    @property
    def known_non_portrait(self) -> bool:
        return self.width > 0 and self.height > 0 and self.width >= self.height


@dataclass(slots=True)
class TitleMatch:
    """A candidate official game title & metadata entry from VNDB."""

    official_title: str
    vndb_id: str = ""
    romanized: str = ""
    olang: str = ""
    released: str = ""
    score: float = 0.0
    source: str = "vndb"
    image_url: str = ""
    developer: str = ""
    description: str = ""
    descriptions: dict[str, str] = field(default_factory=dict)
    screenshots: list[VndbScreenshot] = field(default_factory=list)
    titles: dict[str, str] = field(default_factory=dict)
    developers: dict[str, str] = field(default_factory=dict)
    cover_candidates: list[CoverCandidate] = field(default_factory=list)

    def title_for(self, lang: str) -> str:
        """Return localized title for `lang` (`zh`/`ja`/`en`), falling back to `official_title`."""
        code = (lang or "").strip().lower()
        if code and isinstance(self.titles, dict):
            val = self.titles.get(code, "")
            if isinstance(val, str) and val.strip():
                return val.strip()
        return self.official_title

    def developer_for(self, lang: str) -> str:
        """Return localized developer/brand name for `lang`, falling back to `developer`."""
        code = (lang or "").strip().lower()
        if code and isinstance(self.developers, dict):
            val = self.developers.get(code, "")
            if isinstance(val, str) and val.strip():
                return val.strip()
        return self.developer

    def description_for(self, lang: str, *, strict: bool = False) -> str:
        """Return localized synopsis for `lang` (`zh`/`ja`/`en`)."""
        return select_localized_description(
            self.description,
            self.descriptions,
            lang,
            strict=strict,
        )

    def ordered_cover_urls(self) -> list[str]:
        """Return deduplicated VNDB cover URLs prioritized by portrait geometry."""
        cands = list(self.cover_candidates)
        if self.image_url and not any(c.url == self.image_url for c in cands):
            cands.append(CoverCandidate(url=self.image_url))

        def _rank(c: CoverCandidate) -> tuple[int, int]:
            orient_rank = 0 if c.known_portrait else (1 if not c.known_non_portrait else 2)
            return (orient_rank, -(c.width * c.height))

        cands.sort(key=_rank)
        out: list[str] = []
        seen: set[str] = set()
        for c in cands:
            u = (c.url or "").strip()
            if u and u not in seen:
                seen.add(u)
                out.append(u)
        return out


def format_match_sources(source: str) -> str:
    """Format an internal metadata source identifier for UI display."""
    clean = (source or "").strip().lower()
    if clean in ("", "vndb"):
        return "VNDB"
    return source.strip()


def _normalize_text(text: str) -> str:
    nfkc = unicodedata.normalize("NFKC", text).lower()
    return NORM_STRIP_RE.sub("", nfkc).strip()


def _is_generic(name: str) -> bool:
    s = name.strip()
    if len(s) < 2:
        return True
    low = unicodedata.normalize("NFKC", s).lower().strip()
    if low in GENERIC_NAMES:
        return True
    if _normalize_text(low) in GENERIC_NAMES:
        return True
    return False


def _find_pe_rsrc_span(header_bytes: bytes, total_size: int) -> tuple[int, int] | None:
    """Locate `(raw_ptr, raw_size)` of the `.rsrc` section inside a PE header buffer."""
    if len(header_bytes) < 64 or header_bytes[:2] != b"MZ":
        return None
    pe_off = struct.unpack_from("<I", header_bytes, 60)[0]
    if pe_off + 24 > len(header_bytes) or header_bytes[pe_off : pe_off + 4] != b"PE\x00\x00":
        return None
    num_sec = struct.unpack_from("<H", header_bytes, pe_off + 6)[0]
    opt_size = struct.unpack_from("<H", header_bytes, pe_off + 20)[0]
    sec_off = pe_off + 24 + opt_size
    for idx in range(min(num_sec, 64)):
        off = sec_off + idx * 40
        if off + 40 > len(header_bytes):
            break
        if header_bytes[off : off + 8].rstrip(b"\x00") == b".rsrc":
            raw_size = struct.unpack_from("<I", header_bytes, off + 16)[0]
            raw_ptr = struct.unpack_from("<I", header_bytes, off + 20)[0]
            if raw_ptr < total_size and raw_size > 0:
                return raw_ptr, raw_size
            break
    return None


def _read_rsrc_bytes(exe_path: Path, max_bytes: int = 4 * 1024 * 1024) -> bytes:
    """Read the `.rsrc` section of a Windows PE executable (or its trailing bytes)."""
    try:
        size = exe_path.stat().st_size
        with exe_path.open("rb") as f:
            hdr = f.read(min(size, 65536))
            span = _find_pe_rsrc_span(hdr, size)
            if span is not None:
                raw_ptr, raw_size = span
                f.seek(raw_ptr)
                return f.read(min(raw_size, max_bytes))
            # Fallback: scan tail of file
            f.seek(max(0, size - min(size, 512 * 1024)))
            return f.read(512 * 1024)
    except OSError:
        return b""


def read_pe_version_strings(exe_path: Path) -> dict[str, str]:
    """Extract common UTF-16LE `VERSIONINFO` strings from a Windows PE executable."""
    data = _read_rsrc_bytes(exe_path)
    if not data:
        return {}
    out: dict[str, str] = {}
    for key in ("ProductName", "FileDescription", "CompanyName", "OriginalFilename"):
        needle = key.encode("utf-16le") + b"\x00\x00"
        pos = data.find(needle)
        if pos < 0:
            continue
        val_start = pos + len(needle)
        # Skip optional 2-byte DWORD alignment padding NUL
        while val_start < len(data) - 1 and data[val_start : val_start + 2] == b"\x00\x00":
            val_start += 2
            if val_start - (pos + len(needle)) >= 4:
                break
        if val_start >= len(data) - 1:
            continue
        end = val_start
        while end < min(len(data) - 1, val_start + 256):
            if data[end : end + 2] == b"\x00\x00":
                break
            end += 2
        if end > val_start:
            val = data[val_start:end].decode("utf-16le", "ignore").strip()
            if val and not any(ord(c) < 32 for c in val):
                out[key] = val
    return out


_FOLDER_TAG_RE = re.compile(r"[\[\(\uff08\u3010][^\]\)\uff09\u3011]{1,40}[\]\)\uff09\u3011]")
_DISC_SUBFOLDER_RE = re.compile(
    r"^(?:disc|disk|cd|dvd|vol|iso|img|mdf|mds|image|images|data|setup|install|installer)[\s_\-\.]*\d*$",
    re.IGNORECASE,
)
_TAG_EDGE_STRIP_CHARS = " []()\uff08\uff09\u3010\u3011-_."


def clean_folder_title(folder_name: str) -> str:
    """Strip common release/date/maker bracket tags from a folder name."""
    s = _FOLDER_TAG_RE.sub(" ", folder_name).strip()
    s = re.sub(r"[\s_]+", " ", s).strip(" -_.")
    if not s:
        s = folder_name.strip(_TAG_EDGE_STRIP_CHARS)
        s = re.sub(r"[\s_]+", " ", s).strip()
    return s


def extract_disc_folder_name(disc_path: Path) -> str:
    """Extract a clean game title from the disc image's enclosing folder name.

    Climbs one level past disc-only subfolders such as `Disc1`/`DVD1`/`ISO`, while
    never climbing past generic user directories like `Downloads` or `Galgame`.
    """
    try:
        cur = Path(disc_path).expanduser().resolve()
    except OSError:
        cur = Path(disc_path)
    folder = cur if cur.is_dir() else cur.parent
    for _ in range(2):
        name = folder.name.strip()
        if not name or folder == folder.parent:
            return ""
        if _DISC_SUBFOLDER_RE.match(name):
            folder = folder.parent
            continue
        cleaned = clean_folder_title(name)
        if cleaned and not _is_generic(cleaned):
            return cleaned
        return ""
    return ""


def build_title_query_candidates(
    *,
    shortcut_name: str = "",
    exe_path: Path | None = None,
    install_dir_name: str = "",
    game_name: str = "",
    volume_label: str = "",
    extra_hints: list[str] | None = None,
) -> list[str]:
    """Build prioritized, deduplicated search queries from local install metadata."""
    raw_items: list[str] = []
    if shortcut_name:
        cleaned_sc = SHORTCUT_SUFFIX_RE.sub("", shortcut_name.strip()).strip()
        if cleaned_sc:
            raw_items.append(cleaned_sc)
        if shortcut_name.strip() != cleaned_sc:
            raw_items.append(shortcut_name.strip())

    if exe_path is not None and exe_path.is_file():
        meta = read_pe_version_strings(exe_path)
        for key in ("ProductName", "FileDescription"):
            if meta.get(key):
                raw_items.append(meta[key])

    if extra_hints:
        for h in extra_hints:
            if h and h.strip():
                raw_items.append(h.strip())

    if install_dir_name:
        raw_items.append(install_dir_name.strip())

    if game_name:
        raw_items.append(game_name.strip())

    if volume_label:
        vl = volume_label.replace("_", " ").strip()
        if vl:
            raw_items.append(vl)
            vl_stripped = VOL_SUFFIX_RE.sub("", vl).strip()
            if vl_stripped and vl_stripped != vl:
                raw_items.append(vl_stripped)

    result: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        s = re.sub(r"\s+", " ", item).strip()
        if not s or _is_generic(s):
            continue
        key = _normalize_text(s)
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(s)
    return result


def _normalize_http_url(url: Any) -> str:
    raw = str(url or "").strip()
    if raw.startswith("//"):
        return "https:" + raw
    if raw.startswith("http://") and "vndb.org" in raw:
        return "https://" + raw[7:]
    return raw


def _extract_vndb_titles_by_lang(entry: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    titles = entry.get("titles")
    olang = str(entry.get("olang") or "").strip().lower()
    if isinstance(titles, list):
        # Pass 1: official main title first so primary Japanese/English titles always win over alternates.
        for t in titles:
            if not isinstance(t, dict) or not t.get("title"):
                continue
            if not (t.get("main") and t.get("official")):
                continue
            t_lang = str(t.get("lang") or "").strip().lower()
            val = str(t["title"]).strip()
            if not val:
                continue
            if t_lang == "ja" and "ja" not in out:
                out["ja"] = val
            elif t_lang == "en" and "en" not in out:
                out["en"] = val
            elif t_lang in ("zh-hans", "zh", "zh-cn") and "zh" not in out:
                out["zh"] = val

        # Pass 2: official titles (prefer Simplified Chinese over Traditional Chinese), then unofficial.
        zh_hant_official = ""
        for official_only in (True, False):
            for t in titles:
                if not isinstance(t, dict) or not t.get("title"):
                    continue
                if official_only and not t.get("official"):
                    continue
                t_lang = str(t.get("lang") or "").strip().lower()
                val = str(t["title"]).strip()
                if not val:
                    continue
                if t_lang in ("zh-hans", "zh", "zh-cn") and "zh" not in out:
                    out["zh"] = val
                elif t_lang == "zh-hant":
                    if official_only and not zh_hant_official:
                        zh_hant_official = val
                    elif not official_only and "zh" not in out:
                        out["zh"] = val
                elif t_lang == "ja" and "ja" not in out:
                    out["ja"] = val
                elif t_lang == "en" and "en" not in out:
                    out["en"] = val
            if official_only and "zh" not in out and zh_hant_official:
                out["zh"] = zh_hant_official

    rom = str(entry.get("title") or "").strip()
    alt = str(entry.get("alttitle") or "").strip()
    if "en" not in out and rom:
        out["en"] = rom
    if olang == "ja" and "ja" not in out and alt:
        out["ja"] = alt
    return out


def pick_official_title(entry: dict[str, Any], *, lang: str | None = None) -> str:
    """Pick the official title from a VNDB Kana API v2 VN object (localized when `lang` is set)."""
    if lang:
        code = lang.strip().lower()
        by_lang = _extract_vndb_titles_by_lang(entry)
        if code in by_lang and by_lang[code]:
            return by_lang[code]

    titles = entry.get("titles")
    olang = str(entry.get("olang") or "").strip().lower()
    if isinstance(titles, list):
        # 1. Exact official main title (always in original script: ja if Japanese, en if English)
        for t in titles:
            if isinstance(t, dict) and t.get("main") and t.get("official") and t.get("title"):
                return str(t["title"]).strip()
        # 2. Official title matching original language
        if olang:
            for t in titles:
                if (
                    isinstance(t, dict)
                    and str(t.get("lang") or "").lower() == olang
                    and t.get("official")
                    and t.get("title")
                ):
                    return str(t["title"]).strip()
        # 3. Official Japanese title (for original Japanese discs)
        for t in titles:
            if (
                isinstance(t, dict)
                and str(t.get("lang") or "").lower() == "ja"
                and t.get("official")
                and t.get("title")
            ):
                return str(t["title"]).strip()
        # 4. Any main title
        for t in titles:
            if isinstance(t, dict) and t.get("main") and t.get("title"):
                return str(t["title"]).strip()

    alt = str(entry.get("alttitle") or "").strip()
    if alt:
        return alt
    return str(entry.get("title") or "").strip()


_VNDB_SPOILER_RE = re.compile(r"\[spoiler\].*?\[/spoiler\]", re.IGNORECASE | re.DOTALL)
_VNDB_BBCODE_RE = re.compile(r"\[/?(?:url(?:=[^\]]*)?|b|i|u|s|quote|code|raw)\]", re.IGNORECASE)
_VNDB_FROM_RE = re.compile(
    r"\s*(?:\[(?:From|Based on|Edited from|Translated from) [^\]]+\]|\((?:From|Based on|Edited from|Translated from) [^)]+\))\s*$",
    re.IGNORECASE,
)


def clean_vndb_description(raw: Any) -> str:
    """Convert VNDB BBCode description text into clean readable plain text."""
    if not isinstance(raw, str) or not raw.strip():
        return ""
    text = _VNDB_SPOILER_RE.sub("", raw)
    text = _VNDB_BBCODE_RE.sub("", text)
    text = _VNDB_FROM_RE.sub("", text)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.replace("\r\n", "\n").splitlines()]
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def pick_developer_name(entry: dict[str, Any], *, lang: str | None = None) -> str:
    """Extract developer/brand name(s) from a VNDB entry."""
    devs = entry.get("developers")
    if not isinstance(devs, list):
        return ""
    prefer_en = (lang or "").strip().lower() == "en"
    names: list[str] = []
    seen: set[str] = set()
    for d in devs:
        if not isinstance(d, dict):
            continue
        if prefer_en:
            name = str(d.get("name") or d.get("original") or "").strip()
        else:
            name = str(d.get("original") or d.get("name") or "").strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    return " / ".join(names)


def _extract_vndb_developers_by_lang(entry: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    orig = pick_developer_name(entry, lang="ja")
    en = pick_developer_name(entry, lang="en")
    if orig:
        out["ja"] = orig
        out["zh"] = orig
    if en:
        out["en"] = en
    return out


def pick_cover_url(entry: dict[str, Any]) -> str:
    """Pick the official vertical/portrait box cover URL from a VNDB entry."""
    img = entry.get("image")
    if isinstance(img, dict):
        return _normalize_http_url(img.get("url") or img.get("thumbnail") or "")
    return ""


def _pick_vndb_cover_dims(entry: dict[str, Any]) -> tuple[int, int]:
    img = entry.get("image")
    if isinstance(img, dict):
        dims = img.get("dims")
        if isinstance(dims, (list, tuple)) and len(dims) >= 2:
            try:
                return int(dims[0]), int(dims[1])
            except (TypeError, ValueError):
                pass
    return (0, 0)


def parse_vndb_screenshots(entry: dict[str, Any]) -> list[VndbScreenshot]:
    """Parse full-resolution screenshot metadata from a VNDB entry, sorted by resolution."""
    raw_list = entry.get("screenshots")
    if not isinstance(raw_list, list):
        return []
    out: list[VndbScreenshot] = []
    seen: set[str] = set()
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        url = _normalize_http_url(item.get("url") or "")
        if not url or url in seen:
            continue
        seen.add(url)
        dims = item.get("dims")
        w, h = 0, 0
        if isinstance(dims, (list, tuple)) and len(dims) >= 2:
            try:
                w, h = int(dims[0]), int(dims[1])
            except (TypeError, ValueError):
                w, h = 0, 0
        try:
            sexual = float(item.get("sexual") or 0.0)
        except (TypeError, ValueError):
            sexual = 0.0
        try:
            violence = float(item.get("violence") or 0.0)
        except (TypeError, ValueError):
            violence = 0.0
        out.append(VndbScreenshot(url=url, width=w, height=h, sexual=sexual, violence=violence))
    out.sort(key=lambda s: s.pixel_area, reverse=True)
    return out


def normalize_title_text(text: str) -> str:
    """Normalize a game title for fuzzy cross-source comparison."""
    return _normalize_text(text)


def _score_title_pool(query: str, pool: list[str], rank: int = 0) -> float:
    q_norm = _normalize_text(query)
    if not q_norm:
        return 0.0
    best = 0.0
    for cand in pool:
        c_norm = _normalize_text(cand)
        if not c_norm:
            continue
        if q_norm == c_norm:
            best = max(best, 1.0)
            break
        if q_norm in c_norm or c_norm in q_norm:
            ratio = min(len(q_norm), len(c_norm)) / max(len(q_norm), len(c_norm))
            best = max(best, 0.72 + 0.23 * ratio)
            continue
        sim = SequenceMatcher(None, q_norm, c_norm).ratio()
        best = max(best, sim * 0.9)
    best += max(0.0, 0.03 - rank * 0.006)
    return min(best, 1.0)


def _score_entry(query: str, entry: dict[str, Any], rank: int) -> float:
    pool: list[str] = []
    for fld in ("title", "alttitle"):
        val = entry.get(fld)
        if val:
            pool.append(str(val))
    titles = entry.get("titles")
    if isinstance(titles, list):
        for t in titles:
            if isinstance(t, dict):
                if t.get("title"):
                    pool.append(str(t["title"]))
                if t.get("latin"):
                    pool.append(str(t["latin"]))
    aliases = entry.get("aliases")
    if isinstance(aliases, list):
        for a in aliases:
            if a:
                pool.append(str(a))

    best = _score_title_pool(query, pool, rank)
    if str(entry.get("olang") or "").lower() == "ja":
        best += 0.03
    platforms = entry.get("platforms")
    if isinstance(platforms, list) and platforms:
        low_plats = {str(p).strip().lower() for p in platforms if p}
        if low_plats & {"win", "lin", "mac"}:
            best += 0.03
        else:
            best = max(0.0, best - 0.18)
    return min(best, 1.0)


def _open_json_request(
    req: urllib.request.Request,
    *,
    timeout: float = 5.0,
    opener: HttpOpener | None = None,
) -> Any:
    try:
        resp_ctx = opener(req, timeout) if opener is not None else urllib.request.urlopen(req, timeout=timeout)
        with resp_ctx as resp:
            raw = resp.read().decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        close_http_error(exc)
        raise TitleLookupError(str(exc)) from exc
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise TitleLookupError(f"Invalid JSON response: {exc}") from exc


def _parse_vndb_results(
    items: list[Any],
    *,
    query: str = "",
    lang: str | None = None,
    fixed_score: float | None = None,
) -> list[TitleMatch]:
    matches: list[TitleMatch] = []
    seen_titles: set[str] = set()
    for rank, entry in enumerate(items):
        if not isinstance(entry, dict):
            continue
        official = pick_official_title(entry, lang=lang)
        if not official:
            continue
        norm_key = _normalize_text(official)
        if norm_key in seen_titles:
            continue
        seen_titles.add(norm_key)
        image_url = pick_cover_url(entry)
        cw, ch = _pick_vndb_cover_dims(entry)
        cleaned_desc = clean_vndb_description(entry.get("description"))
        olang = str(entry.get("olang") or "").strip().lower()
        titles_map = _extract_vndb_titles_by_lang(entry)
        devs_map = _extract_vndb_developers_by_lang(entry)
        cover_cands = (
            [CoverCandidate(url=image_url, width=cw, height=ch)]
            if image_url
            else []
        )
        score = fixed_score if fixed_score is not None else _score_entry(query, entry, rank)
        matches.append(
            TitleMatch(
                official_title=official,
                vndb_id=str(entry.get("id") or ""),
                romanized=str(entry.get("title") or "").strip(),
                olang=olang,
                released=str(entry.get("released") or "").strip(),
                score=score,
                source="vndb",
                image_url=image_url,
                developer=pick_developer_name(entry, lang=lang),
                description=cleaned_desc,
                descriptions={"en": cleaned_desc} if cleaned_desc else {},
                screenshots=parse_vndb_screenshots(entry),
                titles=titles_map,
                developers=devs_map,
                cover_candidates=cover_cands,
            )
        )
    matches.sort(key=lambda m: m.score, reverse=True)
    return matches


def query_vndb_by_steam_appid(
    steam_appid: int,
    *,
    lang: str | None = None,
    timeout: float = 5.0,
    opener: HttpOpener | None = None,
) -> list[TitleMatch]:
    """Look up a VNDB entry directly by its Steam AppID via the release extlink filter."""
    if int(steam_appid) <= 0:
        return []
    payload = json.dumps(
        {
            "filters": ["release", "=", ["extlink", "=", ["steam", str(int(steam_appid))]]],
            "fields": VNDB_FIELDS,
            "results": 5,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        VNDB_API_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"Galgame_Manager/{__version__}",
        },
        method="POST",
    )
    data = _open_json_request(req, timeout=timeout, opener=opener)
    items = data.get("results") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    return _parse_vndb_results(items, lang=lang, fixed_score=1.0)


def query_vndb_titles(
    query: str,
    *,
    lang: str | None = None,
    limit: int = 6,
    timeout: float = 5.0,
    opener: HttpOpener | None = None,
) -> list[TitleMatch]:
    """Search VNDB Kana API v2 for `query` and return ranked official title matches."""
    q = query.strip()
    if not q:
        return []
    payload = json.dumps(
        {
            "filters": ["search", "=", q],
            "fields": VNDB_FIELDS,
            "results": max(1, min(limit, 10)),
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        VNDB_API_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"Galgame_Manager/{__version__}",
        },
        method="POST",
    )
    data = _open_json_request(req, timeout=timeout, opener=opener)

    items = data.get("results") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    return _parse_vndb_results(items, query=q, lang=lang)


def _is_cancelled(cb: Callable[[], bool] | None) -> bool:
    return bool(cb is not None and cb())


# --- YMGal Open API (Chinese direct-access Galgame database) ---


def _fetch_ymgal_access_token(
    *,
    timeout: float = 5.0,
    opener: HttpOpener | None = None,
    force_refresh: bool = False,
) -> str:
    """Obtain and cache a public OAuth2 client-credentials bearer token for YMGal Open API."""
    global _YMGAL_TOKEN_STATE
    now = time.monotonic()
    if opener is None and not force_refresh:
        with _YMGAL_TOKEN_LOCK:
            cached_tok, cached_exp = _YMGAL_TOKEN_STATE
            if cached_tok and now < cached_exp:
                return cached_tok

    req = urllib.request.Request(
        YMGAL_TOKEN_URL,
        headers={
            "Accept": "application/json",
            "User-Agent": f"Galgame_Manager/{__version__}",
        },
        method="GET",
    )
    data = _open_json_request(req, timeout=timeout, opener=opener)
    token = str(data.get("access_token") or "").strip() if isinstance(data, dict) else ""
    if not token:
        raise TitleLookupError("Missing YMGal access_token")
    try:
        expires_in = float(data.get("expires_in") or 3600)
    except (TypeError, ValueError):
        expires_in = 3600.0
    if opener is None:
        with _YMGAL_TOKEN_LOCK:
            _YMGAL_TOKEN_STATE = (token, time.monotonic() + max(60.0, expires_in - 60.0))
    return token


def _ymgal_get_json(
    url: str,
    *,
    timeout: float = 5.0,
    opener: HttpOpener | None = None,
) -> Any:
    """Perform an authenticated GET request against YMGal Open API with one automatic token refresh."""
    token = _fetch_ymgal_access_token(timeout=min(timeout, 5.0), opener=opener)
    for attempt in range(2):
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "version": "1",
                "Accept": "application/json",
                "User-Agent": f"Galgame_Manager/{__version__}",
            },
            method="GET",
        )
        try:
            return _open_json_request(req, timeout=timeout, opener=opener)
        except TitleLookupError as exc:
            if attempt == 0 and opener is None and "401" in str(exc):
                token = _fetch_ymgal_access_token(
                    timeout=min(timeout, 5.0), opener=None, force_refresh=True
                )
                continue
            raise
    return {}


def _is_ymgal_placeholder_img(url: str) -> bool:
    low = url.lower()
    return (not low) or ("default" in low and "archive" not in low) or low.endswith("/noimg.png")


def _parse_ymgal_search_results(
    items: list[Any],
    *,
    query: str,
    lang: str | None = None,
) -> list[TitleMatch]:
    lang_code = (lang or "zh").strip().lower()
    matches: list[TitleMatch] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get("name") or "").strip()
        zh_name = str(item.get("chineseName") or "").strip()
        if not raw_name and not zh_name:
            continue
        pool = [t for t in (zh_name, raw_name) if t]
        score = _score_title_pool(query, pool)
        titles_map: dict[str, str] = {}
        if zh_name:
            titles_map["zh"] = zh_name
        elif raw_name and text_matches_language(raw_name, "zh"):
            titles_map["zh"] = raw_name
        if raw_name:
            titles_map["ja"] = raw_name
            if _is_ascii_like(raw_name):
                titles_map["en"] = raw_name
        official = titles_map.get(lang_code) or zh_name or raw_name

        org_name = str(item.get("orgName") or "").strip()
        devs_map: dict[str, str] = {}
        if org_name:
            devs_map["ja"] = org_name
            devs_map["zh"] = org_name

        main_img = _normalize_http_url(str(item.get("mainImg") or ""))
        cover_cands: list[CoverCandidate] = []
        screenshots: list[VndbScreenshot] = []
        if main_img and not _is_ymgal_placeholder_img(main_img):
            cover_cands.append(CoverCandidate(url=main_img))
            screenshots.append(VndbScreenshot(url=main_img, width=460, height=215))

        gid_raw = item.get("id") or item.get("gid") or ""
        matches.append(
            TitleMatch(
                official_title=official,
                vndb_id=f"ymgal:{gid_raw}" if gid_raw else "",
                romanized=raw_name,
                olang="ja",
                released=str(item.get("releaseDate") or "").strip(),
                score=score,
                source=METADATA_SOURCE_YMGAL,
                image_url=main_img if cover_cands else "",
                developer=org_name,
                description="",
                descriptions={},
                screenshots=screenshots,
                titles=titles_map,
                developers=devs_map,
                cover_candidates=cover_cands,
            )
        )
    matches.sort(key=lambda m: m.score, reverse=True)
    return matches


def _enrich_ymgal_match_detail(
    match: TitleMatch,
    *,
    timeout: float = 5.0,
    opener: HttpOpener | None = None,
) -> None:
    """Fetch YMGal archive details for the top match to populate native Chinese synopsis and aliases."""
    if not match.vndb_id.startswith("ymgal:"):
        return
    gid = match.vndb_id.split(":", 1)[1].strip()
    if not gid.isdigit():
        return
    url = f"{YMGAL_ARCHIVE_URL}?gid={gid}"
    try:
        data = _ymgal_get_json(url, timeout=timeout, opener=opener)
    except TitleLookupError:
        return
    payload = data.get("data") if isinstance(data, dict) else None
    game_obj = payload.get("game") if isinstance(payload, dict) else None
    if not isinstance(game_obj, dict):
        return
    intro = str(game_obj.get("introduction") or "").strip()
    if intro:
        intro = re.sub(r"\r\n?", "\n", intro)
        intro = re.sub(r"\n{3,}", "\n\n", intro).strip()
        if text_matches_language(intro, "zh"):
            match.descriptions["zh"] = intro
        elif text_matches_language(intro, "ja"):
            match.descriptions["ja"] = intro
    ext_names = game_obj.get("extensionName")
    if isinstance(ext_names, list) and not match.titles.get("en"):
        for ext in ext_names:
            if not isinstance(ext, dict):
                continue
            en_cand = str(ext.get("name") or "").strip()
            if en_cand and _is_ascii_like(en_cand) and len(en_cand) >= 3:
                match.titles["en"] = en_cand
                break


def query_ymgal_titles(
    query: str,
    *,
    lang: str | None = None,
    limit: int = 6,
    timeout: float = 5.0,
    opener: HttpOpener | None = None,
) -> list[TitleMatch]:
    """Search YMGal Open API for `query` and return ranked matches (direct China access)."""
    q = query.strip()[:90]
    if not q:
        return []
    params = urllib.parse.urlencode(
        {
            "mode": "list",
            "keyword": q,
            "pageNum": "1",
            "pageSize": str(max(1, min(limit, 10))),
        }
    )
    data = _ymgal_get_json(f"{YMGAL_SEARCH_URL}?{params}", timeout=timeout, opener=opener)
    if not isinstance(data, dict) or not data.get("success"):
        return []
    payload = data.get("data")
    items = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    matches = _parse_ymgal_search_results(items, query=q, lang=lang)
    if matches:
        _enrich_ymgal_match_detail(matches[0], timeout=min(timeout, 4.0), opener=opener)
    return matches


def _detect_with_backend(
    queries: list[str],
    backend: str,
    *,
    lang: str | None = None,
    timeout: float = 5.0,
    opener: HttpOpener | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> tuple[list[TitleMatch], str, TitleLookupError | None, bool]:
    query_fn = {
        METADATA_SOURCE_YMGAL: query_ymgal_titles,
        METADATA_SOURCE_VNDB: query_vndb_titles,
    }.get(backend, query_vndb_titles)

    best_matches: list[TitleMatch] = []
    best_query = ""
    best_score = -1.0
    tried = 0
    last_err: TitleLookupError | None = None
    any_ok = False

    for q in queries:
        if _is_cancelled(is_cancelled):
            return best_matches, best_query, last_err, any_ok
        if not q.strip():
            continue
        tried += 1
        try:
            matches = query_fn(q, lang=lang, limit=6, timeout=timeout, opener=opener)
            any_ok = True
        except TitleLookupError as exc:
            last_err = exc
            matches = []
        if _is_cancelled(is_cancelled):
            return best_matches, best_query, last_err, any_ok
        if matches and matches[0].score >= 0.72:
            return matches, q, last_err, any_ok
        if matches and matches[0].score > best_score:
            best_score = matches[0].score
            best_matches = matches
            best_query = q
        if tried >= 3:
            break
    return best_matches, best_query, last_err, any_ok


def detect_official_title(
    queries: list[str],
    *,
    lang: str | None = None,
    source: str | None = None,
    timeout: float = 5.0,
    opener: HttpOpener | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> tuple[list[TitleMatch], str]:
    """Query the selected metadata backend (default auto by language) with graceful fallbacks."""
    primary = resolve_effective_metadata_source(lang=lang, source=source)
    matches, used_q, last_err, any_ok = _detect_with_backend(
        queries,
        primary,
        lang=lang,
        timeout=timeout,
        opener=opener,
        is_cancelled=is_cancelled,
    )
    if _is_cancelled(is_cancelled) or matches:
        return matches, used_q

    fallbacks: list[str] = []
    code = (lang or "").strip().lower()
    if code == "zh":
        for cand in (METADATA_SOURCE_YMGAL, METADATA_SOURCE_VNDB):
            if cand != primary and cand not in fallbacks:
                fallbacks.append(cand)
    elif primary != METADATA_SOURCE_VNDB:
        fallbacks.append(METADATA_SOURCE_VNDB)

    for fb_src in fallbacks:
        if _is_cancelled(is_cancelled):
            return matches, used_q
        fb_matches, fb_q, fb_err, fb_ok = _detect_with_backend(
            queries,
            fb_src,
            lang=lang,
            timeout=timeout,
            opener=opener,
            is_cancelled=is_cancelled,
        )
        if fb_matches:
            return fb_matches, fb_q
        any_ok = any_ok or fb_ok
        last_err = fb_err or last_err

    if not any_ok and last_err is not None:
        raise last_err
    return matches, used_q


# --- Pure-Python image dimension inspection & forced portrait cover helpers ---


def inspect_image_header(data: bytes) -> tuple[str, int, int] | None:
    """Inspect image bytes and return `(ext, width, height)` for PNG/JPEG/BMP/GIF/WebP/ICO."""
    if len(data) < 8:
        return None
    # PNG
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        w, h = struct.unpack_from(">II", data, 16)
        return ("png", w, h) if (w > 0 and h > 0) else None
    # GIF
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        w, h = struct.unpack_from("<HH", data, 6)
        return ("gif", w, h) if (w > 0 and h > 0) else None
    # BMP
    if data[:2] == b"BM" and len(data) >= 26:
        dib_size = struct.unpack_from("<I", data, 14)[0]
        if dib_size >= 40:
            w, h = struct.unpack_from("<ii", data, 18)
            return ("bmp", w, abs(h)) if (w > 0 and abs(h) > 0) else None
        return None
    # WebP
    if data[:4] == b"RIFF" and len(data) >= 30 and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            return ("webp", w, h) if (w > 0 and h > 0) else None
        if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
            w = struct.unpack_from("<H", data, 26)[0] & 0x3FFF
            h = struct.unpack_from("<H", data, 28)[0] & 0x3FFF
            return ("webp", w, h) if (w > 0 and h > 0) else None
        if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
            bits = struct.unpack_from("<I", data, 21)[0]
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            return ("webp", w, h) if (w > 0 and h > 0) else None
    # JPEG
    if data[:2] == b"\xff\xd8":
        pos = 2
        n = len(data)
        while pos + 4 <= n:
            if data[pos] != 0xFF:
                pos += 1
                continue
            while pos < n and data[pos] == 0xFF:
                pos += 1
            if pos >= n:
                break
            marker = data[pos]
            pos += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if marker == 0xDA:
                break
            if pos + 2 > n:
                break
            seg_len = struct.unpack_from(">H", data, pos)[0]
            if seg_len < 2 or pos + seg_len > n:
                break
            if (0xC0 <= marker <= 0xCF) and marker not in (0xC4, 0xC8, 0xCC):
                if seg_len >= 7:
                    h, w = struct.unpack_from(">HH", data, pos + 3)
                    if w > 0 and h > 0:
                        return ("jpg", w, h)
                break
            pos += seg_len
        return ("jpg", 0, 0)
    # ICO
    if data[:4] == b"\x00\x00\x01\x00" and len(data) >= 22:
        count = struct.unpack_from("<H", data, 4)[0]
        best_w, best_h = 0, 0
        for idx in range(min(count, 64)):
            off = 6 + idx * 16
            if off + 16 > len(data):
                break
            w = data[off] or 256
            h = data[off + 1] or 256
            if w * h > best_w * best_h:
                best_w, best_h = w, h
        if best_w > 0 and best_h > 0:
            return ("ico", best_w, best_h)
    return None


def inspect_image_dimensions(data: bytes) -> tuple[int, int] | None:
    """Return `(width, height)` for PNG, JPEG, BMP, GIF, WebP, or ICO bytes without external libraries."""
    info = inspect_image_header(data)
    if info is None or info[1] <= 0 or info[2] <= 0:
        return None
    return (info[1], info[2])


def is_portrait_image(data: bytes) -> bool:
    """Return True when `data` is a valid image strictly taller than it is wide (`height > width`)."""
    dims = inspect_image_dimensions(data)
    return dims is not None and dims[1] > dims[0]


def _portrait_crop_bounds(w: int, h: int, aspect_ratio: float) -> tuple[int, int] | None:
    """Return `(left, target_w)` for center-cropping to vertical portrait, or `None` if invalid."""
    if w <= 0 or h <= 0:
        return None
    target_w = max(1, min(w, int(round(h * aspect_ratio))))
    return max(0, (w - target_w) // 2), target_w


def crop_image_to_portrait_bytes(
    data: bytes,
    *,
    aspect_ratio: float = 2.0 / 3.0,
) -> bytes | None:
    """Center-crop a landscape/square image to vertical portrait (`width / height == aspect_ratio`).

    Returns original bytes unchanged when already portrait (`height > width`).
    Uses Pillow or PySide6 QImage when available; returns None if neither backend is installed.
    """
    if is_portrait_image(data):
        return data
    is_png = data[:8] == b"\x89PNG\r\n\x1a\n"

    # Backend 1: Pillow (if installed)
    try:
        import io
        from PIL import Image  # type: ignore[import-not-found]

        with Image.open(io.BytesIO(data)) as im:
            w, h = im.size
            if h > w and w > 0:
                return data
            bounds = _portrait_crop_bounds(w, h, aspect_ratio)
            if bounds is None:
                return None
            left, target_w = bounds
            cropped = im.crop((left, 0, left + target_w, h))
            buf = io.BytesIO()
            fmt = "PNG" if is_png else "JPEG"
            if fmt == "JPEG" and cropped.mode not in ("RGB", "L"):
                cropped = cropped.convert("RGB")
            cropped.save(buf, format=fmt, quality=92)
            return buf.getvalue()
    except Exception:
        pass

    # Backend 2: PySide6 QImage (always available in GUI mode)
    try:
        from PySide6.QtCore import QBuffer, QIODevice
        from PySide6.QtGui import QImage

        img = QImage.fromData(data)
        if img.isNull():
            return None
        w, h = img.width(), img.height()
        if h > w and w > 0:
            return data
        bounds = _portrait_crop_bounds(w, h, aspect_ratio)
        if bounds is None:
            return None
        left, target_w = bounds
        cropped = img.copy(left, 0, target_w, h)
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        ok = cropped.save(buf, "PNG" if is_png else "JPG", 92)
        buf.close()
        out = bytes(buf.data())
        return out if ok and out else None
    except Exception:
        return None


def cover_cache_path(url: str, *, cache_root: Path | None = None) -> Path:
    covers_dir = cache_root or (data_dir() / "covers")
    digest = hashlib.sha256(url.strip().encode("utf-8")).hexdigest()[:24]
    return covers_dir / f"{digest}.img"


def fetch_cover_image(
    url: str,
    *,
    cache_root: Path | None = None,
    timeout: float = 8.0,
    max_bytes: int = 10 * 1024 * 1024,
    opener: HttpOpener | None = None,
) -> bytes | None:
    """Download (and persistently cache) a cover image, returning raw bytes or None."""
    clean_url = _normalize_http_url(url)
    if not clean_url.startswith(("https://", "http://")):
        return None
    use_disk_cache = opener is None or cache_root is not None
    cached_file = cover_cache_path(clean_url, cache_root=cache_root) if use_disk_cache else None
    if cached_file is not None:
        try:
            if cached_file.is_file() and cached_file.stat().st_size > 0:
                return cached_file.read_bytes()
        except OSError:
            pass

    headers = {
        "Accept": "image/*,*/*;q=0.8",
        "User-Agent": f"Galgame_Manager/{__version__}",
    }
    req = urllib.request.Request(clean_url, headers=headers, method="GET")
    try:
        resp_ctx = opener(req, timeout) if opener is not None else urllib.request.urlopen(req, timeout=timeout)
        with resp_ctx as resp:
            data = resp.read(max_bytes + 1)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        close_http_error(exc)
        return None
    if not data or len(data) > max_bytes:
        return None
    if cached_file is not None:
        try:
            atomic_write_bytes(cached_file, data)
        except OSError:
            pass
    return data


def fetch_portrait_cover(
    urls: list[str],
    *,
    cache_root: Path | None = None,
    timeout: float = 8.0,
    opener: HttpOpener | None = None,
    force_crop_fallback: bool = True,
    is_cancelled: Callable[[], bool] | None = None,
) -> tuple[bytes | None, str, Path | None]:
    """Download the first genuinely portrait (`height > width`) cover across `urls`.

    Automatically skips landscape/square candidates to check remaining candidates.
    If no candidate is naturally portrait and `force_crop_fallback=True`, center-crops
    the highest-resolution downloaded cover to a vertical 2:3 portrait image.
    """
    best_fallback: tuple[int, bytes, str, Path | None] | None = None
    seen: set[str] = set()
    for raw_url in urls:
        if _is_cancelled(is_cancelled):
            return None, "", None
        clean_url = _normalize_http_url(raw_url)
        if not clean_url.startswith(("https://", "http://")) or clean_url in seen:
            continue
        seen.add(clean_url)
        data = fetch_cover_image(clean_url, cache_root=cache_root, timeout=timeout, opener=opener)
        if _is_cancelled(is_cancelled):
            return None, "", None
        if not data:
            continue
        cached = cover_cache_path(clean_url, cache_root=cache_root)
        cached_opt = cached if cached.is_file() else None
        dims = inspect_image_dimensions(data)
        if dims is not None and dims[1] > dims[0]:
            return data, clean_url, cached_opt
        area = (dims[0] * dims[1]) if dims is not None else len(data)
        if best_fallback is None or area > best_fallback[0]:
            best_fallback = (area, data, clean_url, cached_opt)

    if best_fallback is None or _is_cancelled(is_cancelled):
        return None, "", None

    _area, raw_fb, fb_url, fb_path = best_fallback
    if force_crop_fallback:
        cropped = crop_image_to_portrait_bytes(raw_fb)
        if cropped:
            cropped_path = cover_cache_path(f"portrait_crop:{fb_url}", cache_root=cache_root)
            try:
                atomic_write_bytes(cropped_path, cropped)
                return cropped, fb_url, cropped_path
            except OSError:
                return cropped, fb_url, fb_path
    return raw_fb, fb_url, fb_path


def select_vndb_landscape_screenshot_urls(
    screenshots: list[VndbScreenshot],
    *,
    max_count: int = 4,
) -> list[str]:
    """Return safe-first landscape VNDB screenshot URLs sorted by resolution."""
    if not screenshots or max_count <= 0:
        return []
    landscape = [
        s for s in screenshots if s.url and (s.width <= 0 or s.height <= 0 or s.width > s.height)
    ]
    if not landscape:
        return []

    def _rank_key(s: VndbScreenshot) -> tuple[int, int]:
        known_landscape = 1 if (s.width > s.height and s.height > 0) else 0
        return (known_landscape, s.pixel_area)

    safe_strict = sorted(
        (s for s in landscape if s.sexual <= 0.5 and s.violence <= 0.5),
        key=_rank_key,
        reverse=True,
    )
    safe_moderate = sorted(
        (
            s
            for s in landscape
            if (s.sexual > 0.5 or s.violence > 0.5) and s.sexual <= 1.0 and s.violence <= 1.0
        ),
        key=_rank_key,
        reverse=True,
    )
    remaining = sorted(
        (s for s in landscape if s.sexual > 1.0 or s.violence > 1.0),
        key=_rank_key,
        reverse=True,
    )
    ordered = safe_strict + safe_moderate + remaining
    urls: list[str] = []
    seen: set[str] = set()
    limit = max(max_count * 2, max_count)
    for shot in ordered:
        if shot.url not in seen:
            seen.add(shot.url)
            urls.append(shot.url)
            if len(urls) >= limit:
                break
    return urls


def fetch_steam_store_screenshot_urls(
    steam_appid: int,
    *,
    timeout: float = 6.0,
    opener: HttpOpener | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    max_count: int = 4,
) -> list[str]:
    """Fetch official Steam Store page screenshot URLs for `steam_appid`."""
    aid = int(steam_appid)
    if aid <= 0 or max_count <= 0 or _is_cancelled(is_cancelled):
        return []
    url = f"https://store.steampowered.com/api/appdetails?appids={aid}&filters=screenshots"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": f"Galgame_Manager/{__version__}",
        },
        method="GET",
    )
    try:
        data = _open_json_request(req, timeout=timeout, opener=opener)
    except TitleLookupError:
        return []
    if _is_cancelled(is_cancelled) or not isinstance(data, dict):
        return []
    entry = data.get(str(aid))
    if not isinstance(entry, dict) or not entry.get("success"):
        return []
    app_data = entry.get("data")
    shots = app_data.get("screenshots") if isinstance(app_data, dict) else None
    if not isinstance(shots, list):
        return []
    urls: list[str] = []
    seen: set[str] = set()
    limit = max(max_count * 2, max_count)
    for item in shots:
        if not isinstance(item, dict):
            continue
        raw_url = item.get("path_full") or item.get("path_thumbnail") or ""
        clean = _normalize_http_url(str(raw_url))
        if clean.startswith(("https://", "http://")) and clean not in seen:
            seen.add(clean)
            urls.append(clean)
            if len(urls) >= limit:
                break
    return urls


def preview_cache_path(url: str, *, cache_root: Path | None = None, ext: str = "img") -> Path:
    """Return the deterministic disk cache path for a downloaded hover preview image."""
    previews_dir = cache_root or (data_dir() / "covers" / "previews")
    digest = hashlib.sha256(url.strip().encode("utf-8")).hexdigest()[:24]
    clean_ext = ext.strip().lstrip(".").lower() or "img"
    return previews_dir / f"{digest}.{clean_ext}"


def find_cached_preview_path(url: str, *, cache_root: Path | None = None) -> Path | None:
    """Return an existing cached preview image file for `url`, or None."""
    clean_url = _normalize_http_url(url)
    if not clean_url:
        return None
    for ext in ("jpg", "png", "webp", "img"):
        cand = preview_cache_path(clean_url, cache_root=cache_root, ext=ext)
        try:
            if cand.is_file() and cand.stat().st_size > 0:
                return cand
        except OSError:
            continue
    return None


def ensure_landscape_previews_cached(
    urls: list[str],
    *,
    cache_root: Path | None = None,
    timeout: float = 8.0,
    max_bytes: int = 12 * 1024 * 1024,
    opener: HttpOpener | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    max_images: int = 4,
) -> list[Path]:
    """Download and persistently cache up to `max_images` landscape preview images."""
    if not urls or max_images <= 0:
        return []
    use_disk_cache = opener is None or cache_root is not None
    results: list[Path] = []
    seen_urls: set[str] = set()
    headers = {
        "Accept": "image/*,*/*;q=0.8",
        "User-Agent": f"Galgame_Manager/{__version__}",
    }
    for raw_url in urls:
        if _is_cancelled(is_cancelled) or len(results) >= max_images:
            break
        clean_url = _normalize_http_url(raw_url)
        if not clean_url.startswith(("https://", "http://")) or clean_url in seen_urls:
            continue
        seen_urls.add(clean_url)

        if use_disk_cache:
            existing = find_cached_preview_path(clean_url, cache_root=cache_root)
            if existing is not None:
                try:
                    with existing.open("rb") as fh:
                        dims = inspect_image_dimensions(fh.read(65536))
                    if dims is None or dims[0] > dims[1]:
                        results.append(existing)
                        continue
                except OSError:
                    pass

        req = urllib.request.Request(clean_url, headers=headers, method="GET")
        try:
            resp_ctx = (
                opener(req, timeout) if opener is not None else urllib.request.urlopen(req, timeout=timeout)
            )
            with resp_ctx as resp:
                data = resp.read(max_bytes + 1)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            close_http_error(exc)
            continue
        if _is_cancelled(is_cancelled) or not data or len(data) > max_bytes:
            continue
        info = inspect_image_header(data)
        if info is None:
            continue
        ext, w, h = info
        if w <= h:
            continue
        if not use_disk_cache:
            continue
        dest = preview_cache_path(clean_url, cache_root=cache_root, ext=ext)
        try:
            atomic_write_bytes(dest, data)
            results.append(dest)
        except OSError:
            continue
    return results


def ensure_portrait_cover_cached(
    urls: list[str],
    *,
    cache_root: Path | None = None,
    timeout: float = 8.0,
    opener: HttpOpener | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> Path | None:
    """Resolve and persistently cache a portrait-preferred cover across candidate URLs."""
    _data, _url, path = fetch_portrait_cover(
        urls,
        cache_root=cache_root,
        timeout=timeout,
        opener=opener,
        force_crop_fallback=True,
        is_cancelled=is_cancelled,
    )
    return path


_MYMEMORY_LANG_MAP = {
    "zh": "zh-CN",
    "ja": "ja",
    "en": "en",
}
_EDGE_LANG_MAP = {
    "zh": "zh-Hans",
    "ja": "ja",
    "en": "en",
}
_EDGE_TOKEN_LOCK = threading.Lock()
_EDGE_TOKEN_STATE: tuple[str, float] = ("", 0.0)
_MYMEMORY_BAD_MARKERS = (
    "MYMEMORY WARNING",
    "QUERY LENGTH LIMIT",
    "INVALID LANGUAGE PAIR",
    "PLEASE SELECT TWO DISTINCT LANGUAGES",
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?。！？])\s*")
_SUBTITLE_SPLIT_RE = re.compile(r"[\uff0d\u2010\u2012\u2013\u2014\u2015\u2212\u301c\uff5e\uff1a\-~:]")
_WIKI_DASH_SPACE_RE = re.compile(r"[\uff0d\u2010\u2012\u2013\u2014\u2015\u2212\u301c\uff5e]+")


def detect_synopsis_language(text: str) -> str:
    """Return `'ja'`, `'zh'`, or `'en'` for a synopsis string, defaulting to `'en'`."""
    for code in ("ja", "zh", "en"):
        if text_matches_language(text, code):
            return code
    return "en"


def description_cache_path(source_text: str, lang: str, *, cache_root: Path | None = None) -> Path:
    cache_dir_path = cache_root or (data_dir() / "desc_cache")
    digest = hashlib.sha256(f"{lang}:{source_text}".encode("utf-8")).hexdigest()[:24]
    return cache_dir_path / f"{lang}_{digest}.txt"


def get_cached_description(
    source_text: str,
    lang: str,
    *,
    cache_root: Path | None = None,
) -> str:
    """Fast local-only lookup for an already-cached localized synopsis (returns `""` on miss)."""
    cleaned = clean_vndb_description(source_text)
    code = (lang or "en").strip().lower()
    if not cleaned:
        return ""
    if code not in _MYMEMORY_LANG_MAP:
        return cleaned
    if text_matches_language(cleaned, code):
        return cleaned
    cached_file = description_cache_path(cleaned, code, cache_root=cache_root)
    try:
        if cached_file.is_file():
            cached = cached_file.read_text(encoding="utf-8").strip()
            if cached and text_matches_language(cached, code):
                return cached
    except OSError:
        pass
    return ""


def _split_translation_chunks(text: str, limit: int = 420) -> list[str]:
    """Split text into paragraph-preserving chunks within a translation backend's length limit."""
    chunks: list[str] = []
    for raw_line in text.replace("\r\n", "\n").split("\n"):
        para = raw_line.strip()
        if not para:
            chunks.append("")
            continue
        if len(para) <= limit:
            chunks.append(para)
            continue
        sentences = _SENTENCE_SPLIT_RE.split(para)
        cur = ""
        for sent in sentences:
            s = sent.strip()
            if not s:
                continue
            if len(s) > limit:
                if cur:
                    chunks.append(cur)
                    cur = ""
                for i in range(0, len(s), limit):
                    chunks.append(s[i : i + limit].strip())
            elif not cur:
                cur = s
            elif len(cur) + 1 + len(s) <= limit:
                cur = f"{cur} {s}"
            else:
                chunks.append(cur)
                cur = s
        if cur:
            chunks.append(cur)
    return chunks


def _http_get_json(
    url: str,
    *,
    timeout: float = 5.0,
    opener: HttpOpener | None = None,
) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": f"Galgame_Manager/{__version__}",
        },
        method="GET",
    )
    return _open_json_request(req, timeout=timeout, opener=opener)


def _translate_chunk_google_gtx(
    chunk: str,
    target_lang: str,
    *,
    source_lang: str = "en",
    timeout: float = 5.0,
    opener: HttpOpener | None = None,
) -> str:
    q = urllib.parse.quote(chunk, safe="")
    sl = urllib.parse.quote(source_lang or "auto", safe="")
    tl = urllib.parse.quote(target_lang, safe="")
    url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl={sl}&tl={tl}&dt=t&q={q}"
    data = _http_get_json(url, timeout=timeout, opener=opener)
    if not isinstance(data, list) or not data or not isinstance(data[0], list):
        raise TitleLookupError("Unexpected Google Translate response")
    parts: list[str] = []
    for seg in data[0]:
        if isinstance(seg, list) and seg and seg[0]:
            parts.append(str(seg[0]))
    translated = "".join(parts).strip()
    if not translated:
        raise TitleLookupError("Empty Google Translate response")
    return translated


def _translate_text_google_gtx(
    text: str,
    target_lang: str,
    *,
    source_lang: str = "en",
    timeout: float = 5.0,
    opener: HttpOpener | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> str:
    chunks = _split_translation_chunks(text, limit=900)
    results = list(chunks)
    for idx, ch in enumerate(chunks):
        if _is_cancelled(is_cancelled):
            return ""
        if not ch:
            continue
        results[idx] = _translate_chunk_google_gtx(
            ch, target_lang, source_lang=source_lang, timeout=timeout, opener=opener
        )
    return re.sub(r"\n{3,}", "\n\n", "\n".join(results)).strip()


def _fetch_edge_translate_token(
    *,
    timeout: float = 4.0,
    opener: HttpOpener | None = None,
) -> str:
    global _EDGE_TOKEN_STATE
    now = time.monotonic()
    with _EDGE_TOKEN_LOCK:
        cached_tok, cached_exp = _EDGE_TOKEN_STATE
    if opener is None and cached_tok and now < cached_exp:
        return cached_tok
    req = urllib.request.Request(
        "https://edge.microsoft.com/translate/auth",
        headers={
            "Accept": "text/plain,*/*",
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0"
            ),
        },
        method="GET",
    )
    try:
        resp_ctx = opener(req, timeout) if opener is not None else urllib.request.urlopen(req, timeout=timeout)
        with resp_ctx as resp:
            token = resp.read().decode("utf-8", "replace").strip()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        close_http_error(exc)
        raise TitleLookupError(str(exc)) from exc
    if not token or token.count(".") < 2 or len(token) < 20:
        raise TitleLookupError("Invalid Edge Translator auth token")
    if opener is None:
        with _EDGE_TOKEN_LOCK:
            _EDGE_TOKEN_STATE = (token, now + 300.0)
    return token


def _translate_chunk_edge(
    chunk: str,
    edge_lang: str,
    token: str,
    *,
    source_edge_lang: str = "en",
    timeout: float = 5.0,
    opener: HttpOpener | None = None,
) -> str:
    url = (
        f"https://api-edge.cognitive.microsofttranslator.com/translate"
        f"?from={urllib.parse.quote(source_edge_lang or 'en', safe='')}"
        f"&to={urllib.parse.quote(edge_lang, safe='')}&api-version=3.0"
    )
    payload = json.dumps([{"Text": chunk}], ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "User-Agent": f"Galgame_Manager/{__version__}",
        },
        method="POST",
    )
    data = _open_json_request(req, timeout=timeout, opener=opener)
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        raise TitleLookupError("Unexpected Edge Translator response")
    trans_list = data[0].get("translations")
    if not isinstance(trans_list, list) or not trans_list or not isinstance(trans_list[0], dict):
        raise TitleLookupError("Missing Edge Translator text")
    translated = str(trans_list[0].get("text") or "").strip()
    if not translated:
        raise TitleLookupError("Empty Edge Translator response")
    return translated


def _translate_text_edge(
    text: str,
    lang: str,
    *,
    source_lang: str = "en",
    timeout: float = 5.0,
    opener: HttpOpener | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> str:
    global _EDGE_TOKEN_STATE
    edge_lang = _EDGE_LANG_MAP.get(lang)
    src_edge_lang = _EDGE_LANG_MAP.get(source_lang, "en")
    if not edge_lang or _is_cancelled(is_cancelled):
        return ""
    token = _fetch_edge_translate_token(timeout=min(timeout, 4.0), opener=opener)
    chunks = _split_translation_chunks(text, limit=2400)
    results = list(chunks)
    try:
        for idx, ch in enumerate(chunks):
            if _is_cancelled(is_cancelled):
                return ""
            if not ch:
                continue
            results[idx] = _translate_chunk_edge(
                ch,
                edge_lang,
                token,
                source_edge_lang=src_edge_lang,
                timeout=timeout,
                opener=opener,
            )
    except Exception:
        if opener is None:
            with _EDGE_TOKEN_LOCK:
                _EDGE_TOKEN_STATE = ("", 0.0)
        raise
    return re.sub(r"\n{3,}", "\n\n", "\n".join(results)).strip()


def _translate_chunk_mymemory(
    chunk: str,
    target_lang: str,
    *,
    source_lang: str = "en",
    timeout: float = 8.0,
    opener: HttpOpener | None = None,
) -> str:
    q = urllib.parse.quote(chunk, safe="")
    url = f"https://api.mymemory.translated.net/get?q={q}&langpair={source_lang}|{target_lang}"
    data = _http_get_json(url, timeout=timeout, opener=opener)
    resp_data = data.get("responseData") if isinstance(data, dict) else None
    translated = str((resp_data.get("translatedText") if isinstance(resp_data, dict) else None) or "").strip()
    upper = translated.upper()
    if not translated or any(m in upper for m in _MYMEMORY_BAD_MARKERS):
        raise TitleLookupError(f"Translation service error: {translated[:120]}")
    return translated


def _translate_text_mymemory(
    text: str,
    target_lang: str,
    *,
    source_lang: str = "en",
    timeout: float = 6.0,
    opener: HttpOpener | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> str:
    chunks = _split_translation_chunks(text, limit=420)
    results = list(chunks)
    for idx, ch in enumerate(chunks):
        if _is_cancelled(is_cancelled):
            return ""
        if not ch:
            continue
        last_exc: Exception | None = None
        for attempt in range(2):
            if _is_cancelled(is_cancelled):
                return ""
            try:
                results[idx] = _translate_chunk_mymemory(
                    ch, target_lang, source_lang=source_lang, timeout=timeout, opener=opener
                )
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                if opener is not None:
                    break
                if attempt == 0 and not _is_cancelled(is_cancelled):
                    time.sleep(0.35)
        if last_exc is not None:
            raise last_exc
    return re.sub(r"\n{3,}", "\n\n", "\n".join(results)).strip()


def _extract_base_title(title: str) -> str:
    """Return the main title preceding a subtitle delimiter (dash/tilde/colon), or `""`."""
    parts = _SUBTITLE_SPLIT_RE.split(title.strip(), maxsplit=1)
    if len(parts) < 2:
        return ""
    base = parts[0].strip()
    if len(_normalize_text(base)) >= 2 and base != title.strip():
        return base
    return ""


def _fetch_wikipedia_intro(
    title: str,
    lang: str,
    *,
    timeout: float = 6.0,
    opener: HttpOpener | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> str:
    """Fallback synopsis lookup from Japanese, Simplified Chinese, or English Wikipedia."""
    clean_title = title.strip()
    if not clean_title or lang not in ("ja", "zh", "en") or _is_cancelled(is_cancelled):
        return ""

    def _query_wiki(params: dict[str, str]) -> Any:
        if _is_cancelled(is_cancelled):
            return None
        url = f"https://{lang}.wikipedia.org/w/api.php?{urllib.parse.urlencode(params)}"
        try:
            return _http_get_json(url, timeout=timeout, opener=opener)
        except TitleLookupError:
            return None

    def _extract_from_title(target_title: str) -> str:
        params: dict[str, str] = {
            "action": "query",
            "prop": "extracts",
            "exintro": "1",
            "explaintext": "1",
            "redirects": "1",
            "titles": target_title,
            "format": "json",
        }
        if lang == "zh":
            params["variant"] = "zh-cn"
        data = _query_wiki(params)
        query_obj = data.get("query") if isinstance(data, dict) else None
        pages = query_obj.get("pages") if isinstance(query_obj, dict) else None
        if not isinstance(pages, dict):
            return ""
        for page_id, page in pages.items():
            if str(page_id) == "-1" or not isinstance(page, dict):
                continue
            extract = str(page.get("extract") or "").strip()
            if extract:
                return re.sub(r"\n{3,}", "\n\n", extract).strip()
        return ""

    base_title = _extract_base_title(clean_title)
    spaced_title = re.sub(r"\s+", " ", _WIKI_DASH_SPACE_RE.sub(" ", clean_title)).strip()

    # 1. Exact article lookup (full title, then base title before subtitle delimiter)
    for exact_cand in (clean_title, base_title):
        if not exact_cand:
            continue
        exact = _extract_from_title(exact_cand)
        if exact:
            return exact

    # 2. Search fallback handling full-width dashes, spacing variants, and subtitled titles
    search_queries: list[str] = []
    for sq in (clean_title, spaced_title, base_title):
        if sq and sq not in search_queries:
            search_queries.append(sq)

    tried_hits: set[str] = set()
    for sq in search_queries:
        search_data = _query_wiki(
            {
                "action": "query",
                "list": "search",
                "srsearch": sq,
                "srlimit": "3",
                "format": "json",
            }
        )
        q_obj = search_data.get("query") if isinstance(search_data, dict) else None
        hits = q_obj.get("search") if isinstance(q_obj, dict) else None
        if not isinstance(hits, list):
            continue
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            hit_title = str(hit.get("title") or "").strip()
            if not hit_title or hit_title in tried_hits:
                continue
            tried_hits.add(hit_title)
            full_score = _score_title_pool(clean_title, [hit_title])
            base_score = (
                _score_title_pool(base_title, [hit_title])
                if base_title and len(_normalize_text(base_title)) >= 3
                else 0.0
            )
            if full_score >= 0.68 or base_score >= 0.80:
                found = _extract_from_title(hit_title)
                if found:
                    return found
    return ""


def localize_description(
    en_text: str,
    lang: str,
    *,
    title: str = "",
    cache_root: Path | None = None,
    timeout: float = 12.0,
    opener: HttpOpener | None = None,
    fallback_to_source: bool = True,
    is_cancelled: Callable[[], bool] | None = None,
) -> str:
    """Localize a synopsis from any detected language (`en`/`zh`/`ja`) to match `lang` with cache."""
    if _is_cancelled(is_cancelled):
        return ""
    cleaned = clean_vndb_description(en_text)
    code = (lang or "en").strip().lower()
    if code not in _MYMEMORY_LANG_MAP:
        return cleaned

    if cleaned and text_matches_language(cleaned, code):
        return cleaned

    if not cleaned:
        if title and not _is_cancelled(is_cancelled):
            wiki_text = _fetch_wikipedia_intro(
                title, code, timeout=min(timeout, 5.0), opener=opener, is_cancelled=is_cancelled
            )
            if not _is_cancelled(is_cancelled) and wiki_text and text_matches_language(wiki_text, code):
                return wiki_text
            # Fall back to another language's Wikipedia intro and translate it to `code`.
            for alt_lang in ("ja", "zh", "en"):
                if alt_lang == code or _is_cancelled(is_cancelled):
                    continue
                alt_wiki = _fetch_wikipedia_intro(
                    title, alt_lang, timeout=min(timeout, 4.0), opener=opener, is_cancelled=is_cancelled
                )
                if alt_wiki:
                    cleaned = alt_wiki
                    break
        if not cleaned:
            return ""

    cached = get_cached_description(cleaned, code, cache_root=cache_root)
    if cached:
        return cached

    src_code = detect_synopsis_language(cleaned)
    if src_code == code:
        return cleaned
    src_api = _MYMEMORY_LANG_MAP.get(src_code, "en")
    target = _MYMEMORY_LANG_MAP[code]
    translated_text = ""
    backends: list[Callable[[], str]] = [
        lambda: _translate_text_google_gtx(
            cleaned, target, source_lang=src_api, timeout=min(timeout, 4.5), opener=opener, is_cancelled=is_cancelled
        ),
        lambda: _translate_text_edge(
            cleaned, code, source_lang=src_code, timeout=min(timeout, 5.0), opener=opener, is_cancelled=is_cancelled
        ),
        lambda: _translate_text_mymemory(
            cleaned, target, source_lang=src_api, timeout=min(timeout, 6.0), opener=opener, is_cancelled=is_cancelled
        ),
    ]
    for translate_fn in backends:
        if _is_cancelled(is_cancelled):
            return ""
        try:
            candidate = translate_fn()
            if _is_cancelled(is_cancelled):
                return ""
            if candidate and text_matches_language(candidate, code):
                translated_text = candidate
                break
        except Exception:
            continue

    if not translated_text and title and not _is_cancelled(is_cancelled):
        wiki_text = _fetch_wikipedia_intro(
            title, code, timeout=min(timeout, 5.0), opener=opener, is_cancelled=is_cancelled
        )
        if not _is_cancelled(is_cancelled) and wiki_text and text_matches_language(wiki_text, code):
            translated_text = wiki_text

    if _is_cancelled(is_cancelled):
        return ""

    if not translated_text:
        return cleaned if fallback_to_source else ""

    cached_file = description_cache_path(cleaned, code, cache_root=cache_root)
    try:
        atomic_write_text(cached_file, translated_text)
    except OSError:
        pass
    return translated_text
