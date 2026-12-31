"""Automatic background downloader and installer for GE-Proton compatibility tools."""

from __future__ import annotations

import json
import os
import shutil
import stat
import tarfile
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import __version__, default_steam_root
from .proton import discover_proton_tools
from .utils import close_http_error, is_subpath

GE_PROTON_REPO = "GloriousEggroll/proton-ge-custom"
GE_PROTON_LATEST_API_URL = f"https://api.github.com/repos/{GE_PROTON_REPO}/releases/latest"
GE_PROTON_LATEST_WEB_URL = f"https://github.com/{GE_PROTON_REPO}/releases/latest"
GE_PROTON_DOWNLOAD_URL_TMPL = (
    f"https://github.com/{GE_PROTON_REPO}/releases/download/{{tag}}/{{tag}}.tar.gz"
)

DEFAULT_GE_PROTON_TARGETS: tuple[str, ...] = (
    "latest",
    "GE-Proton10-34",
    "GE-Proton9-27",
    "GE-Proton8-32",
)

HttpOpener = Callable[[urllib.request.Request, float], Any]


@dataclass(slots=True)
class ProtonDownloadItem:
    """Live status for one GE-Proton target version."""

    spec: str
    tag: str
    status: str = "pending"  # pending | skipped | downloading | extracting | done | failed
    bytes_done: int = 0
    bytes_total: int = 0
    error: str = ""
    download_url: str = ""


def _is_cancelled(cb: Callable[[], bool] | None) -> bool:
    return bool(cb is not None and cb())


def default_compat_tools_dir(steam_root: Path | None = None) -> Path:
    """Return Steam's primary user `compatibilitytools.d` directory."""
    root = (steam_root or default_steam_root()).expanduser()
    return root / "compatibilitytools.d"


def is_proton_version_installed(
    tag: str,
    *,
    steam_root: Path | None = None,
) -> bool:
    """Return True if a GE-Proton folder/tool matching `tag` already exists locally."""
    wanted = (tag or "").strip().lower()
    if not wanted or wanted == "latest":
        return False
    root = (steam_root or default_steam_root()).expanduser()
    search_dirs = [
        root / "compatibilitytools.d",
        Path.home() / ".steam" / "root" / "compatibilitytools.d",
        Path("/usr/share/steam/compatibilitytools.d"),
    ]
    for cdir in search_dirs:
        if not cdir.is_dir():
            continue
        try:
            for entry in cdir.iterdir():
                if not entry.is_dir():
                    continue
                if entry.name.strip().lower() == wanted and (entry / "proton").is_file():
                    return True
        except OSError:
            continue
    for tool in discover_proton_tools(root):
        names = (
            tool.compat_name.strip().lower(),
            tool.display_name.strip().lower(),
            tool.root_dir.name.strip().lower(),
        )
        if wanted in names and tool.proton_script.is_file():
            return True
    return False


def resolve_latest_ge_proton_release(
    *,
    timeout: float = 12.0,
    opener: HttpOpener | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> tuple[str, str]:
    """Return `(tag_name, tar_gz_url)` for the latest GE-Proton release from GitHub."""
    if _is_cancelled(is_cancelled):
        return "", ""
    req = urllib.request.Request(
        GE_PROTON_LATEST_API_URL,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"Galgame_Manager/{__version__}",
        },
        method="GET",
    )
    try:
        resp_ctx = (
            opener(req, timeout)
            if opener is not None
            else urllib.request.urlopen(req, timeout=timeout)
        )
        with resp_ctx as resp:
            raw = resp.read().decode("utf-8", "replace")
        data = json.loads(raw)
        if isinstance(data, dict):
            tag = str(data.get("tag_name") or "").strip()
            tar_url = ""
            assets = data.get("assets")
            if isinstance(assets, list):
                for asset in assets:
                    if not isinstance(asset, dict):
                        continue
                    name = str(asset.get("name") or "")
                    dl = str(asset.get("browser_download_url") or "").strip()
                    if name.endswith(".tar.gz") and dl:
                        tar_url = dl
                        break
            if tag:
                return tag, tar_url or GE_PROTON_DOWNLOAD_URL_TMPL.format(tag=tag)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        close_http_error(exc)

    if _is_cancelled(is_cancelled):
        return "", ""

    # Fallback: follow the GitHub web redirect `/releases/latest` -> `/releases/tag/<tag>`
    web_req = urllib.request.Request(
        GE_PROTON_LATEST_WEB_URL,
        headers={"User-Agent": f"Galgame_Manager/{__version__}"},
        method="GET",
    )
    try:
        resp_ctx = (
            opener(web_req, timeout)
            if opener is not None
            else urllib.request.urlopen(web_req, timeout=timeout)
        )
        with resp_ctx as resp:
            final_url = str(getattr(resp, "geturl", lambda: "")() or "")
        if "/releases/tag/" in final_url:
            tag = final_url.rsplit("/releases/tag/", 1)[-1].split("?", 1)[0].strip("/")
            if tag:
                return tag, GE_PROTON_DOWNLOAD_URL_TMPL.format(tag=tag)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        close_http_error(exc)
    return "", ""


def plan_ge_proton_downloads(
    targets: tuple[str, ...] = DEFAULT_GE_PROTON_TARGETS,
    *,
    steam_root: Path | None = None,
    opener: HttpOpener | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> list[ProtonDownloadItem]:
    """Resolve target GE-Proton versions, deduplicate, and mark locally installed ones as skipped."""
    items: list[ProtonDownloadItem] = []
    seen_tags: set[str] = set()
    for spec in targets:
        if _is_cancelled(is_cancelled):
            break
        raw_spec = spec.strip()
        if not raw_spec:
            continue
        if raw_spec.lower() == "latest":
            tag, dl_url = resolve_latest_ge_proton_release(
                opener=opener, is_cancelled=is_cancelled
            )
            if not tag:
                items.append(
                    ProtonDownloadItem(
                        spec="latest",
                        tag="GE-Proton (Latest)",
                        status="failed",
                        error="Failed to resolve latest GE-Proton release tag",
                    )
                )
                continue
        else:
            tag = raw_spec
            dl_url = GE_PROTON_DOWNLOAD_URL_TMPL.format(tag=tag)

        key = tag.lower()
        if key in seen_tags:
            continue
        seen_tags.add(key)

        already = is_proton_version_installed(tag, steam_root=steam_root)
        items.append(
            ProtonDownloadItem(
                spec=raw_spec,
                tag=tag,
                status="skipped" if already else "pending",
                download_url=dl_url,
            )
        )
    return items


def _safe_extract_tar_gz(
    archive_path: Path,
    dest_dir: Path,
    *,
    is_cancelled: Callable[[], bool] | None = None,
) -> None:
    """Safely extract a `.tar.gz` archive into `dest_dir`, blocking path traversal."""
    dest_resolved = dest_dir.resolve()
    with tarfile.open(archive_path, "r:gz") as tf:
        members = tf.getmembers()
        for member in members:
            if _is_cancelled(is_cancelled):
                raise RuntimeError("cancelled")
            name = member.name
            if not name or name.startswith("/") or ".." in Path(name).parts:
                raise RuntimeError(f"Unsafe archive entry path: {name}")
            target_path = (dest_resolved / name).resolve()
            if target_path != dest_resolved and not is_subpath(target_path, dest_resolved):
                raise RuntimeError(f"Archive entry escapes destination: {name}")
            if member.issym():
                # Keep relative symlinks inside the extracted tree (GE-Proton uses internal symlinks).
                if os.path.isabs(member.linkname):
                    raise RuntimeError(f"Unsafe absolute symlink in archive: {member.linkname}")
                sym_resolved = (target_path.parent / member.linkname).resolve()
                if sym_resolved != dest_resolved and not is_subpath(sym_resolved, dest_resolved):
                    raise RuntimeError(f"Unsafe relative symlink escaping archive: {member.linkname}")
            elif member.islnk():
                link_target = (dest_resolved / member.linkname).resolve()
                if link_target != dest_resolved and not is_subpath(link_target, dest_resolved):
                    raise RuntimeError(f"Unsafe hardlink target in archive: {member.linkname}")
            tf.extract(member, path=dest_resolved, set_attrs=True)


def download_and_install_ge_proton(
    tag: str,
    *,
    download_url: str = "",
    steam_root: Path | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    on_stage: Callable[[str], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    opener: HttpOpener | None = None,
    timeout: float = 30.0,
) -> Path:
    """Download, extract, and install a GE-Proton release into `compatibilitytools.d/<tag>`."""
    clean_tag = (tag or "").strip()
    if not clean_tag or "/" in clean_tag or "\\" in clean_tag or clean_tag in (".", "..") or ".." in clean_tag:
        raise RuntimeError(f"Invalid GE-Proton release tag: {tag!r}")
    tag = clean_tag
    compat_dir = default_compat_tools_dir(steam_root)
    compat_dir.mkdir(parents=True, exist_ok=True)
    final_dir = compat_dir / tag
    if is_proton_version_installed(tag, steam_root=steam_root):
        return final_dir

    url = (download_url or "").strip() or GE_PROTON_DOWNLOAD_URL_TMPL.format(tag=tag)
    part_file = compat_dir / f".gm_dl_{tag}.tar.gz.part"
    extract_tmp: Path | None = None
    try:
        if on_stage is not None:
            on_stage("downloading")
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/octet-stream,*/*",
                "User-Agent": f"Galgame_Manager/{__version__}",
            },
            method="GET",
        )
        resp_ctx = (
            opener(req, timeout)
            if opener is not None
            else urllib.request.urlopen(req, timeout=timeout)
        )
        bytes_done = 0
        bytes_total = 0
        with resp_ctx as resp:
            hdr_len = None
            if hasattr(resp, "headers") and resp.headers is not None:
                hdr_len = resp.headers.get("Content-Length")
            if hdr_len is not None:
                try:
                    bytes_total = max(0, int(hdr_len))
                except ValueError:
                    bytes_total = 0
            if on_progress is not None:
                on_progress(0, bytes_total)
            with part_file.open("wb") as out_fh:
                while True:
                    if _is_cancelled(is_cancelled):
                        raise RuntimeError("cancelled")
                    chunk = resp.read(262144)
                    if not chunk:
                        break
                    out_fh.write(chunk)
                    bytes_done += len(chunk)
                    if on_progress is not None:
                        on_progress(bytes_done, bytes_total)

        if _is_cancelled(is_cancelled):
            raise RuntimeError("cancelled")
        if bytes_done <= 0 or not part_file.is_file():
            raise RuntimeError(f"Downloaded empty archive for {tag}")

        if on_stage is not None:
            on_stage("extracting")
        extract_tmp = Path(tempfile.mkdtemp(prefix=f".gm_extract_{tag}_", dir=str(compat_dir)))
        _safe_extract_tar_gz(part_file, extract_tmp, is_cancelled=is_cancelled)

        # Locate the extracted root directory containing `proton`
        extracted_root: Path | None = None
        if (extract_tmp / tag / "proton").is_file():
            extracted_root = extract_tmp / tag
        elif (extract_tmp / "proton").is_file():
            extracted_root = extract_tmp
        else:
            for child in sorted(extract_tmp.iterdir()):
                if child.is_dir() and (child / "proton").is_file():
                    extracted_root = child
                    break
        if extracted_root is None:
            raise RuntimeError(f"Extracted archive for {tag} is missing the `proton` executable")

        proton_bin = extracted_root / "proton"
        try:
            mode = proton_bin.stat().st_mode
            proton_bin.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except OSError:
            pass

        if final_dir.exists():
            shutil.rmtree(final_dir, ignore_errors=True)
        shutil.move(str(extracted_root), str(final_dir))
        if extracted_root == extract_tmp:
            extract_tmp = None
        return final_dir
    finally:
        try:
            part_file.unlink(missing_ok=True)
        except OSError:
            pass
        if extract_tmp is not None and extract_tmp.exists():
            shutil.rmtree(extract_tmp, ignore_errors=True)
