"""End-to-end dual-disc installation test using mock udisksctl and mock Proton."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path

from galgame_manager.core.disc_image import normalize_disc_inputs
from galgame_manager.core.library import GameLibrary
from galgame_manager.core.models import (
    DiscImage,
    InstallConfig,
    MountBackend,
    MountMode,
    ProtonTool,
    RunnerBackend,
)
from galgame_manager.core.proton import (
    ProtonRunner,
    discover_proton_tools,
    ensure_cabextract_shim,
    find_steam_linux_runtime,
    list_steam_linux_runtimes,
)
from galgame_manager.core.session import (
    InstallSession,
    clone_prefix_from_template,
    import_existing_game,
    scan_game_folder_executables,
)
from galgame_manager.core.steam import loads_binary_vdf
from tests.test_disc_image import make_iso_sector, make_mds, wrap_sectors
from tests.test_prefix_and_lnk import build_synthetic_lnk


def _make_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class SessionEndToEndTests(unittest.TestCase):
    def test_dual_disc_hot_swap_full_flow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_xdg_data = os.environ.get("XDG_DATA_HOME")
            old_xdg_cache = os.environ.get("XDG_CACHE_HOME")
            os.environ["XDG_DATA_HOME"] = str(root / "xdg_data")
            os.environ["XDG_CACHE_HOME"] = str(root / "xdg_cache")
            try:
                self._run_dual_disc_scenario(root)
            finally:
                if old_xdg_data is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_xdg_data
                if old_xdg_cache is None:
                    os.environ.pop("XDG_CACHE_HOME", None)
                else:
                    os.environ["XDG_CACHE_HOME"] = old_xdg_cache

    def _run_dual_disc_scenario(self, root: Path) -> None:
        # 1. Create fake Disc 1 (2048 MDF+MDS, direct mount) & Disc 2 (2352 MDF+MDS, converted)
        img_dir = root / "images"
        img_dir.mkdir()
        d1_mdf = img_dir / "WA2_Disc1.mdf"
        d1_mds = img_dir / "WA2_Disc1.mds"
        d1_mdf.write_bytes(wrap_sectors({16: make_iso_sector(1, b"CD001", "WA2_D1")}, 20, 2048, 0))
        d1_mds.write_bytes(make_mds(0x10, 2048))

        d2_mdf = img_dir / "WA2_Disc2.mdf"
        d2_mds = img_dir / "WA2_Disc2.mds"
        d2_mdf.write_bytes(wrap_sectors({16: make_iso_sector(1, b"CD001", "WA2_D2")}, 20, 2352, 16))
        d2_mds.write_bytes(make_mds(0x00, 2352))

        # 2. Create mock read-only mounted disc directories returned by mock udisksctl
        mnt1 = root / "mock_mounts" / "WA2_D1"
        mnt2 = root / "mock_mounts" / "WA2_D2"
        mnt1.mkdir(parents=True)
        mnt2.mkdir(parents=True)
        (mnt1 / "autorun.inf").write_text("[autorun]\nopen=setup.exe\n", encoding="utf-8")
        (mnt1 / "setup.exe").write_bytes(b"MZ")
        (mnt1 / "data1.cab").write_bytes(b"DISC1_PAYLOAD")
        (mnt2 / "data2.cab").write_bytes(b"DISC2_PAYLOAD")

        state_file = root / "udisks_state.json"
        udisks_bin = _make_executable(
            root / "mock_udisksctl",
            f"""#!{sys.executable}
import json, sys
from pathlib import Path
state_p = Path({str(state_file)!r})
state = json.loads(state_p.read_text()) if state_p.exists() else {{"next": 10, "devs": {{}}}}
args = sys.argv[1:]
cmd = args[0]
if cmd == "loop-setup":
    iso = args[args.index("-f") + 1]
    dev = f"/dev/loop{{state['next']}}"
    state["next"] += 1
    if "Disc1" in iso:
        mp, label = {str(mnt1)!r}, "WA2_D1"
    else:
        mp, label = {str(mnt2)!r}, "WA2_D2"
    state["devs"][dev] = {{"iso": iso, "mp": mp, "label": label, "mounted": False}}
    state_p.write_text(json.dumps(state))
    print(f"Mapped file {{iso}} as {{dev}}.")
elif cmd == "mount":
    dev = args[args.index("-b") + 1]
    info = state["devs"][dev]
    info["mounted"] = True
    state_p.write_text(json.dumps(state))
    print(f"Mounted {{dev}} at {{info['mp']}}.")
elif cmd == "info":
    dev = args[args.index("-b") + 1]
    info = state["devs"][dev]
    print(f"  IdLabel: {{info['label']}}")
    if info["mounted"]:
        print(f"  MountPoints: {{info['mp']}}")
elif cmd == "unmount":
    dev = args[args.index("-b") + 1]
    state["devs"][dev]["mounted"] = False
    state_p.write_text(json.dumps(state))
    print(f"Unmounted {{dev}}.")
elif cmd == "loop-delete":
    dev = args[args.index("-b") + 1]
    state["devs"].pop(dev, None)
    state_p.write_text(json.dumps(state))
""",
        )

        # 3. Create mock Steam root with GE-Proton10-4 + SteamLinuxRuntime_sniper
        steam_root = root / "Steam"
        (steam_root / "userdata" / "99999" / "config").mkdir(parents=True)
        (steam_root / "config").mkdir(parents=True)
        (steam_root / "config" / "config.vdf").write_text(
            '"InstallConfigStore"\n{\n\t"Software"\n\t{\n\t\t"Valve"\n\t\t{\n\t\t\t"Steam"\n\t\t\t{\n\t\t\t}\n\t\t}\n\t}\n}\n',
            encoding="utf-8",
        )
        sniper = steam_root / "steamapps" / "common" / "SteamLinuxRuntime_sniper"
        sniper.mkdir(parents=True)
        _make_executable(
            sniper / "_v2-entry-point",
            """#!/usr/bin/env bash
while [[ $# -gt 0 ]]; do
  if [[ "$1" == "--" ]]; then shift; break; fi
  shift
done
exec "$@"
""",
        )

        ge_dir = steam_root / "compatibilitytools.d" / "GE-Proton10-4"
        ge_dir.mkdir(parents=True)
        (ge_dir / "compatibilitytool.vdf").write_text(
            '"compatibilitytools"\n{\n  "compat_tools"\n  {\n    "GE-Proton10-4"\n    {\n      "display_name" "GE-Proton10-4"\n    }\n  }\n}\n',
            encoding="utf-8",
        )
        (ge_dir / "toolmanifest.vdf").write_text(
            '"manifest"\n{\n  "require_tool_appid" "1628350"\n}\n', encoding="utf-8"
        )

        need_disc2 = root / "need_disc2.flag"
        imported_regs = root / "imported_regs.txt"
        lnk_bytes = build_synthetic_lnk(r"C:\LEAF\WHITE ALBUM2\WA2.exe")

        _make_executable(
            ge_dir / "proton",
            f"""#!{sys.executable}
import os, sys, time
from pathlib import Path
verb = sys.argv[1]
target = sys.argv[2]
compat = Path(os.environ["STEAM_COMPAT_DATA_PATH"])
pfx = compat / "pfx"
assert os.environ.get("HOST_LC_ALL") == "ja_JP.UTF-8", "Missing Japanese locale"

if target == "wineboot.exe":
    (pfx / "drive_c").mkdir(parents=True, exist_ok=True)
    (pfx / "dosdevices").mkdir(parents=True, exist_ok=True)
    (pfx / "user.reg").write_text('WINE REGISTRY Version 2\\n', encoding="utf-8")
    (pfx / "system.reg").write_text('WINE REGISTRY Version 2\\n', encoding="utf-8")
    sys.exit(0)

if target == "regedit.exe":
    assert sys.argv[3] == "/S"
    win_p = sys.argv[4]
    assert win_p.startswith("Z:\\\\"), f"Expected Z: path, got {{win_p}}"
    unix_p = Path(win_p[2:].replace("\\\\", "/"))
    assert unix_p.is_file(), f"Missing reg file {{unix_p}}"
    with open({str(imported_regs)!r}, "a", encoding="utf-8") as f:
        f.write(f"{{compat.name}}:{{unix_p.name}}\\n")
    # Also write section headers into user.reg / system.reg so verify_reg_imported can confirm them.
    raw = unix_p.read_bytes()
    txt = raw.decode("utf-16") if raw.startswith((b"\\xff\\xfe", b"\\xfe\\xff")) else raw.decode("utf-8-sig", "replace")
    (pfx).mkdir(parents=True, exist_ok=True)
    for line in txt.splitlines():
        s = line.strip()
        if s.startswith("[HKEY_CURRENT_USER\\\\") and s.endswith("]"):
            sec = s[len("[HKEY_CURRENT_USER\\\\"):-1].replace("\\\\", "\\\\\\\\")
            with (pfx / "user.reg").open("a", encoding="utf-8") as hf:
                hf.write(f"\\n[{{sec}}] 200\\n")
        elif s.startswith("[HKEY_LOCAL_MACHINE\\\\") and s.endswith("]"):
            sec = s[len("[HKEY_LOCAL_MACHINE\\\\"):-1].replace("\\\\", "\\\\\\\\")
            with (pfx / "system.reg").open("a", encoding="utf-8") as hf:
                hf.write(f"\\n[{{sec}}] 200\\n")
    sys.exit(0)

if target == r"D:\\setup.exe":
    mounts = os.environ.get("STEAM_COMPAT_MOUNTS", "")
    assert {str(mnt1)!r} in mounts and {str(mnt2)!r} in mounts, f"Missing mounts: {{mounts}}"
    d_drive = pfx / "dosdevices" / "d:"
    assert (d_drive / "data1.cab").read_bytes() == b"DISC1_PAYLOAD"
    assert (d_drive / ".windows-label").read_text() == "WA2_D1"
    Path({str(need_disc2)!r}).write_text("waiting")

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if (d_drive / "data2.cab").is_file() and (d_drive / ".windows-label").read_text() == "WA2_D2":
            break
        time.sleep(0.05)
    else:
        print("Timed out waiting for Disc 2 swap", file=sys.stderr)
        sys.exit(42)

    assert (d_drive / "data2.cab").read_bytes() == b"DISC2_PAYLOAD"
    exe = pfx / "drive_c" / "LEAF" / "WHITE ALBUM2" / "WA2.exe"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"MZ" + b"\\x00" * 100)
    uninst = exe.parent / "unins000.exe"
    uninst.write_bytes(b"MZ")
    desk = pfx / "drive_c" / "users" / "steamuser" / "Desktop"
    desk.mkdir(parents=True, exist_ok=True)
    (desk / "WHITE ALBUM2.lnk").write_bytes({lnk_bytes!r})
    cfg_dir = pfx / "drive_c" / "users" / "steamuser" / "AppData" / "Roaming" / "LEAF"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "settings.ini").write_text("ok=1\\n", encoding="utf-8")
    with (pfx / "user.reg").open("a", encoding="utf-8") as f:
        f.write('[Software\\\\\\\\LEAF\\\\\\\\WHITE ALBUM2] 100 #time=1\\n"Installed"="1"\\n"InstallDir"="C:\\\\\\\\LEAF\\\\\\\\WHITE ALBUM2"\\n')
    print("Install OK")
    sys.exit(0)

sys.exit(0)
""",
        )

        # Also add a "Proton-GE Latest" symlink and confirm it ranks ahead of GE-Proton10-4
        latest_link = steam_root / "compatibilitytools.d" / "Proton-GE Latest"
        os.symlink(ge_dir, latest_link)

        # 4. Run full session
        discs = normalize_disc_inputs([img_dir])
        self.assertEqual(len(discs), 2)
        protons = discover_proton_tools(steam_root)
        self.assertEqual(len(protons), 2)
        self.assertEqual(protons[0].display_name, "Proton-GE Latest (GE-Proton10-4)")
        self.assertEqual(protons[0].compat_name, "GE-Proton10-4")
        self.assertEqual(protons[1].display_name, "GE-Proton10-4")

        save_dir = root / "Documents" / "Galgame" / "wa2"
        work_dir = root / "work"
        lib = GameLibrary(root / "xdg_data" / "Galgame_Manager" / "library.json")
        # Also test legacy v0.1/v0.2 record loading keeps uses_steam_compat=False
        lib.path.parent.mkdir(parents=True, exist_ok=True)
        lib.path.write_text(
            '{"version":1,"games":[{"game_id":"old","name":"Old","compat_dir":"/old","exe_path":"/old/a.exe","proton_compat_name":"proton_9"}]}',
            encoding="utf-8",
        )
        self.assertFalse(lib.list_games()[0].uses_steam_compat)
        lib.remove("old")

        from galgame_manager.i18n import set_language
        set_language("en", persist=False)
        logs: list[str] = []

        cfg = InstallConfig(
            game_name="WHITE ALBUM2",
            slug="wa2",
            discs=discs,
            save_dir=save_dir,
            proton=protons[0],
            mount_mode=MountMode.HOT_SWAP,
            mount_backend=MountBackend.UDISKS,
            runner_backend=RunnerBackend.AUTO,
            installer_dpi=288,
            install_jp_fonts=False,
            work_dir=work_dir,
            steam_root=steam_root,
        )
        session = InstallSession(
            cfg,
            udisksctl_path=udisks_bin,
            library=lib,
            log=logs.append,
        )
        try:
            candidates = session.prepare()
            self.assertEqual(candidates[0].windows_path, r"D:\setup.exe")
            reg_log = imported_regs.read_text(encoding="utf-8")
            # Staging template pre-bakes cdrom + DPI + HIGHDPIAWARE so staging_compat needs no extra regedit
            self.assertIn(":staging_template.reg", reg_log)
            self.assertNotIn("staging_compat:prepare_combined.reg", reg_log)
            assert session.pfx is not None
            staging_sys_reg = (session.pfx / "system.reg").read_text(encoding="utf-8")
            staging_usr_reg = (session.pfx / "user.reg").read_text(encoding="utf-8")
            self.assertIn("Software\\\\Wine\\\\Drives", staging_sys_reg)
            self.assertIn("Control Panel\\\\Desktop", staging_usr_reg)
            self.assertIn("AppCompatFlags\\\\Layers", staging_usr_reg)

            proc = session.launch_installer()
            deadline = time.monotonic() + 10.0
            while not need_disc2.exists() and time.monotonic() < deadline:
                if proc.poll() is not None:
                    out = proc.stdout.read() if proc.stdout else ""
                    self.fail(f"Installer exited early ({proc.returncode}): {out}")
                time.sleep(0.05)
            self.assertTrue(need_disc2.exists(), "Installer never requested Disc 2")

            # Swap disc mid-install
            session.swap_disc(2)
            rc = proc.wait(timeout=10)
            out = ""
            if proc.stdout is not None:
                out = proc.stdout.read()
                proc.stdout.close()
            self.assertEqual(rc, 0, out)

            exe_cands, reg_count = session.scan_installed_executables()
            self.assertGreaterEqual(len(exe_cands), 1)
            self.assertEqual(exe_cands[0].exe_path.name, "WA2.exe")
            self.assertEqual(exe_cands[0].source, "shortcut")
            self.assertGreaterEqual(reg_count, 2)

            record = session.finalize_steam_and_library(
                exe_cands[0].exe_path, add_to_steam=True, fetch_artwork=False
            )
            self.assertIsNotNone(record.steam_appid)
            assert record.steam_appid is not None
            # Clean game folder: only game files, NO pfx or drive_c!
            self.assertTrue((save_dir / "WA2.exe").is_file())
            self.assertFalse((save_dir / "pfx").exists())
            self.assertFalse((save_dir / "drive_c").exists())
            self.assertEqual(Path(record.exe_path), (save_dir / "WA2.exe").resolve())
            self.assertEqual(Path(record.game_dir), save_dir.resolve())
            self.assertTrue(record.uses_steam_compat)

            # Fresh compatdata/<appid> initialized, symlink created, user config copied, reg imported & verified
            steam_compat = steam_root / "steamapps" / "compatdata" / str(record.steam_appid)
            self.assertTrue((steam_compat / "pfx" / "user.reg").is_file())
            self.assertTrue((steam_compat / "pfx" / "system.reg").is_file())
            compat_link = steam_compat / "pfx" / "drive_c" / "LEAF" / "WHITE ALBUM2"
            self.assertTrue(compat_link.is_symlink())
            self.assertEqual(compat_link.resolve(), save_dir.resolve())
            self.assertEqual(
                (steam_compat / "pfx" / "drive_c" / "users" / "steamuser" / "AppData" / "Roaming" / "LEAF" / "settings.ini").read_text(),
                "ok=1\n",
            )
            self.assertFalse((steam_compat / "pfx" / "dosdevices" / "d:").exists())

            # Rewritten reg backup & raw backup saved; wa2.reg imported into compatdata/<appid> (NOT staging)
            reg_log2 = imported_regs.read_text(encoding="utf-8")
            self.assertIn(":staging_template.reg", reg_log2)
            self.assertIn(f"{record.steam_appid}:wa2.reg", reg_log2)
            self.assertNotIn(f"{record.steam_appid}:dpi.reg", reg_log2)
            self.assertIn("Verified registry import: 1/1", "\n".join(logs))
            assert record.reg_backup is not None
            self.assertTrue((Path(record.reg_backup).parent / "wa2_raw.reg").is_file())
            backup_txt = Path(record.reg_backup).read_bytes().decode("utf-16")
            self.assertIn("Z:\\\\", backup_txt)
            self.assertNotIn("C:\\\\LEAF\\\\WHITE ALBUM2", backup_txt)

            # Shortcut points straight to clean exe with NO STEAM_COMPAT_DATA_PATH and NO default JP locale
            sc = loads_binary_vdf((steam_root / "userdata" / "99999" / "config" / "shortcuts.vdf").read_bytes())
            entry = sc["shortcuts"]["0"]
            self.assertEqual(entry["AppName"], "WHITE ALBUM2")
            self.assertEqual(entry["Exe"], f'"{save_dir / "WA2.exe"}"')
            self.assertNotIn("STEAM_COMPAT_DATA_PATH", entry["LaunchOptions"])
            self.assertNotIn("HOST_LC_ALL", entry["LaunchOptions"])
            self.assertNotIn("LANG=ja_JP.UTF-8", entry["LaunchOptions"])
            self.assertEqual(len(lib.list_games()), 1)

            errors = session.cleanup()
            self.assertEqual(errors, [])
            self.assertFalse(work_dir.exists())
            import json
            self.assertEqual(json.loads(state_file.read_text())["devs"], {})

            # Verify zero stray CJK characters leaked into English Galgame_Manager logs
            for line in logs:
                self.assertFalse(any("\u4e00" <= ch <= "\u9fff" for ch in line), f"Chinese leaked in EN log: {line}")

            # 5. Also verify MULTI_DRIVE maps D: and E:, and MERGED exposes both cab files on D:
            for mode in (MountMode.MULTI_DRIVE, MountMode.MERGED):
                w = root / f"work_{mode.value}"
                c = InstallConfig(
                    game_name="WA2",
                    slug=f"wa2_{mode.value}",
                    discs=discs,
                    save_dir=root / "Documents" / "Galgame" / f"wa2_{mode.value}",
                    proton=protons[0],
                    mount_mode=mode,
                    mount_backend=MountBackend.UDISKS,
                    install_jp_fonts=False,
                    keep_disc_on_launch=(mode == MountMode.MERGED),
                    work_dir=w,
                    steam_root=steam_root,
                )
                s = InstallSession(c, udisksctl_path=udisks_bin, library=lib)
                try:
                    s.prepare()
                    assert s.pfx is not None
                    if mode == MountMode.MULTI_DRIVE:
                        self.assertTrue((s.pfx / "dosdevices" / "d:" / "data1.cab").is_file())
                        self.assertTrue((s.pfx / "dosdevices" / "e:" / "data2.cab").is_file())
                    else:
                        self.assertTrue((s.pfx / "dosdevices" / "d:" / "data1.cab").is_file())
                        self.assertTrue((s.pfx / "dosdevices" / "d:" / "data2.cab").is_file())
                        dummy_exe = s.pfx / "drive_c" / "GameDir" / "WA2.exe"
                        dummy_exe.parent.mkdir(parents=True)
                        dummy_exe.write_bytes(b"MZ")
                        rec = s.finalize_steam_and_library(
                            dummy_exe,
                            add_to_steam=True,
                            steam_app_name="WHITE ALBUM2 -introductory chapter-",
                            fetch_artwork=False,
                        )
                        self.assertEqual(rec.name, "WHITE ALBUM2 -introductory chapter-")
                        self.assertIsNotNone(rec.wrapper_script)
                        assert rec.wrapper_script is not None
                        self.assertTrue(Path(rec.wrapper_script).is_file())
                finally:
                    self.assertEqual(s.cleanup(), [])
                self.assertEqual(json.loads(state_file.read_text())["devs"], {})
        finally:
            set_language("zh", persist=False)

    def test_runtime_4_0_resolution_strict_check_and_env_sanitize(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            steam_root = root / "Steam"
            steamapps = steam_root / "steamapps"
            sniper = steamapps / "common" / "SteamLinuxRuntime_sniper"
            sniper.mkdir(parents=True)
            _make_executable(sniper / "_v2-entry-point", "#!/usr/bin/env bash\nexit 0\n")

            ge11 = steam_root / "compatibilitytools.d" / "GE-Proton11-1"
            ge11.mkdir(parents=True)
            _make_executable(ge11 / "proton", "#!/usr/bin/env python3\n")
            (ge11 / "compatibilitytool.vdf").write_text(
                '"compatibilitytools"\n{\n  "compat_tools"\n  {\n    "GE-Proton11-1"\n    {\n      "display_name" "GE-Proton11-1"\n    }\n  }\n}\n',
                encoding="utf-8",
            )
            (ge11 / "toolmanifest_x86_64.vdf").write_text(
                '"manifest"\n{\n  "require_tool_appid" "4183110"\n}\n', encoding="utf-8"
            )
            os.symlink(ge11, steam_root / "compatibilitytools.d" / "Proton-GE Latest")

            tools = discover_proton_tools(steam_root)
            latest = tools[0]
            self.assertEqual(latest.display_name, "Proton-GE Latest (GE-Proton11-1)")
            self.assertEqual(latest.required_runtime_appid, "4183110")
            self.assertEqual(latest.root_dir, ge11)
            self.assertEqual(latest.proton_script, ge11 / "proton")

            # Without SLR 4.0 (4183110), strict resolution must NOT fall back to sniper (Python 3.9).
            self.assertIsNone(find_steam_linux_runtime(steam_root, "4183110", strict=True))
            runner = ProtonRunner(steam_root=steam_root, backend=RunnerBackend.STEAM_PROTON)
            with self.assertRaises(RuntimeError):
                runner.resolve_backend(latest)

            # With appmanifest_4183110.acf pointing to a custom installdir, resolve it cleanly.
            slr4 = steamapps / "common" / "SteamLinuxRuntime_4_Custom"
            slr4.mkdir(parents=True)
            _make_executable(slr4 / "_v2-entry-point", "#!/usr/bin/env bash\nexit 0\n")
            (steamapps / "appmanifest_4183110.acf").write_text(
                '"AppState"\n{\n  "appid" "4183110"\n  "installdir" "SteamLinuxRuntime_4_Custom"\n}\n',
                encoding="utf-8",
            )
            ep = find_steam_linux_runtime(steam_root, "4183110", strict=True)
            self.assertEqual(ep, (slr4 / "_v2-entry-point").resolve())
            self.assertIn("SteamLinuxRuntime_4_Custom", list_steam_linux_runtimes(steam_root))
            self.assertIn("SteamLinuxRuntime_sniper", list_steam_linux_runtimes(steam_root))

            old_pp = os.environ.get("PYTHONPATH")
            old_ve = os.environ.get("VIRTUAL_ENV")
            os.environ["PYTHONPATH"] = "/tmp/galgame_manager_fake_src"
            os.environ["VIRTUAL_ENV"] = "/tmp/galgame_manager_fake_venv"
            try:
                cmd, env = runner.build_command(latest, root / "compat", ["wineboot.exe"])
                self.assertEqual(cmd[0], str((slr4 / "_v2-entry-point").resolve()))
                self.assertNotIn("PYTHONPATH", env)
                self.assertNotIn("VIRTUAL_ENV", env)
            finally:
                if old_pp is None:
                    os.environ.pop("PYTHONPATH", None)
                else:
                    os.environ["PYTHONPATH"] = old_pp
                if old_ve is None:
                    os.environ.pop("VIRTUAL_ENV", None)
                else:
                    os.environ["VIRTUAL_ENV"] = old_ve

    def test_import_existing_game_moves_folder_and_registers_steam(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_xdg_data = os.environ.get("XDG_DATA_HOME")
            old_xdg_cache = os.environ.get("XDG_CACHE_HOME")
            os.environ["XDG_DATA_HOME"] = str(root / "xdg_data")
            os.environ["XDG_CACHE_HOME"] = str(root / "xdg_cache")
            try:
                steam_root = root / "Steam"
                (steam_root / "userdata" / "88888" / "config").mkdir(parents=True)
                (steam_root / "config").mkdir(parents=True)
                (steam_root / "config" / "config.vdf").write_text(
                    '"InstallConfigStore"\n{\n\t"Software"\n\t{\n\t\t"Valve"\n\t\t{\n\t\t\t"Steam"\n\t\t\t{\n\t\t\t}\n\t\t}\n\t}\n}\n',
                    encoding="utf-8",
                )
                sniper = steam_root / "steamapps" / "common" / "SteamLinuxRuntime_sniper"
                sniper.mkdir(parents=True)
                _make_executable(
                    sniper / "_v2-entry-point",
                    "#!/usr/bin/env bash\nwhile [[ $# -gt 0 ]]; do\n  if [[ \"$1\" == \"--\" ]]; then shift; break; fi\n  shift\ndone\nexec \"$@\"\n",
                )
                ge_dir = steam_root / "compatibilitytools.d" / "GE-Proton10-4"
                ge_dir.mkdir(parents=True)
                (ge_dir / "compatibilitytool.vdf").write_text(
                    '"compatibilitytools"\n{\n  "compat_tools"\n  {\n    "GE-Proton10-4"\n    {\n      "display_name" "GE-Proton10-4"\n    }\n  }\n}\n',
                    encoding="utf-8",
                )
                (ge_dir / "toolmanifest.vdf").write_text(
                    '"manifest"\n{\n  "require_tool_appid" "1628350"\n}\n',
                    encoding="utf-8",
                )
                _make_executable(
                    ge_dir / "proton",
                    f"#!{sys.executable}\nimport os, sys\nfrom pathlib import Path\npfx = Path(os.environ['STEAM_COMPAT_DATA_PATH']) / 'pfx'\n(pfx / 'drive_c').mkdir(parents=True, exist_ok=True)\n(pfx / 'system.reg').write_text('WINE REGISTRY Version 2\\n', encoding='utf-8')\n(pfx / 'user.reg').write_text('WINE REGISTRY Version 2\\n', encoding='utf-8')\nsys.exit(0)\n",
                )

                src_game = root / "Downloads" / "MyGalgame"
                src_game.mkdir(parents=True)
                (src_game / "unins000.exe").write_bytes(b"MZ" + b"\x00" * 20)
                game_exe = src_game / "GameMain.exe"
                game_exe.write_bytes(b"MZ" + b"\x00" * 500)
                (src_game / "data.xp3").write_bytes(b"DATA")

                cands = scan_game_folder_executables(src_game)
                self.assertGreaterEqual(len(cands), 2)
                self.assertEqual(cands[0].exe_path, game_exe.resolve())

                protons = discover_proton_tools(steam_root)
                save_root = root / "Documents" / "Galgame"
                lib = GameLibrary(root / "xdg_data" / "Galgame_Manager" / "library.json")

                from galgame_manager.core.metadata import TitleMatch

                cover_file = root / "cover.jpg"
                cover_file.write_bytes(b"\xff\xd8\xff\xd9")
                tmatch = TitleMatch(
                    official_title="My Galgame",
                    vndb_id="v1234",
                    released="2020-05-01",
                    developer="Studio",
                    description="English synopsis",
                    descriptions={"en": "English synopsis"},
                )
                record = import_existing_game(
                    src_game,
                    game_exe,
                    display_name="My Galgame",
                    proton=protons[0],
                    add_to_steam=True,
                    steam_user_id="88888",
                    steam_root=steam_root,
                    save_root=save_root,
                    library=lib,
                    restart_steam=False,
                    install_jp_fonts=False,
                    title_match=tmatch,
                    cover_portrait_path=cover_file,
                    fetch_artwork=False,
                )
                expected_dir = (save_root / "My Galgame").resolve()
                self.assertFalse(src_game.exists())
                self.assertTrue((expected_dir / "GameMain.exe").is_file())
                self.assertTrue((expected_dir / "data.xp3").is_file())
                self.assertEqual(Path(record.game_dir), expected_dir)
                self.assertEqual(Path(record.exe_path), expected_dir / "GameMain.exe")
                self.assertEqual(record.released, "2020-05-01")
                self.assertEqual(record.developer, "Studio")
                self.assertEqual(record.description, "English synopsis")
                self.assertEqual(record.cover_portrait, str(cover_file))
                self.assertIsNotNone(record.steam_appid)
                self.assertTrue(record.uses_steam_compat)
                self.assertEqual(len(lib.list_games()), 1)

                # Importing a folder already inside save_root keeps it in place.
                record2 = import_existing_game(
                    expected_dir,
                    expected_dir / "GameMain.exe",
                    display_name="My Galgame",
                    proton=protons[0],
                    add_to_steam=True,
                    steam_user_id="88888",
                    steam_root=steam_root,
                    save_root=save_root,
                    library=lib,
                    restart_steam=False,
                    install_jp_fonts=False,
                    fetch_artwork=False,
                )
                self.assertTrue(expected_dir.is_dir())
                self.assertEqual(Path(record2.game_dir), expected_dir)
            finally:
                if old_xdg_data is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_xdg_data
                if old_xdg_cache is None:
                    os.environ.pop("XDG_CACHE_HOME", None)
                else:
                    os.environ["XDG_CACHE_HOME"] = old_xdg_cache

    def test_prefix_template_cache_reuses_wineboot_and_preserves_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            proton_dir = root / "proton"
            proton_dir.mkdir()
            (proton_dir / "version").write_text("10.4-1\n", encoding="utf-8")
            boot_log = root / "wineboot_calls.txt"
            dummy_dll = proton_dir / "wine_kernel32.dll"
            dummy_dll.write_bytes(b"DLL")

            proton_script = _make_executable(
                proton_dir / "proton",
                f"""#!{sys.executable}
import os, sys
from pathlib import Path
compat = Path(os.environ["STEAM_COMPAT_DATA_PATH"])
pfx = compat / "pfx"
with open({str(boot_log)!r}, "a", encoding="utf-8") as f:
    f.write(f"{{sys.argv[2]}}\\n")
assert "winemenubuilder.exe=d" in os.environ.get("WINEDLLOVERRIDES", "")
assert os.environ.get("PROTON_DISABLE_LSTEAMCLIENT") == "1"
if sys.argv[2] == "wineboot.exe":
    (pfx / "drive_c" / "windows" / "system32").mkdir(parents=True, exist_ok=True)
    (pfx / "dosdevices").mkdir(parents=True, exist_ok=True)
    os.symlink("../drive_c", pfx / "dosdevices" / "c:")
    os.symlink({str(dummy_dll)!r}, pfx / "drive_c" / "windows" / "system32" / "kernel32.dll")
    (pfx / "system.reg").write_text("WINE REGISTRY Version 2\\n", encoding="utf-8")
    (pfx / "user.reg").write_text("WINE REGISTRY Version 2\\n", encoding="utf-8")
    (compat / "pfx.lock").write_text("lock", encoding="utf-8")
sys.exit(0)
""",
            )
            tool = ProtonTool("GE-Proton10-4", "GE-Proton10-4", proton_dir, proton_script)
            runner = ProtonRunner(steam_root=root / "Steam", backend=RunnerBackend.STEAM_PROTON)
            tpl_root = root / "templates"

            # First clone builds the base template via wineboot once.
            c1 = root / "compat_1"
            self.assertTrue(
                clone_prefix_from_template(
                    runner=runner, proton=tool, target_compat=c1, template_root=tpl_root
                )
            )
            self.assertEqual(boot_log.read_text(encoding="utf-8").splitlines(), ["wineboot.exe"])
            self.assertTrue((c1 / "pfx" / "dosdevices" / "c:").is_symlink())
            self.assertEqual(os.readlink(c1 / "pfx" / "dosdevices" / "c:"), "../drive_c")
            self.assertTrue((c1 / "pfx" / "drive_c" / "windows" / "system32" / "kernel32.dll").is_symlink())
            self.assertFalse((c1 / ".template_ready").exists())
            self.assertFalse((c1 / "pfx.lock").exists())

            # Second base clone reuses the cached template with ZERO wineboot calls.
            c2 = root / "compat_2"
            self.assertTrue(
                clone_prefix_from_template(
                    runner=runner, proton=tool, target_compat=c2, template_root=tpl_root
                )
            )
            self.assertEqual(boot_log.read_text(encoding="utf-8").splitlines(), ["wineboot.exe"])
            self.assertTrue((c2 / "pfx" / "system.reg").is_file())

            # Staging template derives from base template with ZERO extra wineboot (only 1 regedit),
            # and a second staging clone triggers ZERO Wine processes at all!
            s1 = root / "staging_1"
            self.assertTrue(
                clone_prefix_from_template(
                    runner=runner,
                    proton=tool,
                    target_compat=s1,
                    template_kind="staging",
                    staging_dpi=192,
                    template_root=tpl_root,
                )
            )
            self.assertEqual(
                boot_log.read_text(encoding="utf-8").splitlines(),
                ["wineboot.exe", "regedit.exe"],
            )
            s2 = root / "staging_2"
            self.assertTrue(
                clone_prefix_from_template(
                    runner=runner,
                    proton=tool,
                    target_compat=s2,
                    template_kind="staging",
                    staging_dpi=192,
                    template_root=tpl_root,
                )
            )
            self.assertEqual(
                boot_log.read_text(encoding="utf-8").splitlines(),
                ["wineboot.exe", "regedit.exe"],
            )

            # Proton version bump invalidates cache fingerprint and builds a fresh base template.
            (proton_dir / "version").write_text("10.5-1\n", encoding="utf-8")
            c3 = root / "compat_3"
            self.assertTrue(
                clone_prefix_from_template(
                    runner=runner, proton=tool, target_compat=c3, template_root=tpl_root
                )
            )
            self.assertEqual(
                boot_log.read_text(encoding="utf-8").splitlines(),
                ["wineboot.exe", "regedit.exe", "wineboot.exe"],
            )

    def test_fuse_iso_chunk_cache_and_max_pages_init(self) -> None:
        from galgame_manager.core.fuse_iso import (
            FUSE_ASYNC_READ,
            FUSE_INIT,
            FUSE_INIT_IN,
            FUSE_INIT_OUT,
            FUSE_IN_HEADER,
            FUSE_MAX_PAGES,
            FUSE_MAX_READ_PAGES,
            FUSE_OUT_HEADER,
            ParsedDiscFS,
            VfsNode,
            _ChunkCache,
            _FuseIsoServer,
        )

        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "test.iso"
            # 128 KiB synthetic pattern across multiple small chunks (chunk_shift=14 -> 16 KiB)
            payload = bytes((i * 31 + (i >> 8)) & 0xFF for i in range(128 * 1024))
            img.write_bytes(payload)

            fd = os.open(str(img), os.O_RDONLY)
            try:
                cache = _ChunkCache(fd, chunk_shift=14, max_chunks=4)
                # Single-chunk read returns zero-copy memoryview
                v1 = cache.read_slice(100, 4096)
                self.assertIsInstance(v1, memoryview)
                self.assertEqual(bytes(v1), payload[100 : 100 + 4096])
                # Cross-chunk boundary read
                v2 = cache.read_slice(16384 - 500, 2000)
                self.assertEqual(bytes(v2), payload[16384 - 500 : 16384 + 1500])
                # EOF zero-padding
                v3 = cache.read_slice(len(payload) - 10, 20)
                self.assertEqual(bytes(v3), payload[-10:] + b"\x00" * 10)

                # Verify FUSE_INIT negotiates FUSE_MAX_PAGES when kernel advertises it
                r_fd, w_fd = os.pipe()
                try:
                    vfs = ParsedDiscFS("ISO9660", "TEST", {1: VfsNode(1, "", True)}, len(payload))
                    srv = _FuseIsoServer(w_fd, fd, vfs)
                    req = FUSE_IN_HEADER.pack(
                        FUSE_IN_HEADER.size + FUSE_INIT_IN.size, FUSE_INIT, 42, 0, 0, 0, 0, 0
                    ) + FUSE_INIT_IN.pack(7, 38, 16 * 1024 * 1024, FUSE_ASYNC_READ | FUSE_MAX_PAGES)
                    srv._handle_request(req)
                    raw_reply = os.read(r_fd, 4096)
                    _tlen, err, uniq = FUSE_OUT_HEADER.unpack_from(raw_reply, 0)
                    self.assertEqual(err, 0)
                    self.assertEqual(uniq, 42)
                    init_fields = FUSE_INIT_OUT.unpack_from(raw_reply, FUSE_OUT_HEADER.size)
                    _maj, neg_min, max_ra, out_flags, _bg, _cong, _mw, _tg, max_pages = init_fields[:9]
                    self.assertGreaterEqual(neg_min, 28)
                    self.assertTrue(out_flags & FUSE_MAX_PAGES)
                    self.assertEqual(max_pages, FUSE_MAX_READ_PAGES)
                    self.assertEqual(max_ra, 4 * 1024 * 1024)
                finally:
                    os.close(r_fd)
                    os.close(w_fd)
            finally:
                os.close(fd)

    def test_inplace_active_slot_preserves_cwd_inode_and_auto_merge(self) -> None:
        from galgame_manager.core.models import MountedDisc
        from galgame_manager.core.mounter import (
            discs_have_payload_conflicts,
            update_active_slot,
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            d1 = root / "fuse_disc1"
            d2 = root / "fuse_disc2"
            d1.mkdir()
            d2.mkdir()
            (d1 / "setup.exe").write_bytes(b"MZ")
            (d1 / "disc1Data.LAC").write_bytes(b"DISC1_LAC")
            (d1 / "autorun.inf").write_text("[autorun]\nopen=setup.exe\n", encoding="utf-8")
            (d2 / "disc2Data.LAC").write_bytes(b"DISC2_LAC")
            (d2 / "autorun.inf").write_text("[autorun]\nopen=setup.exe\n", encoding="utf-8")

            img1 = DiscImage(primary_path=root / "d1.iso", data_files=[root / "d1.iso"])
            img2 = DiscImage(primary_path=root / "d2.iso", data_files=[root / "d2.iso"])
            md1 = MountedDisc(1, img1, d1, d1, "WA2_EE_1", "fuse")
            md2 = MountedDisc(2, img2, d2, d2, "WA2_EE_2", "fuse")

            # Tiny autorun.inf overlap is NOT a payload conflict -> safe to auto-merge
            self.assertFalse(discs_have_payload_conflicts([md1, md2]))

            # 1. Pure hot-swap in-place keeps the EXACT same directory inode (pinned cwd stays valid!)
            #    and cleans up hidden dotfiles from Disc 1 when swapping to Disc 2.
            (d1 / ".disc1_marker").write_bytes(b"HIDDEN1")
            active = root / "slot_active"
            update_active_slot(active, md1, merged_discs=None)
            ino_before = active.stat().st_ino
            self.assertTrue((active / "disc1Data.LAC").is_file())
            self.assertTrue((active / ".disc1_marker").is_file())
            self.assertFalse((active / "disc2Data.LAC").exists())
            self.assertEqual((active / ".windows-label").read_text(encoding="utf-8"), "WA2_EE_1")

            update_active_slot(active, md2, merged_discs=None)
            self.assertEqual(active.stat().st_ino, ino_before)
            self.assertFalse((active / "disc1Data.LAC").exists())
            self.assertFalse((active / ".disc1_marker").exists())
            self.assertEqual((active / "disc2Data.LAC").read_bytes(), b"DISC2_LAC")
            self.assertEqual((active / ".windows-label").read_text(encoding="utf-8"), "WA2_EE_2")

            # Verify converted ISO temp names include disc index so same-stem discs never collide
            from galgame_manager.core.mounter import DiscMountManager

            mgr = DiscMountManager(root / "work_iso_names")
            same1 = DiscImage(primary_path=root / "Disc1" / "GAME.MDF", data_files=[root / "Disc1" / "GAME.MDF"])
            same2 = DiscImage(primary_path=root / "Disc2" / "GAME.MDF", data_files=[root / "Disc2" / "GAME.MDF"])
            self.assertNotEqual(
                mgr._converted_iso_path(1, same1, keep_converted_iso=False),
                mgr._converted_iso_path(2, same2, keep_converted_iso=False),
            )

            # 2. Merged mode exposes BOTH discs simultaneously AND supports in-place label swap
            update_active_slot(active, md1, merged_discs=[md1, md2])
            self.assertEqual(active.stat().st_ino, ino_before)
            self.assertEqual((active / "disc1Data.LAC").read_bytes(), b"DISC1_LAC")
            self.assertEqual((active / "disc2Data.LAC").read_bytes(), b"DISC2_LAC")
            self.assertEqual((active / ".windows-label").read_text(encoding="utf-8"), "WA2_EE_1")

            update_active_slot(active, md2, merged_discs=[md1, md2])
            self.assertEqual(active.stat().st_ino, ino_before)
            self.assertEqual((active / "disc2Data.LAC").read_bytes(), b"DISC2_LAC")
            self.assertEqual((active / ".windows-label").read_text(encoding="utf-8"), "WA2_EE_2")

            # 3. Identical shared file on both discs (e.g. DirectX cab) is NOT a conflict
            (d1 / "dx.cab").write_bytes(b"SAME_DX_PAYLOAD")
            (d2 / "dx.cab").write_bytes(b"SAME_DX_PAYLOAD")
            self.assertFalse(discs_have_payload_conflicts([md1, md2]))

            # 4. Real payload conflict (DIFFERENT .cab on both discs) -> detects conflict and disables auto-merge
            (d1 / "data.cab").write_bytes(b"DISC1_DIFF")
            (d2 / "data.cab").write_bytes(b"DISC2_DIFF")
            self.assertTrue(discs_have_payload_conflicts([md1, md2]))

    def test_cabextract_shim_syntax_and_cli(self) -> None:
        import subprocess
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            shim_dir = Path(td) / "bin"
            shim_dir.mkdir(parents=True)
            fake_7zz = _make_executable(shim_dir / "7zz", "#!/bin/sh\necho '7-Zip (z) 24.09'\nexit 0\n")
            with patch("galgame_manager.core.proton.shutil.which", return_value=None):
                shim = ensure_cabextract_shim(shim_dir)
            self.assertEqual(shim, shim_dir / "cabextract")
            assert shim is not None
            self.assertTrue(os.access(shim, os.X_OK))
            res = subprocess.run([str(shim), "--version"], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0)
            self.assertIn("cabextract", res.stdout.lower())
            # Ensure shim unlinks existing symlinks before overwriting and searches its own dir for 7zz
            shim_src = shim.read_text(encoding="utf-8")
            self.assertIn("dst_f.is_symlink()", shim_src)
            self.assertIn("Path(__file__).resolve().parent", shim_src)
            self.assertTrue(fake_7zz.is_file())

    def test_desktop_shortcuts_creation_and_only_existing(self) -> None:
        from unittest.mock import patch
        from galgame_manager.core.desktop import create_desktop_shortcuts

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            fake_home = root / "home"
            (fake_home / "Desktop").mkdir(parents=True)
            fake_xdg = fake_home / ".local" / "share"
            old_xdg = os.environ.get("XDG_DATA_HOME")
            os.environ["XDG_DATA_HOME"] = str(fake_xdg)
            try:
                with patch("pathlib.Path.home", return_value=fake_home):
                    # only_existing=True does nothing when shortcuts do not exist yet
                    self.assertEqual(create_desktop_shortcuts(only_existing=True), [])

                    created = create_desktop_shortcuts(only_existing=False)
                    self.assertEqual(len(created), 2)
                    app_desktop = fake_xdg / "applications" / "galgame_manager.desktop"
                    desk_desktop = fake_home / "Desktop" / "Galgame_Manager.desktop"
                    self.assertTrue(app_desktop.is_file())
                    self.assertTrue(desk_desktop.is_file())
                    self.assertTrue(os.access(app_desktop, os.X_OK))
                    self.assertTrue(os.access(desk_desktop, os.X_OK))

                    content = app_desktop.read_text(encoding="utf-8")
                    self.assertIn("Name=Visual Novel Manager", content)
                    self.assertIn("Name[zh_CN]=Galgame 管理器", content)
                    self.assertIn("Name[ja]=Galgame マネージャー", content)
                    self.assertIn("Icon=galgame_manager", content)
                    svg_dst = fake_xdg / "icons" / "hicolor" / "scalable" / "apps" / "galgame_manager.svg"
                    self.assertTrue(svg_dst.is_file())

                    # only_existing=True refreshes existing entries
                    refreshed = create_desktop_shortcuts(only_existing=True)
                    self.assertEqual(len(refreshed), 2)

                from galgame_manager.core.desktop import _escape_desktop_exec_arg

                self.assertEqual(_escape_desktop_exec_arg('/home/u%1/a"b'), '/home/u%%1/a\\\\"b')
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_xdg

    def test_local_exe_folder_install_session_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_xdg_data = os.environ.get("XDG_DATA_HOME")
            old_xdg_cache = os.environ.get("XDG_CACHE_HOME")
            os.environ["XDG_DATA_HOME"] = str(root / "xdg_data")
            os.environ["XDG_CACHE_HOME"] = str(root / "xdg_cache")
            try:
                outer = root / "[230224][Makura] SakuraNoToki DL (files)"
                inner = outer / "SakuraNoToki"
                (inner / "Input").mkdir(parents=True)
                (inner / "Autorun.inf").write_text("[Autorun]\r\nopen=setup.exe\r\n", encoding="utf-8")
                (inner / "setup.exe").write_bytes(b"MZ" + b"\x00" * 1024)
                (inner / "Input" / "sakuranotoki.exe").write_bytes(b"MZ" + b"\x00" * 4096)
                (inner / "Input" / "sakuranotoki.pfs").write_bytes(b"PFS_DATA")

                steam_root = root / "Steam"
                (steam_root / "userdata" / "77777" / "config").mkdir(parents=True)
                (steam_root / "config").mkdir(parents=True)
                (steam_root / "config" / "config.vdf").write_text(
                    '"InstallConfigStore"\n{\n\t"Software"\n\t{\n\t\t"Valve"\n\t\t{\n\t\t\t"Steam"\n\t\t\t{\n\t\t\t}\n\t\t}\n\t}\n}\n',
                    encoding="utf-8",
                )
                sniper = steam_root / "steamapps" / "common" / "SteamLinuxRuntime_sniper"
                sniper.mkdir(parents=True)
                _make_executable(
                    sniper / "_v2-entry-point",
                    '#!/usr/bin/env bash\nwhile [[ $# -gt 0 ]]; do\n  if [[ "$1" == "--" ]]; then shift; break; fi\n  shift\ndone\nexec "$@"\n',
                )
                ge_dir = steam_root / "compatibilitytools.d" / "GE-Proton10-4"
                ge_dir.mkdir(parents=True)
                (ge_dir / "compatibilitytool.vdf").write_text(
                    '"compatibilitytools"\n{\n  "compat_tools"\n  {\n    "GE-Proton10-4"\n    {\n      "display_name" "GE-Proton10-4"\n    }\n  }\n}\n',
                    encoding="utf-8",
                )
                mock_proton = _make_executable(
                    ge_dir / "proton",
                    f"""#!{sys.executable}
import os, shutil, sys
from pathlib import Path
compat = Path(os.environ["STEAM_COMPAT_DATA_PATH"])
pfx = compat / "pfx"
(pfx / "dosdevices").mkdir(parents=True, exist_ok=True)
(pfx / "drive_c" / "Program Files (x86)").mkdir(parents=True, exist_ok=True)
if not (pfx / "system.reg").exists():
    (pfx / "system.reg").write_text("WINE REGISTRY Version 2\\n", encoding="utf-8")
if not (pfx / "user.reg").exists():
    (pfx / "user.reg").write_text("WINE REGISTRY Version 2\\n", encoding="utf-8")
if len(sys.argv) >= 3 and sys.argv[2].lower().endswith("setup.exe"):
    d_drive = pfx / "dosdevices" / "d:"
    assert (d_drive / "Input" / "sakuranotoki.pfs").is_file(), "Missing D:\\\\Input payload"
    dst = pfx / "drive_c" / "Program Files (x86)" / "Makura" / "SakuraNoToki"
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copy2(d_drive / "Input" / "sakuranotoki.exe", dst / "sakuranotoki.exe")
    shutil.copy2(d_drive / "Input" / "sakuranotoki.pfs", dst / "sakuranotoki.pfs")
    (pfx / "user.reg").write_text(
        'WINE REGISTRY Version 2\\n\\n[Software\\\\Makura\\\\SakuraNoToki] 1700000000\\n"InstallDir"="C:\\\\\\\\Program Files (x86)\\\\\\\\Makura\\\\\\\\SakuraNoToki"\\n',
        encoding="utf-8",
    )
""",
                )
                proton = ProtonTool(
                    display_name="GE-Proton10-4",
                    compat_name="GE-Proton10-4",
                    root_dir=ge_dir,
                    proton_script=mock_proton,
                    is_custom=True,
                )

                discs = normalize_disc_inputs([outer])
                self.assertEqual(len(discs), 1)
                self.assertTrue(discs[0].is_local_dir)

                save_dir = root / "Galgame" / "SakuraNoToki"
                lib = GameLibrary(root / "library.json")
                cfg = InstallConfig(
                    game_name="SakuraNoToki",
                    slug="sakuranotoki",
                    discs=discs,
                    save_dir=save_dir,
                    proton=proton,
                    mount_mode=MountMode.AUTO,
                    mount_backend=MountBackend.AUTO,
                    runner_backend=RunnerBackend.STEAM_PROTON,
                    install_jp_fonts=False,
                    steam_root=steam_root,
                )
                session = InstallSession(cfg, library=lib)
                try:
                    cands = session.prepare()
                    self.assertGreaterEqual(len(cands), 1)
                    self.assertEqual(cands[0].relative_path.lower(), "setup.exe")
                    self.assertEqual(cands[0].source, "autorun.inf")
                    proc = session.launch_installer(cands[0].relative_path)
                    try:
                        self.assertEqual(proc.wait(timeout=15), 0)
                    finally:
                        if proc.stdout is not None:
                            proc.stdout.close()

                    exes, reg_cnt = session.scan_installed_executables()
                    self.assertGreaterEqual(len(exes), 1)
                    self.assertEqual(exes[0].exe_path.name, "sakuranotoki.exe")
                    self.assertGreaterEqual(reg_cnt, 1)

                    rec = session.finalize_steam_and_library(
                        exes[0].exe_path,
                        add_to_steam=True,
                        steam_user_id="77777",
                        restart_steam=False,
                        fetch_artwork=False,
                    )
                    self.assertIsNotNone(rec.steam_appid)
                    self.assertTrue((save_dir / "sakuranotoki.exe").is_file())
                    self.assertTrue((save_dir / "sakuranotoki.pfs").is_file())
                finally:
                    self.assertEqual(session.cleanup(), [])
                # Source installer folder remains intact after install and cleanup
                self.assertTrue((inner / "setup.exe").is_file())
                self.assertTrue((inner / "Input" / "sakuranotoki.pfs").is_file())
            finally:
                if old_xdg_data is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_xdg_data
                if old_xdg_cache is None:
                    os.environ.pop("XDG_CACHE_HOME", None)
                else:
                    os.environ["XDG_CACHE_HOME"] = old_xdg_cache


if __name__ == "__main__":
    unittest.main()
