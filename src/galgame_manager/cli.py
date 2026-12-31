"""Zero-dependency command-line interface for Galgame_Manager (works offline on stock SteamOS Python)."""

from __future__ import annotations

import argparse
import re
import select
import sys
import tempfile
import threading
import time
from pathlib import Path

from .config import __version__, data_dir, default_prefixes_dir
from .core.disc_image import DISC_NUM_RE, normalize_disc_inputs
from .core.library import GameLibrary, safe_folder_name, slugify_game_name
from .core.models import InstallConfig, MountBackend, MountMode, ProtonTool, RunnerBackend
from .core.prefix import normalize_reg_file, unix_path_to_windows_z
from .core.proton import ProtonRunner, discover_proton_tools
from .core.session import InstallSession
from .core.steam import discover_steam_user_ids, is_steam_running
from .core.utils import format_bytes
from .i18n import set_language


def _select_proton(tools: list[ProtonTool], query: str | None) -> ProtonTool | None:
    if not tools:
        return None
    if not query:
        return tools[0]
    low = query.lower()
    matched = [
        t for t in tools
        if low in t.display_name.lower() or low == t.compat_name.lower()
    ]
    return matched[0] if matched else None


def _cmd_inspect(args: argparse.Namespace) -> int:
    discs = normalize_disc_inputs([Path(p) for p in args.files], auto_sort=not args.no_sort)
    if not discs:
        print("No supported disc images found.", file=sys.stderr)
        return 1
    for i, d in enumerate(discs, start=1):
        fs = d.layout.filesystem if d.layout else "UNKNOWN"
        mode = d.layout.mode_name if d.layout else "?"
        direct = "local folder" if d.is_local_dir else ("direct mount" if d.can_direct_mount else "convert/extract required")
        prefix = f"[EXE {i}]" if d.is_local_dir else f"[Disc {i}]"
        print(f"{prefix} {d.display_name}")
        if d.descriptor_path:
            print(f"  Descriptor: {d.descriptor_path.name}")
        if d.is_split:
            print(f"  Split parts: {', '.join(p.name for p in d.data_files)}")
        print(f"  Format/sector: {d.format_tag} | {fs} ({mode}) | {direct}")
        print(f"  Label/size: {d.volume_label or '(none)'} | {format_bytes(d.total_size)}")
        for note in d.notes:
            print(f"  Note: {note}")
    return 0


def _cmd_protons(_args: argparse.Namespace) -> int:
    tools = discover_proton_tools()
    if not tools:
        print("No Proton installations found.")
        return 1
    for i, t in enumerate(tools):
        kind = "custom" if t.is_custom else "official"
        print(f"[{i}] {t.display_name}  (compat={t.compat_name}, {kind}, runtime={t.required_runtime_appid or '-'})")
        print(f"    {t.root_dir}")
    return 0


def _cmd_list(_args: argparse.Namespace) -> int:
    tools = discover_proton_tools()
    default_proton = tools[0].compat_name if tools else ""
    lib = GameLibrary()
    lib.discover_installed_games(default_proton=default_proton)
    games = lib.list_games()
    if not games:
        print("No installed games found.")
        return 0
    for g in games:
        print(f"- {g.name} (id={g.game_id}, appid={g.steam_appid or '-'}, proton={g.proton_compat_name or 'auto'})")
        if g.game_dir:
            print(f"  dir: {g.game_dir}")
        print(f"  exe: {g.exe_path}")
        print(f"  prefix: {g.compat_dir}")
    return 0


def _cmd_import_reg(args: argparse.Namespace) -> int:
    tools = discover_proton_tools()
    if not tools:
        print("No Proton installations found.", file=sys.stderr)
        return 1
    proton = _select_proton(tools, args.proton)
    if proton is None:
        print(f"No matching Proton found: {args.proton}", file=sys.stderr)
        return 1
    with tempfile.TemporaryDirectory(prefix="galgame_cli_reg_") as td:
        tmp_reg = Path(td) / "import.reg"
        normalize_reg_file(Path(args.reg_file), tmp_reg)
        win_reg = unix_path_to_windows_z(tmp_reg)
        runner = ProtonRunner(extra_bin_dirs=[data_dir() / "bin"], log=print)
        res = runner.run_sync(
            proton,
            Path(args.compat_dir),
            ["regedit.exe", "/S", win_reg],
            mounts=[tmp_reg.parent],
            installer_mode=True,
        )
        print(f"regedit exit code: {res.returncode}")
        return res.returncode


def _cmd_install(args: argparse.Namespace) -> int:
    discs = normalize_disc_inputs([Path(p) for p in args.files], auto_sort=not args.no_sort)
    if not discs:
        print("No supported disc images found.", file=sys.stderr)
        return 1

    tools = discover_proton_tools()
    if not tools:
        print("No Proton installations found. Install Proton or GE-Proton in Steam first.", file=sys.stderr)
        return 1
    proton = _select_proton(tools, args.proton)
    if proton is None:
        print(f"No matching Proton found: {args.proton}", file=sys.stderr)
        return 1

    game_name = args.name
    if not game_name:
        raw_base = discs[0].primary_path.name if discs[0].is_local_dir else discs[0].primary_path.stem
        cleaned = DISC_NUM_RE.sub("", raw_base)
        cleaned = re.sub(r"[_\-\.\s]+", " ", cleaned).strip()
        game_name = cleaned or discs[0].volume_label or raw_base
    slug = slugify_game_name(game_name)
    save_dir = (
        Path(args.prefix).expanduser()
        if args.prefix
        else (default_prefixes_dir() / safe_folder_name(game_name))
    )

    cfg = InstallConfig(
        game_name=game_name,
        slug=slug,
        discs=discs,
        save_dir=save_dir,
        proton=proton,
        mount_mode=MountMode(args.mode),
        mount_backend=MountBackend(args.backend),
        runner_backend=RunnerBackend(args.runner),
        installer_dpi=args.dpi,
        japanese_locale=not args.no_jp_locale,
        steam_japanese_locale=args.steam_jp_locale,
        install_jp_fonts=not args.no_jp_fonts,
        use_wined3d=args.wined3d,
        keep_converted_iso=args.keep_iso,
        keep_disc_on_launch=args.keep_disc,
        winetricks_verbs=args.winetricks or [],
        installer_override=args.installer,
    )

    last_pct = -1

    def on_progress(done: int, total: int, msg: str) -> None:
        nonlocal last_pct
        if total > 0:
            pct = int(done * 100 / total)
            if pct != last_pct and (pct % 5 == 0 or pct == 100):
                last_pct = pct
                print(f"[{pct:3d}%] {msg}", flush=True)

    session = InstallSession(cfg, log=lambda m: print(m, flush=True))
    try:
        candidates = session.prepare(progress=on_progress)
        chosen_rel = args.installer
        if not chosen_rel and len(candidates) > 1 and sys.stdin.isatty():
            print("\nMultiple installer candidates detected:")
            for idx, c in enumerate(candidates):
                print(f"  [{idx}] {c.windows_path} ({c.source})")
            try:
                raw = input("Enter index [default 0]: ").strip()
            except EOFError:
                raw = ""
            pick = int(raw) if raw.isdigit() and int(raw) < len(candidates) else 0
            chosen_rel = candidates[pick].relative_path
        elif not chosen_rel and not candidates:
            if not sys.stdin.isatty():
                print("No installer detected automatically; specify --installer <path>.", file=sys.stderr)
                return 1
            try:
                chosen_rel = input("No installer detected; enter relative path inside Disc 1 (e.g. setup.exe): ").strip()
            except EOFError:
                return 1
            if not chosen_rel:
                return 1

        proc = session.launch_installer(chosen_rel)

        def drain() -> None:
            if proc.stdout is not None:
                try:
                    for line in proc.stdout:
                        if args.verbose:
                            print(line, end="", flush=True)
                except (ValueError, OSError):
                    pass
                finally:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass

        t = threading.Thread(target=drain, daemon=True)
        t.start()

        if session.effective_mount_mode in (MountMode.HOT_SWAP, MountMode.MERGED) and len(session.mounted_discs) > 1:
            print(
                f"\n=== Installing ({len(session.mounted_discs)} discs) ===\n"
                "When prompted to swap discs, type the disc number (1/2/...) and press Enter to switch D:;\n"
                "type 'w' to open winecfg, or 'q' to force-stop.\n",
                flush=True,
            )

        stdin_open = sys.stdin.isatty()
        while proc.poll() is None:
            if stdin_open:
                ready, _, _ = select.select([sys.stdin], [], [], 0.4)
                if ready:
                    raw_line = sys.stdin.readline()
                    if not raw_line:
                        stdin_open = False
                        continue
                    cmd = raw_line.strip().lower()
                    if cmd.isdigit():
                        idx = int(cmd)
                        try:
                            session.swap_disc(idx)
                        except ValueError as exc:
                            print(exc)
                    elif cmd == "w":
                        wproc = session.launch_winecfg()

                        def _reap_winecfg(p=wproc) -> None:
                            if p.stdout is not None:
                                try:
                                    for _ in p.stdout:
                                        pass
                                except (ValueError, OSError):
                                    pass
                                finally:
                                    try:
                                        p.stdout.close()
                                    except OSError:
                                        pass
                            try:
                                p.wait()
                            except OSError:
                                pass

                        threading.Thread(target=_reap_winecfg, daemon=True).start()
                    elif cmd == "q":
                        session.terminate_installer()
                        break
            else:
                time.sleep(0.4)

        t.join(timeout=2)
        print(f"\nInstaller exited (return code: {proc.returncode})")

        exe_candidates, reg_count = session.scan_installed_executables()
        if reg_count > 0:
            print(f"Detected new/modified registry entries: {reg_count}")

        selected_exe: Path | None = None
        if exe_candidates and sys.stdin.isatty():
            print("\nDetected candidate executables:")
            for idx, c in enumerate(exe_candidates[:15]):
                tag = "Shortcut" if c.source == "shortcut" else "New Exe"
                print(f"  [{idx}] [{tag}] {c.display_name} -> {c.exe_path}")
            try:
                raw = input("Enter index or full path to .exe (press Enter to skip): ").strip()
            except EOFError:
                raw = ""
            if raw.isdigit() and int(raw) < len(exe_candidates):
                selected_exe = exe_candidates[int(raw)].exe_path
            elif raw:
                p = Path(raw).expanduser()
                if p.is_file():
                    selected_exe = p
        elif exe_candidates:
            selected_exe = exe_candidates[0].exe_path

        if selected_exe is not None:
            add_steam = not args.no_steam and bool(discover_steam_user_ids())
            rec = session.finalize_steam_and_library(selected_exe, add_to_steam=add_steam)
            print(f"Registered: {rec.name} (AppID={rec.steam_appid or 'not added'})")
            if add_steam and is_steam_running():
                print(
                    "Note: Steam was not restarted automatically. Restart Steam or return to Gaming Mode "
                    "to see the shortcut; if Steam overwrites shortcuts.vdf, exit Steam before adding."
                )
        return 0
    finally:
        session.cleanup()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="galgame_manager",
        description=f"Galgame_Manager {__version__} - SteamOS & Linux visual novel manager and installer",
    )
    parser.add_argument("--version", action="version", version=f"Galgame_Manager {__version__}")
    sub = parser.add_subparsers(dest="command")

    p_ins = sub.add_parser("inspect", help="Inspect disc image format, pairing, sector layout, and volume label")
    p_ins.add_argument("files", nargs="+", help="Disc image file or directory paths")
    p_ins.add_argument("--no-sort", action="store_true", help="Keep original input order without disc-number sorting")
    p_ins.set_defaults(func=_cmd_inspect)

    p_pr = sub.add_parser("protons", help="List discovered Proton / GE-Proton installations")
    p_pr.set_defaults(func=_cmd_protons)

    p_ls = sub.add_parser("list", help="List installed games")
    p_ls.set_defaults(func=_cmd_list)

    p_reg = sub.add_parser("import-reg", help="Convert encoding and import a .reg file into a prefix")
    p_reg.add_argument("compat_dir", help="Target compatdata directory (STEAM_COMPAT_DATA_PATH)")
    p_reg.add_argument("reg_file", help="Path to the .reg file")
    p_reg.add_argument("--proton", help="Proton name filter")
    p_reg.set_defaults(func=_cmd_import_reg)

    p_run = sub.add_parser("install", help="Mount disc image(s) and launch interactive installation")
    p_run.add_argument("files", nargs="+", help="Disc image files or directories (supports multiple discs)")
    p_run.add_argument("--name", help="Game display name")
    p_run.add_argument("--prefix", help="Custom game save folder (default ~/Documents/Galgame/<name>)")
    p_run.add_argument("--dpi", type=int, default=None, help="Installer window DPI scaling (e.g. 192 / 288)")
    p_run.add_argument("--proton", help="Proton name filter (defaults to GE-Proton first)")
    p_run.add_argument("--mode", choices=[m.value for m in MountMode], default=MountMode.HOT_SWAP.value)
    p_run.add_argument("--backend", choices=[b.value for b in MountBackend], default=MountBackend.AUTO.value)
    p_run.add_argument("--runner", choices=[r.value for r in RunnerBackend], default=RunnerBackend.AUTO.value)
    p_run.add_argument("--installer", help="Relative path to installer inside Disc 1 (e.g. setup.exe)")
    p_run.add_argument("--no-sort", action="store_true", help="Disable automatic disc-number sorting")
    p_run.add_argument("--no-jp-locale", action="store_true", help="Disable Japanese locale during installation")
    p_run.add_argument("--steam-jp-locale", action="store_true", help="Add HOST_LC_ALL/LANG=ja_JP.UTF-8 to Steam Launch Options")
    p_run.add_argument("--no-jp-fonts", action="store_true", help="Skip Japanese font substitution")
    p_run.add_argument("--wined3d", action="store_true", help="Enable PROTON_USE_WINED3D=1")
    p_run.add_argument("--keep-iso", action="store_true", help="Keep converted .iso for non-standard images")
    p_run.add_argument("--keep-disc", action="store_true", help="Remount Disc 1 automatically on game launch")
    p_run.add_argument("--winetricks", nargs="*", help="Winetricks verbs to apply before launching the installer")
    p_run.add_argument("--no-steam", action="store_true", help="Skip adding a Non-Steam shortcut to Steam")
    p_run.add_argument("-v", "--verbose", action="store_true", help="Print full Proton output")
    p_run.set_defaults(func=_cmd_install)

    return parser


def run_cli(argv: list[str]) -> int:
    set_language("en", persist=False)
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "func"):
        parser.print_help()
        return 0
    return int(args.func(args))
