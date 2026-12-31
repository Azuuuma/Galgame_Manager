"""Rootless disc mounting (built-in FUSE, 7zz extraction, and udisksctl) and slot management.

Key design guarantees for SteamOS:
1. Zero root / zero `steamos-readonly disable`: prefers built-in silent userspace
   FUSE (`fuse_iso`), falling back to `7zz` extraction or `udisksctl` PolicyKit
   loop-setup + mount without triggering KDE device popups in normal AUTO mode.
2. All discs are mounted BEFORE Proton starts so every backing mount point can
   be passed into `STEAM_COMPAT_MOUNTS` (pressure-vessel isolation safe).
3. Every disc gets a tiny writable wrapper directory (`slot_discN/` or `slot_active/`)
   populated with symlinks to the mount point plus `.windows-label` and `.windows-serial`
   files, so Wine's `GetVolumeInformation` sees the true disc label and distinct serial.
4. Supports four mapping modes:
   - `auto`: merge non-conflicting multi-disc images on D: (with extra drives E:/F:...);
     fall back to `hot_swap` when payload files conflict
   - `hot_swap`: single D: drive updated in-place via `slot_active/` (preserves cwd inode)
   - `multi_drive`: D:, E:, F:, ... mounted simultaneously
   - `merged`: single zero-copy recursive symlink tree combining all discs on D:
     (InstallSession also exposes Disc 2+ simultaneously on E:, F:, ... for label checks)
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import zlib
from collections.abc import Callable
from pathlib import Path

from ..i18n import tr
from .disc_image import CancelCheck, ConversionCancelled, ProgressCallback, convert_to_iso
from .fuse_iso import find_fusermount, mount_iso_fuse, unmount_fuse_path
from .models import DiscImage, InstallerCandidate, MountBackend, MountedDisc
from .utils import atomic_symlink, atomic_write_bytes, decode_text_bytes, find_binary, find_sevenzip

LogCallback = Callable[[str], None]

LOOP_RE = re.compile(r"(/dev/loop\d+)")
MOUNT_RE = re.compile(r"Mounted\s+\S+\s+at\s+(.+?)\.?$")
ID_LABEL_RE = re.compile(r"^[ \t]*IdLabel:[ \t]*([^\r\n]+?)[ \t]*$", re.MULTILINE)
MOUNT_POINTS_RE = re.compile(r"^[ \t]*MountPoints:[ \t]*([^\r\n]+?)[ \t]*$", re.MULTILINE)

INSTALLER_NAME_SCORES: list[tuple[re.Pattern[str], int]] = [
    (re.compile(r"^setup\.exe$", re.IGNORECASE), 100),
    (re.compile(r"^install(er)?\.exe$", re.IGNORECASE), 95),
    (re.compile(r"^autorun\.exe$", re.IGNORECASE), 85),
    (re.compile(r"^start\.exe$", re.IGNORECASE), 80),
    (re.compile(r"^inst.*\.exe$", re.IGNORECASE), 70),
    (re.compile(r"^setup.*\.exe$", re.IGNORECASE), 75),
    (re.compile(r"^(dxsetup|vcredist|uninst|redist)", re.IGNORECASE), -50),
]


def _run_cmd(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    # Keep UTF-8 path/label handling while forcing English udisksctl status labels.
    env["LC_MESSAGES"] = "C"
    return subprocess.run(cmd, env=env, capture_output=True, text=True)


def _udisks_info(udisksctl: Path, loop_dev: str) -> tuple[str, Path | None]:
    res = _run_cmd([str(udisksctl), "info", "-b", loop_dev])
    if res.returncode != 0:
        return "", None
    label = ""
    m_label = ID_LABEL_RE.search(res.stdout)
    if m_label:
        label = m_label.group(1).strip()
    mp: Path | None = None
    m_mp = MOUNT_POINTS_RE.search(res.stdout)
    if m_mp:
        raw_mp = m_mp.group(1).strip()
        if raw_mp:
            # MountPoints may contain unescaped spaces for labels with spaces;
            # single loop mount points on SteamOS occupy the entire value.
            mp = Path(raw_mp.splitlines()[0].strip())
    return label, mp


PAYLOAD_CONFLICT_EXTS = {
    ".lac", ".cab", ".bin", ".pak", ".xp3", ".dat", ".arc", ".pck", ".g00",
    ".rpa", ".nsa", ".mpk", ".afs", ".cpk", ".7z", ".zip", ".rar", ".001",
    ".002", ".hdr", ".msi", ".iso", ".img", ".ogg", ".wav", ".mpg", ".wmv",
}
PAYLOAD_CONFLICT_MIN_BYTES = 256 * 1024


def write_windows_label(slot_dir: Path, label: str) -> None:
    """Atomically write Wine's `.windows-label` file (no trailing newline)."""
    cleaned = label.strip("\x00\r\n")
    target = slot_dir / ".windows-label"
    if cleaned:
        atomic_write_bytes(target, cleaned.encode("utf-8"))
    elif target.exists():
        target.unlink()


def write_windows_serial(slot_dir: Path, disc_index: int, label: str) -> None:
    """Atomically write Wine's `.windows-serial` (8-char hex DWORD) distinct per disc."""
    seed = f"{disc_index}:{label.strip()}".encode("utf-8", errors="ignore")
    serial = (zlib.crc32(seed) & 0xFFFFFFFF) or (disc_index & 0xFFFFFFFF) or 1
    atomic_write_bytes(slot_dir / ".windows-serial", f"{serial:08x}".encode("ascii"))


def _atomic_file_symlink(src: Path, link_path: Path) -> None:
    """Atomically create or replace a file symlink in-place."""
    target = src.resolve() if src.is_symlink() else src
    atomic_symlink(target, link_path)


def _stop_fuse_process(proc: object | None) -> None:
    """Close stdio pipes and terminate a background FUSE daemon cleanly."""
    if proc is None:
        return
    for pipe_name in ("stdin", "stdout", "stderr"):
        pipe = getattr(proc, pipe_name, None)
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass
    try:
        proc.wait(timeout=2.0)
    except Exception:
        try:
            proc.terminate()
            proc.wait(timeout=1.5)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass


def _files_appear_identical(p1: Path, p2: Path, size: int) -> bool:
    """Fast head+tail comparison to distinguish identical shared files from real disc conflicts."""
    sample = 4096
    try:
        with p1.open("rb") as f1, p2.open("rb") as f2:
            if f1.read(sample) != f2.read(sample):
                return False
            if size > sample:
                tail_off = max(sample, size - sample)
                f1.seek(tail_off)
                f2.seek(tail_off)
                if f1.read(sample) != f2.read(sample):
                    return False
        return True
    except OSError:
        return False


def discs_have_payload_conflicts(discs: list[MountedDisc]) -> bool:
    """Return True if two discs contain DIFFERENT payload files at the same path."""
    if len(discs) < 2:
        return False
    seen: dict[str, tuple[int, int, Path]] = {}  # rel_lower -> (disc_index, size, path)
    for disc in discs:
        root = disc.mount_point
        if not root.is_dir():
            continue
        for dp, _, fns in os.walk(root):
            dp_path = Path(dp)
            rel_dir = dp_path.relative_to(root)
            for fn in fns:
                if fn in (".windows-label", ".windows-serial"):
                    continue
                rel = str(rel_dir / fn) if rel_dir != Path(".") else fn
                key = rel.replace("\\", "/").lower()
                fpath = dp_path / fn
                try:
                    sz = fpath.stat().st_size
                except OSError:
                    sz = 0
                prev = seen.get(key)
                if prev is not None and prev[0] != disc.index:
                    # Identical shared files on both discs (e.g. DirectX redist or setup.exe) are NOT conflicts.
                    if sz == prev[1] and _files_appear_identical(prev[2], fpath, sz):
                        continue
                    ext = Path(fn).suffix.lower()
                    if (
                        ext in PAYLOAD_CONFLICT_EXTS
                        or sz >= PAYLOAD_CONFLICT_MIN_BYTES
                        or prev[1] >= PAYLOAD_CONFLICT_MIN_BYTES
                    ):
                        return True
                else:
                    seen[key] = (disc.index, sz, fpath)
    return False


def update_active_slot(
    active_dir: Path,
    primary_disc: MountedDisc,
    *,
    merged_discs: list[MountedDisc] | None = None,
) -> list[str]:
    """Update `active_dir` in-place WITHOUT deleting `active_dir` itself.

    Preserving `active_dir`'s directory inode ensures a running Windows installer
    whose Unix `cwd` was pinned to `D:\\` at launch immediately sees the swapped
    disc's files and updated `.windows-label` on both relative and `D:\\` paths.
    """
    active_dir.mkdir(parents=True, exist_ok=True)
    ordered = (
        [primary_disc, *(d for d in merged_discs if d.index != primary_disc.index)]
        if merged_discs
        else [primary_disc]
    )
    conflicts: list[str] = []

    # Build recursive desired tree: name_lower -> (display_name, nested_dir_dict | src_file_path)
    # so the persistent active slot can be reconciled in-place.
    desired_tree: dict[str, tuple[str, dict | Path]] = {}

    def collect(src_dir: Path, node: dict[str, tuple[str, dict | Path]], rel_prefix: str) -> None:
        if not src_dir.is_dir():
            return
        for entry in sorted(src_dir.iterdir(), key=lambda p: p.name.lower()):
            if entry.name in (".windows-label", ".windows-serial"):
                continue
            rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
            key = entry.name.lower()
            if entry.is_dir() and not entry.is_symlink():
                existing = node.get(key)
                if existing is not None and isinstance(existing[1], dict):
                    collect(entry, existing[1], rel)
                elif existing is not None:
                    conflicts.append(rel)
                else:
                    sub_node: dict[str, tuple[str, dict | Path]] = {}
                    node[key] = (entry.name, sub_node)
                    collect(entry, sub_node, rel)
            else:
                if key in node:
                    conflicts.append(rel)
                else:
                    node[key] = (entry.name, entry)

    for disc in ordered:
        collect(disc.mount_point, desired_tree, "")

    def sync_dir(dst: Path, node: dict[str, tuple[str, dict | Path]]) -> None:
        desired_names = {name for name, _ in node.values()}
        for existing in list(dst.iterdir()):
            if existing.name in (".windows-label", ".windows-serial"):
                continue
            if existing.name not in desired_names:
                try:
                    if existing.is_dir() and not existing.is_symlink():
                        shutil.rmtree(existing)
                    else:
                        existing.unlink()
                except OSError:
                    pass
        for name, val in node.values():
            child_path = dst / name
            if isinstance(val, dict):
                if child_path.is_symlink() or child_path.is_file():
                    child_path.unlink(missing_ok=True)
                child_path.mkdir(exist_ok=True)
                sync_dir(child_path, val)
            else:
                _atomic_file_symlink(val, child_path)

    sync_dir(active_dir, desired_tree)
    write_windows_label(active_dir, primary_disc.volume_label)
    write_windows_serial(active_dir, primary_disc.index, primary_disc.volume_label)
    return conflicts


def build_symlink_slot(
    source_dir: Path,
    slot_dir: Path,
    volume_label: str,
    *,
    disc_index: int = 1,
) -> Path:
    """Create a writable slot directory containing symlinks to `source_dir` entries."""
    if slot_dir.exists():
        shutil.rmtree(slot_dir)
    slot_dir.mkdir(parents=True, exist_ok=True)
    for entry in source_dir.iterdir():
        if entry.name in (".windows-label", ".windows-serial"):
            continue
        link_path = slot_dir / entry.name
        os.symlink(entry.resolve() if entry.is_symlink() else entry, link_path)
    write_windows_label(slot_dir, volume_label)
    write_windows_serial(slot_dir, disc_index, volume_label)
    return slot_dir


def build_merged_slot(
    discs: list[MountedDisc],
    merged_dir: Path,
) -> tuple[Path, list[str]]:
    """Recursively merge multiple disc roots into one zero-copy symlink tree.

    When two discs contain the same file path (case-insensitive), Disc 1 wins
    and the relative path is returned in `conflicts`.
    """
    if merged_dir.exists():
        shutil.rmtree(merged_dir)
    merged_dir.mkdir(parents=True, exist_ok=True)
    if not discs:
        return merged_dir, []
    conflicts = update_active_slot(merged_dir, discs[0], merged_discs=discs)
    return merged_dir, conflicts


def parse_autorun_inf(disc_root: Path) -> str | None:
    """Parse `autorun.inf` (case-insensitive) and return the `open=` relative path."""
    autorun: Path | None = None
    try:
        for entry in disc_root.iterdir():
            if entry.is_file() and entry.name.lower() == "autorun.inf":
                autorun = entry
                break
    except OSError:
        return None
    if autorun is None:
        return None

    try:
        raw = autorun.read_bytes()
    except OSError:
        return None
    text = decode_text_bytes(raw)
    if not text:
        return None

    in_autorun = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(";"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            in_autorun = stripped[1:-1].strip().lower() == "autorun"
            continue
        if in_autorun and "=" in stripped:
            key, val = stripped.split("=", 1)
            if key.strip().lower() == "open":
                cmd = val.strip()
                if cmd.startswith('"'):
                    end_q = cmd.find('"', 1)
                    exe_ref = cmd[1:end_q] if end_q != -1 else cmd.strip('"')
                else:
                    full_norm = cmd.replace("\\", "/")
                    while full_norm.startswith("./"):
                        full_norm = full_norm[2:]
                    full_norm = full_norm.lstrip("/")
                    full_match = _resolve_rel_case_insensitive(disc_root, full_norm) if full_norm else None
                    if full_match and (disc_root / full_match).is_file():
                        return full_match
                    exe_ref = cmd.split()[0] if cmd.split() else ""
                exe_ref = exe_ref.replace("\\", "/")
                while exe_ref.startswith("./"):
                    exe_ref = exe_ref[2:]
                exe_ref = exe_ref.lstrip("/")
                if exe_ref:
                    return _resolve_rel_case_insensitive(disc_root, exe_ref) or exe_ref
    return None


def _resolve_rel_case_insensitive(root: Path, rel: str) -> str | None:
    cur = root
    parts_out: list[str] = []
    for part in [p for p in rel.replace("\\", "/").split("/") if p and p != "."]:
        try:
            match = next(
                (c for c in cur.iterdir() if c.name.lower() == part.lower()),
                None,
            )
        except OSError:
            return None
        if match is None:
            return None
        parts_out.append(match.name)
        cur = match
    return "/".join(parts_out) if parts_out else None


def find_installer_candidates(
    disc_root: Path,
    *,
    preferred_installer: str = "",
) -> list[InstallerCandidate]:
    """Return ranked installer executable candidates from Disc 1 or an EXE installer folder."""
    found: dict[str, InstallerCandidate] = {}

    def add(rel: str, source: str, score: int) -> None:
        key = rel.lower()
        if key not in found or score > found[key].score:
            found[key] = InstallerCandidate(relative_path=rel, source=source, score=score)

    if preferred_installer:
        pref_rel = _resolve_rel_case_insensitive(disc_root, preferred_installer)
        if pref_rel and (disc_root / pref_rel).is_file():
            add(pref_rel, "selected_exe", 1000)

    autorun_rel = parse_autorun_inf(disc_root)
    if autorun_rel and (disc_root / autorun_rel).is_file():
        add(autorun_rel, "autorun.inf", 300)

    def score_name(name: str, base: int) -> int:
        s = base
        for pattern, delta in INSTALLER_NAME_SCORES:
            if pattern.search(name):
                s += delta
                break
        return s

    try:
        for entry in sorted(disc_root.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_file() and entry.suffix.lower() in (".exe", ".msi"):
                add(entry.name, "root_scan", score_name(entry.name, 50))
            elif entry.is_dir():
                for sub in sorted(entry.iterdir(), key=lambda p: p.name.lower()):
                    if sub.is_file() and sub.suffix.lower() in (".exe", ".msi"):
                        rel = f"{entry.name}/{sub.name}"
                        add(rel, "subdir_scan", score_name(sub.name, 20))
    except OSError:
        pass

    return sorted(found.values(), key=lambda c: (-c.score, c.relative_path.lower()))


class DiscMountManager:
    """Manages mounting, slot wrapping, and cleanup for a single install session."""

    def __init__(
        self,
        work_dir: Path,
        *,
        extra_bin_dirs: list[Path] | None = None,
        udisksctl_path: Path | None = None,
        sevenzip_path: Path | None = None,
        log: LogCallback | None = None,
    ) -> None:
        self.work_dir = work_dir.resolve()
        self.extra_bin_dirs = extra_bin_dirs or []
        self._udisksctl = udisksctl_path
        self._sevenzip = sevenzip_path
        self.log = log or (lambda _msg: None)
        self.mounted: list[MountedDisc] = []
        self.active_slot: Path | None = None
        self.merged_slot: Path | None = None
        self.merged_conflicts: list[str] = []

    def _get_udisksctl(self) -> Path | None:
        if self._udisksctl is not None:
            return self._udisksctl
        return find_binary("udisksctl", self.extra_bin_dirs)

    def _get_sevenzip(self) -> Path | None:
        if self._sevenzip is not None:
            return self._sevenzip
        return find_sevenzip(self.extra_bin_dirs)

    def mount_all(
        self,
        discs: list[DiscImage],
        *,
        backend: MountBackend = MountBackend.AUTO,
        keep_converted_iso: bool = False,
        progress: ProgressCallback | None = None,
        is_cancelled: CancelCheck | None = None,
    ) -> list[MountedDisc]:
        """Pre-mount or extract all discs before starting Proton."""
        self.work_dir.mkdir(parents=True, exist_ok=True)
        for idx, image in enumerate(discs, start=1):
            if is_cancelled and is_cancelled():
                raise RuntimeError(tr("err_cancelled"))
            md = self._mount_one(
                idx,
                image,
                backend=backend,
                keep_converted_iso=keep_converted_iso,
                progress=progress,
                is_cancelled=is_cancelled,
            )
            self.mounted.append(md)
        return self.mounted

    def _converted_iso_path(self, idx: int, image: DiscImage, *, keep_converted_iso: bool) -> Path:
        if keep_converted_iso:
            return image.primary_path.parent / f"{image.primary_path.stem}.galgame_manager.iso"
        # Prefix with disc index so multi-disc images sharing a stem (e.g. Disc1/GAME.MDF & Disc2/GAME.MDF) never collide.
        return self.work_dir / "converted" / f"disc{idx}_{image.primary_path.stem}.galgame_manager.iso"

    def _mount_one(
        self,
        idx: int,
        image: DiscImage,
        *,
        backend: MountBackend,
        keep_converted_iso: bool,
        progress: ProgressCallback | None,
        is_cancelled: CancelCheck | None,
    ) -> MountedDisc:
        slot_dir = self.work_dir / f"slot_disc{idx}"
        if image.is_local_dir:
            src_dir = image.primary_path.expanduser().resolve()
            if not src_dir.is_dir():
                raise FileNotFoundError(str(src_dir))
            label = image.volume_label or src_dir.name or f"DISC_{idx}"
            build_symlink_slot(src_dir, slot_dir, label, disc_index=idx)
            self.log(tr("log_mounted_dir", idx=idx, name=image.display_name, mp=src_dir))
            return MountedDisc(
                index=idx,
                image=image,
                mount_point=src_dir,
                slot_dir=slot_dir,
                volume_label=label,
                backend_used="dir",
            )
        if backend == MountBackend.EXTRACT:
            return self._extract_with_7z(
                idx, image, progress=progress, is_cancelled=is_cancelled
            )

        use_explicit_udisks = backend == MountBackend.UDISKS or self._udisksctl is not None
        udisksctl = self._get_udisksctl()
        if backend == MountBackend.UDISKS and udisksctl is None:
            raise RuntimeError(tr("err_no_udisks"))

        iso_to_mount = image.primary_path
        converted_iso: Path | None = None
        if not image.can_direct_mount:
            out_iso = self._converted_iso_path(idx, image, keep_converted_iso=keep_converted_iso)
            self.log(tr("log_converting_iso", idx=idx, name=out_iso.name))
            try:
                iso_to_mount = convert_to_iso(
                    image,
                    out_iso,
                    progress=progress,
                    is_cancelled=is_cancelled,
                    extra_bin_dirs=self.extra_bin_dirs,
                )
                if not keep_converted_iso:
                    converted_iso = iso_to_mount
            except ConversionCancelled:
                raise
            except Exception as exc:
                if backend == MountBackend.AUTO:
                    self.log(tr("log_convert_fallback", idx=idx, err=exc))
                    return self._extract_with_7z(
                        idx, image, progress=progress, is_cancelled=is_cancelled
                    )
                raise

        def _fallback_extract() -> MountedDisc:
            return self._extract_with_7z(
                idx,
                image,
                progress=progress,
                is_cancelled=is_cancelled,
                preconverted_iso=iso_to_mount if iso_to_mount != image.primary_path else None,
                owns_converted_iso=converted_iso is not None,
            )

        # Primary AUTO path: silent userspace FUSE mount (zero root, zero KDE "Disks & Devices" popup).
        if not use_explicit_udisks and find_fusermount() is not None:
            fuse_mp = self.work_dir / f"fuse_disc{idx}"
            fuse_proc: object | None = None
            try:
                fuse_proc, _fs_type, fuse_label = mount_iso_fuse(iso_to_mount, fuse_mp)
                label = fuse_label or image.volume_label or f"DISC_{idx}"
                build_symlink_slot(fuse_mp, slot_dir, label, disc_index=idx)
                self.log(tr("log_mounted", idx=idx, name=image.display_name, mp=fuse_mp, label=label))
                return MountedDisc(
                    index=idx,
                    image=image,
                    mount_point=fuse_mp,
                    slot_dir=slot_dir,
                    volume_label=label,
                    backend_used="fuse",
                    converted_iso=converted_iso,
                    fuse_process=fuse_proc,
                )
            except Exception as exc:
                unmount_fuse_path(fuse_mp, lazy=True)
                _stop_fuse_process(fuse_proc)
                self.log(tr("log_mount_fallback", idx=idx, err=exc))
                # Fall back to silent 7z extraction first so KDE Device Notifier still never pops up.
                if self._get_sevenzip() is not None:
                    return _fallback_extract()

        if udisksctl is None:
            if backend == MountBackend.AUTO:
                self.log(tr("log_udisks_missing_fallback", idx=idx))
                return _fallback_extract()
            if converted_iso and converted_iso.exists():
                converted_iso.unlink(missing_ok=True)
            raise RuntimeError(tr("err_no_udisks"))

        try:
            loop_dev, mount_point, udisks_label = self._udisks_mount(udisksctl, iso_to_mount)
        except Exception as exc:
            if backend == MountBackend.AUTO:
                self.log(tr("log_mount_fallback", idx=idx, err=exc))
                return _fallback_extract()
            if converted_iso and converted_iso.exists():
                converted_iso.unlink(missing_ok=True)
            raise

        label = udisks_label or image.volume_label or f"DISC_{idx}"
        build_symlink_slot(mount_point, slot_dir, label, disc_index=idx)
        self.log(tr("log_mounted", idx=idx, name=image.display_name, mp=mount_point, label=label))
        return MountedDisc(
            index=idx,
            image=image,
            mount_point=mount_point,
            slot_dir=slot_dir,
            volume_label=label,
            backend_used="udisks",
            loop_device=loop_dev,
            converted_iso=converted_iso,
        )

    def _udisks_mount(self, udisksctl: Path, iso_path: Path) -> tuple[str, Path, str]:
        setup = _run_cmd([str(udisksctl), "loop-setup", "-r", "-f", str(iso_path), "--no-user-interaction"])
        if setup.returncode != 0:
            # Older udisksctl versions place --no-user-interaction before or ignore it; retry plainly
            setup = _run_cmd([str(udisksctl), "loop-setup", "-r", "-f", str(iso_path)])
        if setup.returncode != 0:
            raise RuntimeError(setup.stderr.strip() or setup.stdout.strip() or tr("err_loop_setup"))
        m_loop = LOOP_RE.search(setup.stdout + "\n" + setup.stderr)
        if not m_loop:
            raise RuntimeError(tr("err_loop_parse", out=setup.stdout.strip()))
        loop_dev = m_loop.group(1)

        # KDE/udisks2 may auto-mount the loop device immediately; inspect first.
        label, existing_mp = _udisks_info(udisksctl, loop_dev)
        if existing_mp and existing_mp.is_dir():
            return loop_dev, existing_mp, label

        mnt = _run_cmd([str(udisksctl), "mount", "-b", loop_dev, "--no-user-interaction"])
        if mnt.returncode != 0:
            mnt = _run_cmd([str(udisksctl), "mount", "-b", loop_dev])
        if mnt.returncode != 0:
            label2, existing_mp2 = _udisks_info(udisksctl, loop_dev)
            if existing_mp2 and existing_mp2.is_dir():
                return loop_dev, existing_mp2, label2 or label
            _run_cmd([str(udisksctl), "loop-delete", "-b", loop_dev])
            raise RuntimeError(mnt.stderr.strip() or mnt.stdout.strip() or tr("err_mount_fail"))

        m_mp = MOUNT_RE.search(mnt.stdout.strip())
        if m_mp:
            mount_point = Path(m_mp.group(1).strip())
        else:
            label2, mp2 = _udisks_info(udisksctl, loop_dev)
            if mp2 is None or not mp2.is_dir():
                _run_cmd([str(udisksctl), "unmount", "-b", loop_dev])
                _run_cmd([str(udisksctl), "loop-delete", "-b", loop_dev])
                raise RuntimeError(tr("err_mount_parse", out=mnt.stdout.strip()))
            mount_point = mp2
            label = label or label2

        if not label:
            label, _ = _udisks_info(udisksctl, loop_dev)
        return loop_dev, mount_point, label

    def _extract_with_7z(
        self,
        idx: int,
        image: DiscImage,
        *,
        progress: ProgressCallback | None = None,
        is_cancelled: CancelCheck | None = None,
        preconverted_iso: Path | None = None,
        owns_converted_iso: bool = False,
    ) -> MountedDisc:
        sevenzip = self._get_sevenzip()
        if sevenzip is None:
            if owns_converted_iso and preconverted_iso and preconverted_iso.exists():
                preconverted_iso.unlink(missing_ok=True)
            raise RuntimeError(tr("err_no_7z", name=image.display_name))
        source_file = image.primary_path
        converted_iso: Path | None = None
        if preconverted_iso is not None and preconverted_iso.is_file():
            source_file = preconverted_iso
            if owns_converted_iso:
                converted_iso = preconverted_iso
        elif not image.can_direct_mount and image.layout and image.layout.filesystem != "UNKNOWN":
            out_iso = self._converted_iso_path(idx, image, keep_converted_iso=False)
            if out_iso.is_file():
                source_file = out_iso
                converted_iso = out_iso
            else:
                try:
                    source_file = convert_to_iso(
                        image,
                        out_iso,
                        progress=progress,
                        is_cancelled=is_cancelled,
                        extra_bin_dirs=self.extra_bin_dirs,
                    )
                    converted_iso = source_file
                except ConversionCancelled:
                    raise
                except Exception as exc:
                    self.log(tr("log_extract_skip_conv", idx=idx, err=exc, tool=sevenzip.name))

        if is_cancelled and is_cancelled():
            if converted_iso and converted_iso.exists():
                converted_iso.unlink(missing_ok=True)
            raise ConversionCancelled(tr("err_cancelled"))

        extract_dir = self.work_dir / f"extracted_disc{idx}"
        if extract_dir.exists():
            shutil.rmtree(extract_dir)
        extract_dir.mkdir(parents=True, exist_ok=True)
        self.log(tr("log_extracting", idx=idx, tool=sevenzip.name, name=source_file.name))
        res = _run_cmd([str(sevenzip), "x", "-y", "-mmt=on", f"-o{extract_dir}", str(source_file)])
        if res.returncode != 0:
            if converted_iso and converted_iso.exists():
                converted_iso.unlink(missing_ok=True)
            raise RuntimeError(f"7z extract failed: {(res.stderr or res.stdout).strip()[:400]}")

        label = image.volume_label or f"DISC_{idx}"
        write_windows_label(extract_dir, label)
        write_windows_serial(extract_dir, idx, label)
        self.log(tr("log_extracted", idx=idx, path=extract_dir, label=label))
        return MountedDisc(
            index=idx,
            image=image,
            mount_point=extract_dir,
            slot_dir=extract_dir,
            volume_label=label,
            backend_used="extract",
            converted_iso=converted_iso,
            extracted_dir=extract_dir,
        )

    def prepare_active_slot(
        self,
        primary_disc: MountedDisc,
        *,
        merged: bool = False,
    ) -> tuple[Path, list[str]]:
        """Populate or update the persistent `slot_active` directory in-place."""
        active_dir = self.work_dir / "slot_active"
        conflicts = update_active_slot(
            active_dir,
            primary_disc,
            merged_discs=self.mounted if merged else None,
        )
        self.active_slot = active_dir
        if merged:
            self.merged_slot = active_dir
            self.merged_conflicts = conflicts
        return active_dir, conflicts

    def prepare_merged_slot(self) -> tuple[Path, list[str]]:
        if self.mounted:
            return self.prepare_active_slot(self.mounted[0], merged=True)
        merged_dir = self.work_dir / "slot_merged"
        self.merged_slot, self.merged_conflicts = build_merged_slot(self.mounted, merged_dir)
        return self.merged_slot, self.merged_conflicts

    def compat_mount_paths(self) -> list[Path]:
        """All host directories that must be exposed via STEAM_COMPAT_MOUNTS."""
        paths: list[Path] = [self.work_dir]
        for md in self.mounted:
            if md.mount_point not in paths:
                paths.append(md.mount_point)
            if md.slot_dir not in paths:
                paths.append(md.slot_dir)
        if self.active_slot and self.active_slot not in paths:
            paths.append(self.active_slot)
        if self.merged_slot and self.merged_slot not in paths:
            paths.append(self.merged_slot)
        return paths

    def cleanup(self) -> list[str]:
        """Unmount FUSE and loop mounts created by this session and remove temp workspace."""
        errors: list[str] = []
        udisksctl = self._get_udisksctl()

        for md in reversed(self.mounted):
            if md.backend_used == "fuse":
                unmount_fuse_path(md.mount_point)
                _stop_fuse_process(md.fuse_process)
                md.fuse_process = None
            if md.loop_device and udisksctl is not None:
                u = _run_cmd([str(udisksctl), "unmount", "-b", md.loop_device])
                if u.returncode != 0 and "not mounted" not in (u.stderr + u.stdout).lower():
                    errors.append(tr("err_unmount", dev=md.loop_device, err=u.stderr.strip()))
                d = _run_cmd([str(udisksctl), "loop-delete", "-b", md.loop_device])
                if d.returncode != 0:
                    errors.append(tr("err_loop_delete", dev=md.loop_device, err=d.stderr.strip()))
            if md.converted_iso and md.converted_iso.exists():
                try:
                    md.converted_iso.unlink()
                except OSError as exc:
                    errors.append(tr("err_rm_iso", err=exc))

        self.mounted.clear()
        self.active_slot = None
        self.merged_slot = None
        self.merged_conflicts.clear()
        if self.work_dir.exists():
            try:
                shutil.rmtree(self.work_dir)
            except OSError as exc:
                errors.append(tr("err_rm_work", err=exc))
        return errors
