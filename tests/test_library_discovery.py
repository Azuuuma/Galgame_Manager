"""Tests for automatic discovery of previously installed games under ~/Documents/Galgame."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from galgame_manager.core.library import GameLibrary, delete_managed_game
from galgame_manager.core.models import ManagedGame
from galgame_manager.core.steam import (
    read_compat_tool_mappings,
    read_steam_shortcuts,
    register_non_steam_shortcut,
)


class LibraryDiscoveryTests(unittest.TestCase):
    def test_auto_discover_reconstructs_steam_and_standalone_games_and_respects_remove(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            steam_root = root / "Steam"
            (steam_root / "userdata" / "123456" / "config").mkdir(parents=True)
            (steam_root / "config").mkdir(parents=True)
            games_root = root / "Documents" / "Galgame"

            # 1. Previously installed Steam game (Japanese title)
            yosuga_dir = games_root / "ヨスガノソラ"
            yosuga_dir.mkdir(parents=True)
            yosuga_exe = yosuga_dir / "yosuga.exe"
            yosuga_exe.write_bytes(b"MZ" + b"\x00" * 4096)
            appid1, _, _ = register_non_steam_shortcut(
                app_name="ヨスガノソラ",
                exe_path=yosuga_exe,
                proton_compat_name="Proton-GE Latest",
                steam_root=steam_root,
                user_id="123456",
                japanese_locale=False,
            )
            proton_yosuga = (
                steam_root
                / "steamapps"
                / "compatdata"
                / str(appid1)
                / "pfx"
                / "drive_c"
                / "Program Files (x86)"
                / "Sphere"
                / "ヨスガノソラ"
            )
            proton_yosuga.mkdir(parents=True)
            (proton_yosuga / "yosuga.exe").write_bytes(b"MZ")

            # 2. Standalone game folder without Steam shortcut (should skip unins000.exe)
            standalone_dir = games_root / "Clannad"
            standalone_dir.mkdir(parents=True)
            (standalone_dir / "unins000.exe").write_bytes(b"MZ" + b"\x00" * 100)
            standalone_exe = standalone_dir / "SiglusEngine.exe"
            standalone_exe.write_bytes(b"MZ" + b"\x00" * 8192)

            # 3. Non-game folder (no .exe) & hidden folder -> must be ignored
            (games_root / "Notes").mkdir(parents=True)
            (games_root / "Notes" / "readme.txt").write_text("hello", encoding="utf-8")
            (games_root / ".hidden_game").mkdir(parents=True)
            (games_root / ".hidden_game" / "game.exe").write_bytes(b"MZ")

            # Simulate fresh reinstall: brand new empty library.json
            lib = GameLibrary(root / "app_data" / "library.json")
            found = lib.discover_installed_games(
                games_root=games_root,
                steam_root=steam_root,
                default_proton="GE-Proton10-4",
            )
            self.assertEqual(len(found), 2)

            by_name = {g.name: g for g in lib.list_games()}
            self.assertEqual(set(by_name.keys()), {"ヨスガノソラ", "Clannad"})

            g1 = by_name["ヨスガノソラ"]
            self.assertEqual(g1.steam_appid, appid1)
            self.assertEqual(g1.proton_compat_name, "Proton-GE Latest")
            self.assertEqual(Path(g1.exe_path), yosuga_exe)
            self.assertEqual(Path(g1.game_dir), yosuga_dir)
            self.assertEqual(Path(g1.compat_dir), steam_root / "steamapps" / "compatdata" / str(appid1))
            self.assertEqual(g1.old_install_rel, "Program Files (x86)/Sphere/ヨスガノソラ")
            self.assertTrue(g1.uses_steam_compat)
            self.assertFalse(g1.japanese_locale)

            g2 = by_name["Clannad"]
            self.assertIsNone(g2.steam_appid)
            self.assertEqual(Path(g2.exe_path), standalone_exe)
            self.assertEqual(Path(g2.game_dir), standalone_dir)
            self.assertEqual(g2.proton_compat_name, "GE-Proton10-4")
            self.assertFalse(g2.uses_steam_compat)

            # Idempotent on second scan
            found_again = lib.discover_installed_games(
                games_root=games_root,
                steam_root=steam_root,
                default_proton="GE-Proton10-4",
            )
            self.assertEqual(found_again, [])
            self.assertEqual(len(lib.list_games()), 2)

            # Removing a game manually must NOT immediately resurrect it on next refresh
            self.assertTrue(lib.remove(g2.game_id))
            self.assertEqual(len(lib.list_games()), 1)
            found_after_remove = lib.discover_installed_games(
                games_root=games_root,
                steam_root=steam_root,
                default_proton="GE-Proton10-4",
            )
            self.assertEqual(found_after_remove, [])
            self.assertEqual(len(lib.list_games()), 1)

            # Upserting (e.g. manual re-import) clears ignored status cleanly
            lib.upsert(g2)
            self.assertEqual(len(lib.list_games()), 2)
            self.assertNotIn(str(standalone_dir), lib.list_ignored_dirs())

    def test_delete_managed_game_removes_files_proton_and_non_steam_shortcut(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            steam_root = root / "Steam"
            uid_cfg = steam_root / "userdata" / "123456" / "config"
            uid_cfg.mkdir(parents=True)
            (steam_root / "config").mkdir(parents=True)
            games_root = root / "Documents" / "Galgame"

            # Target game to delete
            target_dir = games_root / "TargetGame"
            target_dir.mkdir(parents=True)
            target_exe = target_dir / "game.exe"
            target_exe.write_bytes(b"MZ" + b"\x00" * 512)
            (target_dir / "data.pak").write_bytes(b"PAYLOAD")

            # Unrelated game that must remain untouched
            keep_dir = games_root / "KeepGame"
            keep_dir.mkdir(parents=True)
            keep_exe = keep_dir / "keep.exe"
            keep_exe.write_bytes(b"MZ" + b"\x00" * 512)

            target_appid, _, _ = register_non_steam_shortcut(
                app_name="TargetGame",
                exe_path=target_exe,
                proton_compat_name="GE-Proton10-4",
                steam_root=steam_root,
                user_id="123456",
            )
            keep_appid, _, _ = register_non_steam_shortcut(
                app_name="KeepGame",
                exe_path=keep_exe,
                proton_compat_name="GE-Proton10-4",
                steam_root=steam_root,
                user_id="123456",
            )

            target_compat = steam_root / "steamapps" / "compatdata" / str(target_appid)
            (target_compat / "pfx" / "drive_c" / "TargetGame").mkdir(parents=True)
            (target_compat / "pfx" / "system.reg").write_text("WINE REGISTRY", encoding="utf-8")

            keep_compat = steam_root / "steamapps" / "compatdata" / str(keep_appid)
            (keep_compat / "pfx").mkdir(parents=True)

            grid_dir = uid_cfg / "grid"
            grid_dir.mkdir(parents=True)
            (grid_dir / f"{target_appid}p.png").write_bytes(b"PNG")
            (grid_dir / f"{keep_appid}p.png").write_bytes(b"PNG")

            lib = GameLibrary(root / "library.json")
            target_rec = ManagedGame(
                game_id="targetgame",
                name="TargetGame",
                compat_dir=str(target_compat),
                exe_path=str(target_exe),
                proton_compat_name="GE-Proton10-4",
                steam_appid=target_appid,
                game_dir=str(target_dir),
                uses_steam_compat=True,
            )
            keep_rec = ManagedGame(
                game_id="keepgame",
                name="KeepGame",
                compat_dir=str(keep_compat),
                exe_path=str(keep_exe),
                proton_compat_name="GE-Proton10-4",
                steam_appid=keep_appid,
                game_dir=str(keep_dir),
                uses_steam_compat=True,
            )
            lib.upsert(target_rec)
            lib.upsert(keep_rec)

            res = delete_managed_game(lib, target_rec, steam_root=steam_root)
            self.assertEqual(res.errors, [])
            self.assertEqual(res.removed_steam_shortcuts, 1)
            self.assertFalse(target_dir.exists())
            self.assertFalse(target_compat.exists())
            self.assertFalse((grid_dir / f"{target_appid}p.png").exists())

            # Unrelated game, its Proton prefix, Steam shortcut, CompatToolMapping, and grid art stay intact
            self.assertTrue(keep_dir.is_dir())
            self.assertTrue(keep_compat.is_dir())
            self.assertTrue((grid_dir / f"{keep_appid}p.png").is_file())
            remaining_shortcuts = read_steam_shortcuts(steam_root)
            self.assertEqual([s.appid for s in remaining_shortcuts], [keep_appid])
            remaining_compat = read_compat_tool_mappings(steam_root)
            self.assertNotIn(target_appid, remaining_compat)
            self.assertEqual(remaining_compat.get(keep_appid), "GE-Proton10-4")
            self.assertEqual([g.game_id for g in lib.list_games()], ["keepgame"])
            self.assertNotIn(str(target_dir), lib.list_ignored_dirs())

            # Verify restart_steam=True shuts Steam down before modifying VDFs and relaunches afterward
            from unittest.mock import patch

            events: list[str] = []

            def _fake_shutdown(timeout_seconds: float = 20.0) -> bool:
                events.append("shutdown")
                return True

            def _fake_relaunch(sr: Path | None = None) -> bool:
                events.append("relaunch")
                return True

            with (
                patch("galgame_manager.core.library.is_steam_running", return_value=True),
                patch("galgame_manager.core.library.shutdown_steam", side_effect=_fake_shutdown),
                patch("galgame_manager.core.library.relaunch_steam", side_effect=_fake_relaunch),
            ):
                res2 = delete_managed_game(lib, keep_rec, steam_root=steam_root, restart_steam=True)
            self.assertEqual(res2.errors, [])
            self.assertEqual(events, ["shutdown", "relaunch"])
            self.assertFalse(keep_dir.exists())
            self.assertEqual(read_steam_shortcuts(steam_root), [])

    def test_delete_cleans_data_covers_and_regs_and_skips_unneeded_steam_relaunch(self) -> None:
        import os
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            old_xdg = os.environ.get("XDG_DATA_HOME")
            os.environ["XDG_DATA_HOME"] = str(root / "xdg_data")
            try:
                app_data = root / "xdg_data" / "Galgame_Manager"
                covers = app_data / "covers"
                regs = app_data / "reg_backups"
                covers.mkdir(parents=True)
                regs.mkdir(parents=True)

                cover_a = covers / "cover_a.jpg"
                cover_shared = covers / "cover_shared.jpg"
                cover_a.write_bytes(b"JPG_A")
                cover_shared.write_bytes(b"JPG_SHARED")

                reg_main = regs / "game_a.reg"
                reg_raw = regs / "game_a_raw.reg"
                reg_patch = regs / "game_a_patch_1.reg"
                for rp in (reg_main, reg_raw, reg_patch):
                    rp.write_text("REG", encoding="utf-8")

                dir_a = root / "Games" / "GameA"
                dir_b = root / "Games" / "GameB"
                dir_c = root / "Games" / "GameC"
                for d in (dir_a, dir_b, dir_c):
                    d.mkdir(parents=True)
                    (d / "game.exe").write_bytes(b"MZ")

                lib = GameLibrary(app_data / "library.json")
                rec_a = ManagedGame(
                    game_id="game_a",
                    name="GameA",
                    compat_dir=str(root / "compat_a"),
                    exe_path=str(dir_a / "game.exe"),
                    proton_compat_name="GE-Proton10-4",
                    game_dir=str(dir_a),
                    reg_backup=str(reg_main),
                    cover_portrait=str(cover_a),
                )
                rec_b = ManagedGame(
                    game_id="game_b",
                    name="GameB",
                    compat_dir=str(root / "compat_b"),
                    exe_path=str(dir_b / "game.exe"),
                    proton_compat_name="GE-Proton10-4",
                    game_dir=str(dir_b),
                    cover_portrait=str(cover_shared),
                )
                rec_c = ManagedGame(
                    game_id="game_c",
                    name="GameC",
                    compat_dir=str(root / "compat_c"),
                    exe_path=str(dir_c / "game.exe"),
                    proton_compat_name="GE-Proton10-4",
                    game_dir=str(dir_c),
                    cover_portrait=str(cover_shared),
                )
                for rec in (rec_a, rec_b, rec_c):
                    lib.upsert(rec)

                steam_root = root / "Steam"
                (steam_root / "userdata" / "123" / "config").mkdir(parents=True)
                (steam_root / "config").mkdir(parents=True)

                with (
                    patch("galgame_manager.core.library.is_steam_running", return_value=False),
                    patch("galgame_manager.core.library.shutdown_steam") as mock_sd,
                    patch("galgame_manager.core.library.relaunch_steam") as mock_rl,
                ):
                    res_a = delete_managed_game(lib, rec_a, steam_root=steam_root, restart_steam=True)
                    self.assertEqual(res_a.errors, [])
                    mock_sd.assert_not_called()
                    mock_rl.assert_not_called()

                self.assertFalse(cover_a.exists())
                self.assertFalse(reg_main.exists())
                self.assertFalse(reg_raw.exists())
                self.assertFalse(reg_patch.exists())

                res_b = delete_managed_game(lib, rec_b, steam_root=steam_root, restart_steam=False)
                self.assertEqual(res_b.errors, [])
                # Shared cover must remain because GameC still references it
                self.assertTrue(cover_shared.is_file())
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_xdg

    def test_library_ignores_unknown_legacy_fields_on_load(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as td:
            lib_file = Path(td) / "library.json"
            lib_file.write_text(
                json.dumps(
                    {
                        "games": [
                            {
                                "game_id": "legacy_1",
                                "name": "LegacyTitle",
                                "compat_dir": "/tmp/compat",
                                "exe_path": "/tmp/game.exe",
                                "proton_compat_name": "GE-Proton10-4",
                                "cover_wide": "/tmp/old_wide.jpg",
                                "unknown_future_field": True,
                            }
                        ],
                        "ignored_dirs": [],
                    }
                ),
                encoding="utf-8",
            )
            lib = GameLibrary(lib_file)
            games = lib.list_games()
            self.assertEqual(len(games), 1)
            self.assertEqual(games[0].game_id, "legacy_1")
            self.assertEqual(games[0].name, "LegacyTitle")

    def test_update_game_symlink_delete_safety_and_legacy_ignore(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            steam_root = root / "Steam"
            (steam_root / "userdata" / "100" / "config").mkdir(parents=True)
            (steam_root / "config").mkdir(parents=True)

            # Atomic update_game mutates and persists safely
            lib = GameLibrary(root / "library.json")
            real_target = root / "ExternalStorage" / "ProtectedVN"
            real_target.mkdir(parents=True)
            (real_target / "game.exe").write_bytes(b"MZ")
            symlink_game_dir = root / "Games" / "SymlinkVN"
            symlink_game_dir.parent.mkdir(parents=True)
            os.symlink(real_target, symlink_game_dir)

            rec = ManagedGame(
                game_id="sym_vn",
                name="SymlinkVN",
                compat_dir="",
                exe_path=str(symlink_game_dir / "game.exe"),
                proton_compat_name="GE-Proton11-1",
                game_dir=str(symlink_game_dir),
            )
            lib.upsert(rec)
            updated = lib.update_game("sym_vn", lambda g: setattr(g, "cunny_fps", "60") or True)
            self.assertIsNotNone(updated)
            self.assertEqual(lib.list_games()[0].cunny_fps, "60")

            # Deleting a symlinked game_dir unlinks the symlink without deleting the target folder
            res = delete_managed_game(lib, lib.list_games()[0], steam_root=steam_root, restart_steam=False)
            self.assertEqual(res.errors, [])
            self.assertFalse(symlink_game_dir.is_symlink())
            self.assertTrue((real_target / "game.exe").is_file())

            # Removing a legacy prefix game (empty game_dir) adds compat_dir to ignored_dirs
            legacy_pfx = root / "Games" / "LegacyPfx"
            legacy_pfx.mkdir(parents=True)
            legacy_rec = ManagedGame(
                game_id="leg_pfx",
                name="LegacyPfx",
                compat_dir=str(legacy_pfx),
                exe_path="",
                proton_compat_name="GE-Proton10-4",
                game_dir="",
                uses_steam_compat=False,
            )
            lib.upsert(legacy_rec)
            self.assertTrue(lib.remove("leg_pfx", add_to_ignored=True))
            self.assertIn(str(legacy_pfx), lib.list_ignored_dirs())

            # Empty XDG_DATA_HOME / XDG_CACHE_HOME falls back to ~/.local/share and ~/.cache
            from galgame_manager.config import xdg_cache_home, xdg_data_home

            old_d = os.environ.get("XDG_DATA_HOME")
            old_c = os.environ.get("XDG_CACHE_HOME")
            os.environ["XDG_DATA_HOME"] = ""
            os.environ["XDG_CACHE_HOME"] = ""
            try:
                self.assertEqual(xdg_data_home(), Path.home() / ".local" / "share")
                self.assertEqual(xdg_cache_home(), Path.home() / ".cache")
            finally:
                if old_d is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_d
                if old_c is None:
                    os.environ.pop("XDG_CACHE_HOME", None)
                else:
                    os.environ["XDG_CACHE_HOME"] = old_c


if __name__ == "__main__":
    unittest.main()
