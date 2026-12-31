"""Tests for Steam binary/text VDF handling, AppID math, and wrapper generation."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from galgame_manager.core.steam import (
    BVDF_FLOAT32,
    BVDF_INT32,
    BVDF_UINT64,
    BvdfScalar,
    compute_shortcut_appid,
    create_disc_mount_wrapper,
    dumps_binary_vdf,
    loads_binary_vdf,
    register_non_steam_shortcut,
    relaunch_steam,
    update_compat_tool_mapping_text,
)


class SteamVdfTests(unittest.TestCase):
    def test_binary_vdf_round_trip(self) -> None:
        original = {
            "shortcuts": {
                "0": {
                    "appid": BvdfScalar(BVDF_INT32, -123456789),
                    "AppName": "WHITE ALBUM2 白色相簿2",
                    "Exe": '"/home/deck/Games/WA2.exe"',
                    "Score": BvdfScalar(BVDF_FLOAT32, 1.5),
                    "LongId": BvdfScalar(BVDF_UINT64, 0x1122334455667788),
                    "tags": {"0": "Galgame", "1": "Galgame_Manager"},
                }
            }
        }
        blob = dumps_binary_vdf(original)
        self.assertTrue(blob.endswith(b"\x08\x08\x08"))
        parsed = loads_binary_vdf(blob)
        self.assertEqual(parsed, original)

    def test_appid_computation(self) -> None:
        short_id = compute_shortcut_appid('"/home/deck/WA2.exe"', "WHITE ALBUM2")
        self.assertGreaterEqual(short_id, 0x80000000)
        self.assertLessEqual(short_id, 0xFFFFFFFF)

    def test_surgical_config_vdf_update_preserves_unrelated_text(self) -> None:
        original = (
            '"InstallConfigStore"\n'
            "{\n"
            '\t"Software"\n'
            "\t{\n"
            '\t\t"Valve"\n'
            "\t\t{\n"
            '\t\t\t"Steam"\n'
            "\t\t\t{\n"
            "\t\t\t\t// keep this comment untouched\n"
            '\t\t\t\t"AutoUpdateWindowEnabled"\t\t"0"\n'
            '\t\t\t\t"CompatToolMapping"\n'
            "\t\t\t\t{\n"
            '\t\t\t\t\t"0"\n'
            "\t\t\t\t\t{\n"
            '\t\t\t\t\t\t"name"\t\t"proton_experimental"\n'
            '\t\t\t\t\t\t"config"\t\t""\n'
            '\t\t\t\t\t\t"priority"\t\t"75"\n'
            "\t\t\t\t\t}\n"
            "\t\t\t\t}\n"
            '\t\t\t\t"Accounts"\n'
            "\t\t\t\t{\n"
            '\t\t\t\t\t"deckuser"\t\t{ "SteamID" "76561198000000000" }\n'
            "\t\t\t\t}\n"
            "\t\t\t}\n"
            "\t\t}\n"
            "\t}\n"
            "}\n"
        )
        updated = update_compat_tool_mapping_text(original, 2500000000, "GE-Proton10-4")
        self.assertIn("// keep this comment untouched", updated)
        self.assertIn('"deckuser"\t\t{ "SteamID" "76561198000000000" }', updated)
        self.assertIn('"2500000000"', updated)
        self.assertIn('"GE-Proton10-4"', updated)

        # Updating same appid replaces in place without duplicate
        updated2 = update_compat_tool_mapping_text(updated, 2500000000, "proton_10")
        self.assertEqual(updated2.count('"2500000000"'), 1)
        self.assertIn('"proton_10"', updated2)
        self.assertNotIn("GE-Proton10-4", updated2)

    def test_register_shortcut_and_backup_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            steam_root = root / "Steam"
            (steam_root / "userdata" / "123456" / "config").mkdir(parents=True)
            (steam_root / "config").mkdir(parents=True)
            (steam_root / "config" / "config.vdf").write_text(
                '"InstallConfigStore"\n{\n\t"Software"\n\t{\n\t\t"Valve"\n\t\t{\n\t\t\t"Steam"\n\t\t\t{\n\t\t\t}\n\t\t}\n\t}\n}\n',
                encoding="utf-8",
            )
            exe = root / "game" / "WA2.exe"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"MZ")

            appid1, sc_path, cfg_path = register_non_steam_shortcut(
                app_name="WHITE ALBUM2",
                exe_path=exe,
                compat_dir=None,
                proton_compat_name="GE-Proton10-4",
                steam_root=steam_root,
            )
            self.assertTrue(sc_path.is_file())
            self.assertTrue(cfg_path.with_name("config.vdf.galgame_manager.bak").is_file())
            # Default: no HOST_LC_ALL / LANG / %command% added when japanese_locale is not enabled
            parsed_default = loads_binary_vdf(sc_path.read_bytes())
            self.assertEqual(parsed_default["shortcuts"]["0"]["LaunchOptions"], "")

            # Second registration updates same entry instead of creating a second one
            appid2, _, _ = register_non_steam_shortcut(
                app_name="WHITE ALBUM2",
                exe_path=exe,
                compat_dir=None,
                proton_compat_name="proton_10",
                steam_root=steam_root,
                japanese_locale=True,
                use_wined3d=True,
            )
            self.assertEqual(appid1, appid2)
            parsed = loads_binary_vdf(sc_path.read_bytes())
            self.assertEqual(len(parsed["shortcuts"]), 1)
            entry = parsed["shortcuts"]["0"]
            self.assertIn("HOST_LC_ALL=ja_JP.UTF-8", entry["LaunchOptions"])
            self.assertIn("LANG=ja_JP.UTF-8", entry["LaunchOptions"])
            self.assertIn("PROTON_USE_WINED3D=1", entry["LaunchOptions"])
            self.assertTrue(entry["LaunchOptions"].endswith("%command%"))
            self.assertNotIn("STEAM_COMPAT_DATA_PATH=", entry["LaunchOptions"])
            self.assertTrue(sc_path.with_name("shortcuts.vdf.galgame_manager.bak").is_file())
            self.assertIn('"proton_10"', cfg_path.read_text(encoding="utf-8"))

    def test_wrapper_script_bash_syntax(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            iso = d / "WA2 Disc 1.mdf"
            iso.write_bytes(b"dummy")
            script = create_disc_mount_wrapper(
                "wa2", iso, d / "pfx dir", volume_label="WA2_D1", wrapper_dir=d / "wrappers"
            )
            self.assertTrue(script.is_file())
            res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)

    def test_relaunch_steam_opens_library_uri(self) -> None:
        from unittest import mock

        captured: list[list[str]] = []

        def fake_popen(cmd, **_kwargs):
            captured.append(list(cmd))
            return mock.MagicMock()

        with mock.patch("galgame_manager.core.steam.shutil.which", return_value="/usr/bin/steam"), \
             mock.patch("galgame_manager.core.steam.subprocess.Popen", side_effect=fake_popen):
            ok = relaunch_steam()
        self.assertTrue(ok)
        self.assertEqual(captured, [["/usr/bin/steam", "steam://open/games"]])

    def test_truncated_bvdf_crlf_config_and_multi_user_grid_cleanup(self) -> None:
        from galgame_manager.core.steam import (
            remove_compat_tool_mapping_text,
            unregister_non_steam_shortcut,
        )

        # Truncated binary VDF scalars raise ValueError rather than struct.error
        with self.assertRaises(ValueError):
            loads_binary_vdf(b"\x02appid\x00\x01\x02")
        with self.assertRaises(ValueError):
            loads_binary_vdf(b"\x07big\x00\x01\x02\x03")
        with self.assertRaises(ValueError):
            loads_binary_vdf(b"\x05wide\x00a\x00")

        # CRLF config.vdf updates and removals leave no stray blank lines
        crlf_cfg = (
            '"InstallConfigStore"\r\n{\r\n\t"Software"\r\n\t{\r\n\t\t"Valve"\r\n\t\t{\r\n'
            '\t\t\t"Steam"\r\n\t\t\t{\r\n\t\t\t\t"CompatToolMapping"\r\n\t\t\t\t{\r\n'
            '\t\t\t\t\t"2500000000"\r\n\t\t\t\t\t{\r\n\t\t\t\t\t\t"name"\t\t"proton_9"\r\n'
            '\t\t\t\t\t}\r\n\t\t\t\t}\r\n\t\t\t}\r\n\t\t}\r\n\t}\r\n}\r\n'
        )
        removed_cfg = remove_compat_tool_mapping_text(crlf_cfg, 2500000000)
        self.assertNotIn("2500000000", removed_cfg)
        self.assertNotIn("\r\n\r\n", removed_cfg)

        # Multi-user unregister removes grid art from earlier user even when shortcut lives in second user
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            steam_root = root / "Steam"
            u1_grid = steam_root / "userdata" / "111" / "config" / "grid"
            u2_grid = steam_root / "userdata" / "222" / "config" / "grid"
            u1_grid.mkdir(parents=True)
            u2_grid.mkdir(parents=True)
            (steam_root / "config").mkdir(parents=True)
            exe = root / "Game" / "vn.exe"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"MZ")

            aid, _, _ = register_non_steam_shortcut(
                app_name="MultiUserVN",
                exe_path=exe,
                proton_compat_name="GE-Proton10-4",
                steam_root=steam_root,
                user_id="222",
            )
            (u1_grid / f"{aid}p.png").write_bytes(b"PNG1")
            (u2_grid / f"{aid}p.png").write_bytes(b"PNG2")

            cnt, appids = unregister_non_steam_shortcut(exe_path=exe, steam_root=steam_root)
            self.assertEqual(cnt, 1)
            self.assertIn(aid, appids)
            self.assertFalse((u1_grid / f"{aid}p.png").exists())
            self.assertFalse((u2_grid / f"{aid}p.png").exists())

    def test_single_line_tvdf_compat_mapping_insert_and_remove(self) -> None:
        from galgame_manager.core.steam import (
            remove_compat_tool_mapping_text,
            update_compat_tool_mapping_text,
        )

        # Single-line empty CompatToolMapping block must keep braces balanced on insert
        single_empty = (
            '"InstallConfigStore" { "Software" { "Valve" { "Steam" { "CompatToolMapping" {} } } } }\n'
        )
        updated = update_compat_tool_mapping_text(single_empty, 2500000001, "GE-Proton11-1")
        self.assertIn('"CompatToolMapping" {\n', updated)
        self.assertIn('"2500000001"', updated)
        self.assertIn('"GE-Proton11-1"', updated)
        self.assertEqual(updated.count("{"), updated.count("}"))

        # Inline child on the same line as `{` must not strip parent `{` when replaced or removed
        inline_child = (
            '"InstallConfigStore" { "Software" { "Valve" { "Steam" { '
            '"CompatToolMapping" { "2500000001" { "name" "proton_9" } } } } } }\n'
        )
        replaced = update_compat_tool_mapping_text(inline_child, 2500000001, "GE-Proton11-2")
        self.assertIn('"CompatToolMapping" {', replaced)
        self.assertIn('"GE-Proton11-2"', replaced)
        self.assertEqual(replaced.count("{"), replaced.count("}"))

        removed = remove_compat_tool_mapping_text(inline_child, 2500000001)
        self.assertIn('"CompatToolMapping" {', removed)
        self.assertNotIn("2500000001", removed)
        self.assertEqual(removed.count("{"), removed.count("}"))


if __name__ == "__main__":
    unittest.main()
