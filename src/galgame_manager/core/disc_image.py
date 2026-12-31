"""Disc image discovery, pairing, sector inspection, label reading, and ISO conversion.

Supports:
- Standard .iso (ISO9660 / Joliet / UDF / ISO9660+UDF bridge)
- Alcohol 120% .mds + .mdf (including split .md0, .md1, ... volumes)
- .cue + .bin / .img
- Nero .nrg (including legacy 150-sector DAO pre-header)
"""

from __future__ import annotations

import os
import re
import struct
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..i18n import tr
from .models import DiscImage, SectorLayout
from .utils import decode_text_bytes, find_binary

SUPPORTED_EXTENSIONS = {
    ".iso",
    ".mdf",
    ".mds",
    ".bin",
    ".cue",
    ".img",
    ".nrg",
}
INSTALLER_EXTENSIONS = {".exe", ".msi"}
SPLIT_MDF_RE = re.compile(r"^\.md(\d+)$", re.IGNORECASE)
DISC_NUM_RE = re.compile(r"(?:disc|disk|cd|dvd|vol)[_\s\-]*(\d+)", re.IGNORECASE)
CUE_FILE_RE = re.compile(r'^\s*FILE\s+(?:"([^"]+)"|(\S+))\s+', re.IGNORECASE)

MDS_MAGIC = b"MEDIA DESCRIPTOR"
MDS_MEDIA_TYPES = {
    0x00: "CD-ROM",
    0x01: "CD-R",
    0x02: "CD-RW",
    0x10: "DVD-ROM",
    0x12: "DVD-R",
}

# (sector_size, user_data_offset_within_sector, pre_skip_bytes, mode_name)
CANDIDATE_LAYOUTS: list[tuple[int, int, int, str]] = [
    (2048, 0, 0, "ISO/2048"),
    (2352, 16, 0, "MODE1/2352"),
    (2352, 24, 0, "MODE2_FORM1/2352"),
    (2336, 8, 0, "MODE2_FORM1/2336"),
    (2448, 16, 0, "MODE1/2448+SUB"),
    (2448, 24, 0, "MODE2_FORM1/2448+SUB"),
    (2368, 16, 0, "MODE1/2368+Q"),
    (2048, 0, 150 * 2048, "NRG_DAO/2048"),
]

ProgressCallback = Callable[[int, int, str], None]
CancelCheck = Callable[[], bool]


class ConversionCancelled(RuntimeError):
    """Raised when the user cancels a long-running image conversion."""


@dataclass(slots=True)
class MdsInfo:
    version_major: int
    version_minor: int
    media_type: str
    num_sessions: int
    sector_size: int | None = None


class MultiFileReader:
    """Read-only sequential/random-access view across split image volumes."""

    def __init__(self, paths: list[Path]) -> None:
        self._handles = []
        self._sizes: list[int] = []
        try:
            for p in paths:
                fh = p.open("rb")
                self._handles.append(fh)
                self._sizes.append(p.stat().st_size)
        except BaseException:
            self.close()
            raise
        self.total_size = sum(self._sizes)
        self._offsets: list[int] = []
        acc = 0
        for sz in self._sizes:
            self._offsets.append(acc)
            acc += sz

    def __enter__(self) -> MultiFileReader:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def close(self) -> None:
        for h in self._handles:
            try:
                h.close()
            except OSError:
                pass
        self._handles.clear()

    def read_at(self, offset: int, size: int) -> bytes:
        if offset < 0 or offset >= self.total_size or size <= 0:
            return b""
        remaining = min(size, self.total_size - offset)
        chunks: list[bytes] = []
        pos = offset
        for handle, start, length in zip(self._handles, self._offsets, self._sizes):
            end = start + length
            if pos >= end:
                continue
            local_off = pos - start
            take = min(remaining, end - pos)
            handle.seek(local_off)
            data = handle.read(take)
            if not data:
                break
            chunks.append(data)
            pos += len(data)
            remaining -= len(data)
            if remaining <= 0:
                break
        return b"".join(chunks)


def _find_case_insensitive(directory: Path, filename: str) -> Path | None:
    target = filename.lower()
    direct = directory / filename
    if direct.is_file():
        return direct
    try:
        for entry in directory.iterdir():
            if entry.is_file() and entry.name.lower() == target:
                return entry
    except OSError:
        return None
    return None


def _find_split_mdf_parts(mdf_path: Path) -> list[Path]:
    stem_lower = mdf_path.stem.lower()
    parts: list[tuple[int, Path]] = []
    try:
        for entry in mdf_path.parent.iterdir():
            if not entry.is_file():
                continue
            if entry.stem.lower() != stem_lower:
                continue
            match = SPLIT_MDF_RE.match(entry.suffix)
            if match:
                parts.append((int(match.group(1)), entry))
    except OSError:
        pass
    parts.sort(key=lambda item: item[0])
    return [mdf_path, *[p for _, p in parts]]


def _parse_cue_data_file(cue_path: Path) -> Path | None:
    try:
        raw = cue_path.read_bytes()
    except OSError:
        return None
    text = decode_text_bytes(raw)
    if not text:
        return None
    for line in text.splitlines():
        match = CUE_FILE_RE.match(line)
        if match:
            ref = (match.group(1) or match.group(2)).replace("\\", "/")
            direct = cue_path.parent / ref
            if direct.is_file():
                return direct
            found = _find_case_insensitive(cue_path.parent, Path(ref).name)
            if found is not None:
                return found
    for ext in (".bin", ".img", ".iso"):
        found = _find_case_insensitive(cue_path.parent, cue_path.stem + ext)
        if found is not None:
            return found
    return None


def parse_mds(mds_path: Path) -> MdsInfo | None:
    """Safely parse an Alcohol 120% .mds header and primary data track sector size."""
    try:
        data = mds_path.read_bytes()
    except OSError:
        return None
    if len(data) < 0x58 or data[:16] != MDS_MAGIC:
        return None
    ver_major = data[16]
    ver_minor = data[17]
    media_code, num_sessions = struct.unpack_from("<HH", data, 0x12)
    media_type = MDS_MEDIA_TYPES.get(media_code, f"0x{media_code:02X}")

    # Header v1.x stores sessions_blocks_offset at 0x50.
    (sessions_offset,) = struct.unpack_from("<I", data, 0x50)
    sector_size: int | None = None
    valid_sizes = {2048, 2324, 2336, 2352, 2368, 2448}

    if 0x58 <= sessions_offset <= len(data) - 0x18 and num_sessions > 0:
        for s_idx in range(min(num_sessions, 16)):
            s_off = sessions_offset + s_idx * 0x18
            if s_off + 0x18 > len(data):
                break
            num_all_blocks, num_nontrack = struct.unpack_from("<BB", data, s_off + 0x0A)
            (track_blocks_offset,) = struct.unpack_from("<I", data, s_off + 0x14)
            start_idx = min(num_nontrack, num_all_blocks)
            for t_idx in range(start_idx, min(num_all_blocks, 99)):
                t_off = track_blocks_offset + t_idx * 0x50
                if t_off + 0x14 > len(data):
                    break
                (cand_size,) = struct.unpack_from("<H", data, t_off + 0x10)
                if cand_size in valid_sizes:
                    sector_size = cand_size
                    break
            if sector_size is not None:
                break

    return MdsInfo(
        version_major=ver_major,
        version_minor=ver_minor,
        media_type=media_type,
        num_sessions=num_sessions,
        sector_size=sector_size,
    )


def _read_logical_sector(
    reader: MultiFileReader,
    lba: int,
    sector_size: int,
    data_offset: int,
    pre_skip: int = 0,
) -> bytes:
    pos = pre_skip + lba * sector_size + data_offset
    return reader.read_at(pos, 2048)


def _detect_filesystem(reader: MultiFileReader, sector_size: int, data_offset: int, pre_skip: int) -> str | None:
    has_iso = False
    has_udf = False
    for lba in range(16, 26):
        sec = _read_logical_sector(reader, lba, sector_size, data_offset, pre_skip)
        if len(sec) < 8:
            break
        ident = sec[1:6]
        if ident == b"CD001":
            has_iso = True
        elif ident in (b"BEA01", b"NSR02", b"NSR03", b"TEA01"):
            has_udf = True
    if has_iso and has_udf:
        return "ISO9660+UDF"
    if has_udf:
        return "UDF"
    if has_iso:
        return "ISO9660"
    return None


def _decode_udf_dstring(raw: bytes) -> str:
    if len(raw) < 2:
        return ""
    length = raw[-1]
    if length <= 1 or length > len(raw) - 1:
        return ""
    comp_id = raw[0]
    payload = raw[1:length]
    if comp_id == 8:
        return payload.decode("latin-1", errors="ignore").strip("\x00 ").strip()
    if comp_id == 16:
        return payload.decode("utf-16-be", errors="ignore").strip("\x00 ").strip()
    return ""


def _udf_tag_checksum_ok(sec: bytes) -> bool:
    if len(sec) < 16:
        return False
    # Allow minimal descriptors that leave version/checksum/CRC/location zeroed.
    if sec[2:16] == b"\x00" * 14:
        return True
    return (sum(sec[0:4]) + sum(sec[5:16])) & 0xFF == sec[4]


def _scan_iso_descriptors(
    reader: MultiFileReader,
    layout: SectorLayout,
) -> tuple[bytes | None, bytes | None]:
    """Return `(pvd_sector, joliet_svd_sector)` from LBAs 16..25."""
    pvd: bytes | None = None
    joliet: bytes | None = None
    for lba in range(16, 26):
        sec = _read_logical_sector(reader, lba, layout.sector_size, layout.data_offset, layout.pre_skip)
        if len(sec) < 190 or sec[1:6] != b"CD001":
            continue
        vd_type = sec[0]
        if vd_type == 1 and pvd is None:
            pvd = sec
        elif vd_type == 2 and joliet is None and sec[88:91] in (b"%/@", b"%/C", b"%/E"):
            joliet = sec
        elif vd_type == 255:
            break
    return pvd, joliet


def _read_udf_label(reader: MultiFileReader, layout: SectorLayout) -> str:
    usable = max(0, reader.total_size - layout.pre_skip)
    total_sectors = usable // layout.sector_size if layout.sector_size > 0 else 0
    avdp_lbas = [256]
    if total_sectors > 1:
        avdp_lbas.append(total_sectors - 1)
    if total_sectors > 257:
        avdp_lbas.append(total_sectors - 257)

    extent_len = 0
    extent_loc = 0
    for avdp_lba in avdp_lbas:
        avdp = _read_logical_sector(
            reader, avdp_lba, layout.sector_size, layout.data_offset, layout.pre_skip
        )
        if len(avdp) < 32 or not _udf_tag_checksum_ok(avdp):
            continue
        (tag_id,) = struct.unpack_from("<H", avdp, 0)
        if tag_id != 2:  # Anchor Volume Descriptor Pointer
            continue
        main_len, main_loc = struct.unpack_from("<II", avdp, 16)
        if main_len >= 2048 and main_loc > 0:
            extent_len, extent_loc = main_len, main_loc
            break
        res_len, res_loc = struct.unpack_from("<II", avdp, 24)
        if res_len >= 2048 and res_loc > 0:
            extent_len, extent_loc = res_len, res_loc
            break
    if extent_len < 2048 or extent_loc <= 0:
        return ""

    pvd_label = ""
    lvd_label = ""
    max_sectors = min(max(extent_len // 2048, 0), 64)
    for i in range(max_sectors):
        sec = _read_logical_sector(
            reader, extent_loc + i, layout.sector_size, layout.data_offset, layout.pre_skip
        )
        if len(sec) < 56 or not _udf_tag_checksum_ok(sec):
            break
        (t_id,) = struct.unpack_from("<H", sec, 0)
        if t_id == 1 and not pvd_label:  # Primary Volume Descriptor
            pvd_label = _decode_udf_dstring(sec[24:56])
        elif t_id == 6 and not lvd_label and len(sec) >= 212:  # Logical Volume Descriptor
            lvd_label = _decode_udf_dstring(sec[84:212])
        elif t_id == 8:  # Terminating Descriptor
            break
    return lvd_label or pvd_label


def _read_iso_label(reader: MultiFileReader, layout: SectorLayout) -> str:
    pvd, joliet = _scan_iso_descriptors(reader, layout)
    if joliet is not None:
        label = joliet[40:72].decode("utf-16-be", errors="ignore").strip("\x00 ").strip()
        if label:
            return label
    if pvd is not None:
        raw = pvd[40:72].rstrip(b" \x00")
        for enc in ("ascii", "cp932", "latin-1"):
            try:
                return raw.decode(enc).strip()
            except UnicodeDecodeError:
                continue
    return ""


def inspect_disc_image(
    data_files: list[Path],
    descriptor_path: Path | None = None,
) -> DiscImage:
    """Inspect sector layout, filesystem, and volume label of a logical disc."""
    if not data_files:
        raise ValueError("data_files must not be empty")
    resolved_data = [p.resolve() for p in data_files]
    primary = resolved_data[0]
    notes: list[str] = []
    mds_info: MdsInfo | None = None
    if descriptor_path is not None and descriptor_path.suffix.lower() == ".mds":
        mds_info = parse_mds(descriptor_path)
        if mds_info is None:
            notes.append(tr("note_mds_fallback"))
        else:
            sec_str = f", {mds_info.sector_size}B" if mds_info.sector_size else ""
            notes.append(
                tr("note_mds_info", maj=mds_info.version_major, min=mds_info.version_minor, media=mds_info.media_type, sec=sec_str)
            )

    total_size = 0
    for p in resolved_data:
        try:
            total_size += p.stat().st_size
        except OSError:
            pass

    layout: SectorLayout | None = None
    volume_label = ""

    # Prioritize candidate matching MDS sector size when present.
    candidates = list(CANDIDATE_LAYOUTS)
    if mds_info and mds_info.sector_size:
        candidates.sort(key=lambda item: (0 if item[0] == mds_info.sector_size else 1))

    try:
        with MultiFileReader(resolved_data) as reader:
            for sec_size, data_off, pre_skip, mode_name in candidates:
                fs = _detect_filesystem(reader, sec_size, data_off, pre_skip)
                if fs is not None:
                    layout = SectorLayout(
                        sector_size=sec_size,
                        data_offset=data_off,
                        mode_name=mode_name,
                        filesystem=fs,
                        pre_skip=pre_skip,
                        mds_media_type=mds_info.media_type if mds_info else None,
                        mds_sector_size=mds_info.sector_size if mds_info else None,
                    )
                    break

            if layout is None:
                fallback_sec = (mds_info.sector_size if mds_info and mds_info.sector_size else 2048)
                layout = SectorLayout(
                    sector_size=fallback_sec,
                    data_offset=16 if fallback_sec in (2352, 2368, 2448) else 0,
                    mode_name=f"UNKNOWN/{fallback_sec}",
                    filesystem="UNKNOWN",
                    mds_media_type=mds_info.media_type if mds_info else None,
                    mds_sector_size=mds_info.sector_size if mds_info else None,
                )
                notes.append(tr("note_unknown_fs"))
            else:
                if "UDF" in layout.filesystem:
                    volume_label = _read_udf_label(reader, layout)
                if not volume_label and "ISO9660" in layout.filesystem:
                    volume_label = _read_iso_label(reader, layout)
    except OSError as exc:
        notes.append(tr("note_read_fail", err=exc))

    if len(resolved_data) > 1:
        notes.append(tr("note_split", count=len(resolved_data)))
    elif layout and layout.is_standard_iso and layout.filesystem != "UNKNOWN":
        notes.append(tr("note_direct"))
    elif layout and layout.filesystem != "UNKNOWN":
        notes.append(tr("note_raw_sector", mode=layout.mode_name))

    return DiscImage(
        primary_path=primary,
        data_files=resolved_data,
        descriptor_path=descriptor_path.resolve() if descriptor_path else None,
        display_name=primary.name,
        volume_label=volume_label,
        total_size=total_size,
        layout=layout,
        notes=notes,
    )


def _dir_has_installer_entry(directory: Path) -> bool:
    """Return True if `directory` directly contains an `.exe`/`.msi` or `autorun.inf`."""
    try:
        for child in directory.iterdir():
            if child.name.startswith(".") or not child.is_file():
                continue
            if child.name.lower() == "autorun.inf" or child.suffix.lower() in INSTALLER_EXTENSIONS:
                return True
    except OSError:
        return False
    return False


def _find_installer_root_dir(folder: Path, max_depth: int = 2) -> Path | None:
    """Locate the installer root inside a local folder, unwrapping single-child wrapper dirs."""
    cur = folder
    for _ in range(max_depth + 1):
        if _dir_has_installer_entry(cur):
            return cur
        try:
            subdirs = sorted(
                (c for c in cur.iterdir() if c.is_dir() and not c.name.startswith(".")),
                key=lambda c: c.name.lower(),
            )
        except OSError:
            return None
        if len(subdirs) == 1:
            cur = subdirs[0]
            continue
        if 1 < len(subdirs) <= 4:
            matching = [sub for sub in subdirs if _dir_has_installer_entry(sub)]
            if len(matching) == 1:
                return matching[0]
        return None
    return None


def _compute_dir_size(root: Path) -> int:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        dp = Path(dirpath)
        for fname in filenames:
            try:
                total += (dp / fname).stat().st_size
            except OSError:
                continue
    return total


def inspect_installer_dir(root_dir: Path, *, preferred_installer: str = "") -> DiscImage:
    """Build a `DiscImage` descriptor representing a local non-image EXE/MSI installer folder."""
    resolved = root_dir.expanduser().resolve()
    display = f"{resolved.name} ({preferred_installer})" if preferred_installer else resolved.name
    layout = SectorLayout(
        sector_size=2048,
        data_offset=0,
        mode_name="DIR",
        filesystem="LOCAL",
    )
    return DiscImage(
        primary_path=resolved,
        data_files=[resolved],
        descriptor_path=None,
        display_name=display,
        volume_label=resolved.name,
        total_size=_compute_dir_size(resolved),
        layout=layout,
        notes=[tr("note_exe_dir", path=resolved)],
        is_local_dir=True,
        preferred_installer=preferred_installer,
    )


def disc_sort_key(path: Path) -> tuple[int, tuple[tuple[int, int | str], ...]]:
    natural = tuple(
        (0, int(tok)) if tok.isdigit() else (1, tok.lower())
        for tok in re.split(r"(\d+)", path.name)
    )
    match = DISC_NUM_RE.search(path.name)
    if match:
        return (int(match.group(1)), natural)
    return (9999, natural)


def normalize_disc_inputs(paths: list[Path], auto_sort: bool = True) -> list[DiscImage]:
    """Expand directories, pair .mds/.mdf and .cue/.bin, gather .md0 splits, and accept EXE folders."""
    expanded: list[Path] = []
    local_dirs: dict[Path, str] = {}
    local_dir_order: list[Path] = []

    def register_local_dir(root_dir: Path, preferred: str = "") -> None:
        key = root_dir.resolve()
        if key not in local_dirs:
            local_dirs[key] = preferred
            local_dir_order.append(key)
        elif preferred and not local_dirs[key]:
            local_dirs[key] = preferred

    for raw in paths:
        p = Path(raw).expanduser()
        if p.is_dir():
            try:
                children = sorted(p.iterdir(), key=lambda c: c.name.lower())
            except OSError:
                continue
            found_images = [
                child
                for child in children
                if child.is_file()
                and (child.suffix.lower() in SUPPORTED_EXTENSIONS or SPLIT_MDF_RE.match(child.suffix))
            ]
            if found_images:
                expanded.extend(found_images)
            else:
                inst_root = _find_installer_root_dir(p)
                if inst_root is not None:
                    register_local_dir(inst_root)
        elif p.is_file():
            if p.suffix.lower() in INSTALLER_EXTENSIONS:
                register_local_dir(p.parent, preferred=p.name)
            else:
                expanded.append(p)

    # Map canonical primary data file -> (data_files, descriptor_path)
    grouped: dict[Path, tuple[list[Path], Path | None]] = {}
    order: list[Path] = []

    def register(data_files: list[Path], descriptor: Path | None) -> None:
        key = data_files[0].resolve()
        if key not in grouped:
            grouped[key] = (data_files, descriptor)
            order.append(key)
        else:
            existing_data, existing_desc = grouped[key]
            if descriptor is not None and existing_desc is None:
                grouped[key] = (existing_data, descriptor)

    for p in expanded:
        ext = p.suffix.lower()
        if ext == ".mds":
            mdf = _find_case_insensitive(p.parent, p.stem + ".mdf")
            if mdf is not None:
                register(_find_split_mdf_parts(mdf), p)
            else:
                # Try .iso sibling if someone renamed it
                iso = _find_case_insensitive(p.parent, p.stem + ".iso")
                if iso is not None:
                    register([iso], p)
                else:
                    raise FileNotFoundError(tr("err_missing_mdf", name=p.name))
        elif ext == ".mdf":
            mds = _find_case_insensitive(p.parent, p.stem + ".mds")
            register(_find_split_mdf_parts(p), mds)
        elif SPLIT_MDF_RE.match(ext):
            mdf = _find_case_insensitive(p.parent, p.stem + ".mdf")
            if mdf is not None:
                mds = _find_case_insensitive(p.parent, p.stem + ".mds")
                register(_find_split_mdf_parts(mdf), mds)
        elif ext == ".cue":
            data_file = _parse_cue_data_file(p)
            if data_file is not None:
                register([data_file], p)
            else:
                raise FileNotFoundError(tr("err_missing_bin", name=p.name))
        elif ext in (".bin", ".img"):
            cue = _find_case_insensitive(p.parent, p.stem + ".cue")
            register([p], cue)
        elif ext in (".iso", ".nrg"):
            register([p], None)

    if auto_sort and len(order) > 1:
        order.sort(key=disc_sort_key)
    if auto_sort and len(local_dir_order) > 1:
        local_dir_order.sort(key=disc_sort_key)

    result = [inspect_disc_image(*grouped[key]) for key in order]
    result.extend(
        inspect_installer_dir(dir_key, preferred_installer=local_dirs[dir_key])
        for dir_key in local_dir_order
    )
    return result


def convert_to_iso(
    image: DiscImage,
    output_iso: Path,
    *,
    progress: ProgressCallback | None = None,
    is_cancelled: CancelCheck | None = None,
    extra_bin_dirs: list[Path] | None = None,
) -> Path:
    """Convert a split or non-2048-sector disc image to a standard 2048-byte ISO.

    Uses pure-Python streaming when the sector layout is recognized (handles
    >4GB DVDs, 2352/2448 raw tracks, and .mdf+.md0 splits with exact progress).
    Falls back to external `iat` when the layout is unknown.
    """
    output_iso.parent.mkdir(parents=True, exist_ok=True)
    if image.can_direct_mount:
        return image.primary_path

    layout = image.layout
    if layout is not None and layout.filesystem != "UNKNOWN":
        return _stream_convert_to_iso(
            image.data_files,
            output_iso,
            sector_size=layout.sector_size,
            data_offset=layout.data_offset,
            pre_skip=layout.pre_skip,
            progress=progress,
            is_cancelled=is_cancelled,
            label=image.display_name,
        )

    iat_bin = find_binary("iat", extra_bin_dirs)
    if iat_bin is not None and not image.is_split:
        tmp_iat = output_iso.with_suffix(output_iso.suffix + ".part")
        # Try `--iso` first, then legacy `-i <in> -o <out>` syntax for older iat versions.
        iat_cmds = (
            [str(iat_bin), "--iso", "-i", str(image.primary_path), "-o", str(tmp_iat)],
            [str(iat_bin), "-i", str(image.primary_path), "-o", str(tmp_iat)],
        )
        try:
            for cmd in iat_cmds:
                if is_cancelled and is_cancelled():
                    raise ConversionCancelled(tr("err_cancelled"))
                tmp_iat.unlink(missing_ok=True)
                if progress:
                    progress(0, image.total_size, tr("prog_iat", name=image.display_name))
                res = subprocess.run(cmd, capture_output=True, text=True)
                if res.returncode == 0 and tmp_iat.is_file() and tmp_iat.stat().st_size > 0:
                    os.replace(tmp_iat, output_iso)
                    if progress:
                        progress(image.total_size, image.total_size, tr("prog_converted", name=image.display_name))
                    return output_iso
        finally:
            tmp_iat.unlink(missing_ok=True)

    raise RuntimeError(tr("err_convert_unknown", name=image.display_name))


def _stream_convert_to_iso(
    data_files: list[Path],
    output_iso: Path,
    *,
    sector_size: int,
    data_offset: int,
    pre_skip: int,
    progress: ProgressCallback | None,
    is_cancelled: CancelCheck | None,
    label: str,
) -> Path:
    total_bytes = sum(p.stat().st_size for p in data_files)
    usable_bytes = max(total_bytes - pre_skip, 0)
    sectors_per_batch = 8192  # ~19 MB per read/write iteration
    bytes_done = 0
    last_emit = 0.0
    tmp_out = output_iso.with_suffix(output_iso.suffix + ".part")

    try:
        with MultiFileReader(data_files) as reader, tmp_out.open("wb") as out_f:
            if sector_size == 2048 and data_offset == 0:
                chunk_size = 16 * 1024 * 1024
                pos = pre_skip
                while pos < total_bytes:
                    if is_cancelled and is_cancelled():
                        raise ConversionCancelled(tr("err_cancelled"))
                    buf = reader.read_at(pos, chunk_size)
                    if not buf:
                        break
                    out_f.write(buf)
                    pos += len(buf)
                    bytes_done += len(buf)
                    if progress:
                        now = time.monotonic()
                        if now - last_emit >= 0.15:
                            last_emit = now
                            progress(bytes_done, usable_bytes, tr("prog_merging", name=label))
            else:
                batch_raw_size = sector_size * sectors_per_batch
                pos = pre_skip
                while pos < total_bytes:
                    if is_cancelled and is_cancelled():
                        raise ConversionCancelled(tr("err_cancelled"))
                    raw = reader.read_at(pos, batch_raw_size)
                    if not raw:
                        break
                    full_sectors = len(raw) // sector_size
                    if full_sectors == 0:
                        break
                    mv = memoryview(raw)
                    out_buf = bytearray(full_sectors * 2048)
                    for i in range(full_sectors):
                        s = i * sector_size + data_offset
                        d = i * 2048
                        out_buf[d : d + 2048] = mv[s : s + 2048]
                    out_f.write(out_buf)
                    consumed = full_sectors * sector_size
                    pos += consumed
                    bytes_done += consumed
                    if progress:
                        now = time.monotonic()
                        if now - last_emit >= 0.15:
                            last_emit = now
                            progress(bytes_done, usable_bytes, tr("prog_converting", name=label))
        os.replace(tmp_out, output_iso)
    except BaseException:
        try:
            if tmp_out.exists():
                tmp_out.unlink()
        except OSError:
            pass
        raise

    if progress:
        progress(usable_bytes, usable_bytes, tr("prog_converted", name=label))
    return output_iso

