"""Tests for Steam library discovery, CuNNy Steam launcher, local cover, and hover UI."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from galgame_manager.core.cunny import CUNNY_STEAM_LAUNCHER_NAME, ensure_cunny_steam_launcher
from galgame_manager.core.library import GameLibrary, delete_managed_game, import_steam_game
from galgame_manager.core.models import ManagedGame
from galgame_manager.core.steam import (
    apply_cunny_launcher_to_launch_options,
    build_launch_options,
    compute_steam_rungameid,
    discover_installed_steam_games,
    discover_steam_library_folders,
    find_steam_game_preview_images,
    has_cunny_launcher,
    read_steam_app_launch_options,
    read_steam_playtime_map,
    update_localconfig_launch_options_text,
    update_steam_app_launch_options,
)

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "galgame_manager"


def _make_fake_steam_root(base: Path) -> tuple[Path, Path]:
    """Create a minimal Steam root with a second library folder, appmanifests, and localconfig.vdf."""
    steam_root = base / "steam"
    steamapps = steam_root / "steamapps"
    common = steamapps / "common"
    (common / "SakuraNoToki").mkdir(parents=True, exist_ok=True)
    (common / "SakuraNoToki" / "SakuraNoToki.exe").write_bytes(b"MZ")
    (common / "Proton - Experimental").mkdir(parents=True, exist_ok=True)

    extra_lib = base / "extra_steam_lib"
    (extra_lib / "steamapps" / "common" / "Aokana").mkdir(parents=True, exist_ok=True)
    (extra_lib / "steamapps" / "common" / "Aokana" / "Aokana.exe").write_bytes(b"MZ")

    libraryfolders_vdf = (
        '"libraryfolders"\n'
        "{\n"
        '\t"0"\n'
        "\t{\n"
        f'\t\t"path"\t\t"{steam_root}"\n'
        "\t}\n"
        '\t"1"\n'
        "\t{\n"
        f'\t\t"path"\t\t"{extra_lib}"\n'
        "\t}\n"
        "}\n"
    )
    (steamapps / "libraryfolders.vdf").write_text(libraryfolders_vdf, encoding="utf-8")

    # Regular Steam game in primary library
    (steamapps / "appmanifest_123456.acf").write_text(
        '"AppState"\n'
        "{\n"
        '\t"appid"\t\t"123456"\n'
        '\t"name"\t\t"Sakura no Toki"\n'
        '\t"installdir"\t\t"SakuraNoToki"\n'
        "}\n",
        encoding="utf-8",
    )
    # Proton tool that must be filtered out
    (steamapps / "appmanifest_1493710.acf").write_text(
        '"AppState"\n'
        "{\n"
        '\t"appid"\t\t"1493710"\n'
        '\t"name"\t\t"Proton - Experimental"\n'
        '\t"installdir"\t\t"Proton - Experimental"\n'
        "}\n",
        encoding="utf-8",
    )
    # Regular Steam game in secondary library
    (extra_lib / "steamapps" / "appmanifest_789012.acf").write_text(
        '"AppState"\n'
        "{\n"
        '\t"appid"\t\t"789012"\n'
        '\t"name"\t\t"Aokana"\n'
        '\t"installdir"\t\t"Aokana"\n'
        "}\n",
        encoding="utf-8",
    )

    # Artwork in appcache/librarycache
    libcache = steam_root / "appcache" / "librarycache"
    libcache.mkdir(parents=True, exist_ok=True)
    (libcache / "123456_library_600x900.jpg").write_bytes(b"\xff\xd8\xff\xd9")
    (libcache / "123456_header.jpg").write_bytes(b"\xff\xd8\xff\xd9")
    (libcache / "123456_library_hero.jpg").write_bytes(b"\xff\xd8\xff\xd9")

    # Steam userdata localconfig.vdf with playtime and LaunchOptions
    cfg_dir = steam_root / "userdata" / "10001" / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    localconfig = (
        '"UserLocalConfigStore"\n'
        "{\n"
        '\t"Software"\n'
        "\t{\n"
        '\t\t"Valve"\n'
        "\t\t{\n"
        '\t\t\t"Steam"\n'
        "\t\t\t{\n"
        '\t\t\t\t"apps"\n'
        "\t\t\t\t{\n"
        '\t\t\t\t\t"123456"\n'
        "\t\t\t\t\t{\n"
        '\t\t\t\t\t\t"LastPlayed"\t\t"1735000000"\n'
        '\t\t\t\t\t\t"Playtime"\t\t"420"\n'
        '\t\t\t\t\t\t"Playtime2wks"\t\t"90"\n'
        '\t\t\t\t\t\t"LaunchOptions"\t\t"LANG=ja_JP.UTF-8 %command%"\n'
        "\t\t\t\t\t}\n"
        "\t\t\t\t}\n"
        "\t\t\t}\n"
        "\t\t}\n"
        "\t}\n"
        "}\n"
    )
    (cfg_dir / "localconfig.vdf").write_text(localconfig, encoding="utf-8")
    return steam_root, extra_lib


class SteamIntegrationAndHoverTests(unittest.TestCase):
    def test_discover_steam_libraries_games_and_playtime(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            steam_root, extra_lib = _make_fake_steam_root(Path(td))
            libs = discover_steam_library_folders(steam_root)
            self.assertEqual(len(libs), 2)
            self.assertIn(steam_root.resolve(), [p.resolve() for p in libs])
            self.assertIn(extra_lib.resolve(), [p.resolve() for p in libs])

            playtime_map = read_steam_playtime_map(steam_root)
            self.assertIn(123456, playtime_map)
            self.assertEqual(playtime_map[123456].playtime_minutes, 420)
            self.assertEqual(playtime_map[123456].playtime_2weeks_minutes, 90)
            self.assertEqual(playtime_map[123456].last_played, 1735000000)

            games = discover_installed_steam_games(steam_root)
            appids = {g.appid for g in games}
            self.assertEqual(appids, {123456, 789012})
            self.assertNotIn(1493710, appids)

            by_id = {g.appid: g for g in games}
            self.assertEqual(by_id[123456].playtime_minutes, 420)
            self.assertEqual(by_id[123456].playtime_2weeks_minutes, 90)
            self.assertIsNotNone(by_id[123456].cover_portrait)
            self.assertTrue(str(by_id[123456].cover_portrait).endswith("123456_library_600x900.jpg"))
            self.assertIsNotNone(by_id[123456].header_image)
            self.assertTrue(str(by_id[123456].header_image).endswith("123456_library_hero.jpg"))

            previews = find_steam_game_preview_images(
                steam_appid=123456,
                is_native_steam=True,
                steam_root=steam_root,
            )
            self.assertGreaterEqual(len(previews), 2)

            # Hashed librarycache subdir containing library_hero_blur.jpg must never pick the blur asset.
            libcache = steam_root / "appcache" / "librarycache"
            sub_hero = libcache / "1424660" / "000aaa"
            sub_header = libcache / "1424660" / "111bbb"
            sub_cap = libcache / "1424660" / "222ccc"
            sub_hero.mkdir(parents=True, exist_ok=True)
            sub_header.mkdir(parents=True, exist_ok=True)
            sub_cap.mkdir(parents=True, exist_ok=True)
            (sub_hero / "library_hero_blur.jpg").write_bytes(b"\xff\xd8\xff\xd9")
            (sub_hero / "library_hero.jpg").write_bytes(b"\xff\xd8\xff\xd9")
            (sub_header / "library_header.jpg").write_bytes(b"\xff\xd8\xff\xd9")
            (sub_cap / "library_capsule.jpg").write_bytes(b"\xff\xd8\xff\xd9")

            ep4_previews = find_steam_game_preview_images(
                steam_appid=1424660,
                is_native_steam=True,
                steam_root=steam_root,
            )
            # Only wide landscape assets (hero/header) are included; blur and portrait capsule are excluded.
            self.assertEqual(
                [p.name for p in ep4_previews],
                ["library_hero.jpg", "library_header.jpg"],
            )
            self.assertFalse(any("blur" in p.name.lower() for p in ep4_previews))

            # Portrait fallback cover_path (height > width) must never appear in hover preview images.
            portrait_png = (
                b"\x89PNG\r\n\x1a\n"
                + (13).to_bytes(4, "big")
                + b"IHDR"
                + (600).to_bytes(4, "big")
                + (900).to_bytes(4, "big")
                + b"\x08\x02\x00\x00\x00\x00\x00\x00\x00"
            )
            portrait_file = Path(td) / "portrait_cover.png"
            portrait_file.write_bytes(portrait_png)
            no_wide_previews = find_steam_game_preview_images(
                steam_appid=999999,
                is_native_steam=False,
                cover_path=str(portrait_file),
                steam_root=steam_root,
            )
            self.assertEqual(no_wide_previews, [])

    def test_vndb_and_steam_store_preview_priority_and_cache(self) -> None:
        import json

        from galgame_manager.core.metadata import (
            VndbScreenshot,
            ensure_landscape_previews_cached,
            fetch_steam_store_screenshot_urls,
            select_vndb_landscape_screenshot_urls,
        )

        def _png_stub(w: int, h: int) -> bytes:
            return (
                b"\x89PNG\r\n\x1a\n"
                + (13).to_bytes(4, "big")
                + b"IHDR"
                + w.to_bytes(4, "big")
                + h.to_bytes(4, "big")
                + b"\x08\x02\x00\x00\x00\x00\x00\x00\x00"
            )

        # 1. VNDB screenshot selector: landscape safe-first sorted by resolution, excluding portrait.
        shots = [
            VndbScreenshot(url="https://t.vndb.org/sf/portrait.jpg", width=600, height=900, sexual=0.0, violence=0.0),
            VndbScreenshot(url="https://t.vndb.org/sf/nsfw_hd.jpg", width=1920, height=1080, sexual=2.0, violence=0.0),
            VndbScreenshot(url="https://t.vndb.org/sf/safe_sd.jpg", width=1280, height=720, sexual=0.0, violence=0.0),
            VndbScreenshot(url="https://t.vndb.org/sf/safe_hd.jpg", width=1920, height=1080, sexual=0.0, violence=0.0),
        ]
        selected = select_vndb_landscape_screenshot_urls(shots, max_count=4)
        self.assertEqual(
            selected,
            [
                "https://t.vndb.org/sf/safe_hd.jpg",
                "https://t.vndb.org/sf/safe_sd.jpg",
                "https://t.vndb.org/sf/nsfw_hd.jpg",
            ],
        )

        # 2. Steam Store official screenshot API parser.
        class _FakeResp:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            def read(self, n: int = -1) -> bytes:
                return self._payload if n < 0 else self._payload[:n]

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        store_json = json.dumps(
            {
                "1424660": {
                    "success": True,
                    "data": {
                        "screenshots": [
                            {"path_full": "https://cdn.example/store_1.jpg"},
                            {"path_thumbnail": "https://cdn.example/store_2.jpg"},
                        ]
                    },
                }
            }
        ).encode("utf-8")
        store_urls = fetch_steam_store_screenshot_urls(
            1424660,
            opener=lambda _req, _t: _FakeResp(store_json),
            max_count=4,
        )
        self.assertEqual(
            store_urls,
            ["https://cdn.example/store_1.jpg", "https://cdn.example/store_2.jpg"],
        )

        # 3. Cache downloader filters out portrait images and serves repeated calls from disk.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache_dir = root / "previews"
            fetch_calls: list[str] = []

            def _img_opener(req, _t):
                fetch_calls.append(req.full_url)
                if "portrait" in req.full_url:
                    return _FakeResp(_png_stub(600, 900))
                return _FakeResp(_png_stub(1280, 720))

            cached = ensure_landscape_previews_cached(
                [
                    "https://t.vndb.org/sf/portrait.png",
                    "https://t.vndb.org/sf/vndb_1.png",
                    "https://cdn.example/store_1.png",
                ],
                cache_root=cache_dir,
                opener=_img_opener,
                max_images=4,
            )
            self.assertEqual(len(cached), 2)
            self.assertTrue(all(p.is_file() and p.suffix == ".png" for p in cached))
            self.assertEqual(len(fetch_calls), 3)

            # Second call hits disk cache with zero network requests.
            cached_again = ensure_landscape_previews_cached(
                ["https://t.vndb.org/sf/vndb_1.png", "https://cdn.example/store_1.png"],
                cache_root=cache_dir,
                opener=_img_opener,
                max_images=4,
            )
            self.assertEqual(cached_again, cached)
            self.assertEqual(len(fetch_calls), 3)

            # 4. Priority order: VNDB/Store preferred_images FIRST, then gameplay screenshots,
            #    ignoring Steam librarycache hero/header when screenshots exist.
            steam_root, _ = _make_fake_steam_root(root / "steam")
            ss_dir = steam_root / "userdata" / "10001" / "760" / "remote" / "123456" / "screenshots"
            ss_dir.mkdir(parents=True, exist_ok=True)
            gameplay_shot = ss_dir / "20261231_1.png"
            gameplay_shot.write_bytes(_png_stub(1920, 1080))

            ordered = find_steam_game_preview_images(
                steam_appid=123456,
                is_native_steam=True,
                preferred_images=cached,
                steam_root=steam_root,
                max_images=6,
            )
            self.assertEqual(
                [p.resolve() for p in ordered],
                [cached[0].resolve(), cached[1].resolve(), gameplay_shot.resolve()],
            )

    def test_cunny_steam_launcher_and_launch_options(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_xdg = os.environ.get("XDG_DATA_HOME")
            os.environ["XDG_DATA_HOME"] = td
            try:
                launcher = ensure_cunny_steam_launcher()
                self.assertTrue(launcher.is_file())
                self.assertEqual(launcher.name, CUNNY_STEAM_LAUNCHER_NAME)
                self.assertTrue(os.access(launcher, os.X_OK))

                # Native Steam app launch options update
                opts = apply_cunny_launcher_to_launch_options(
                    "LANG=ja_JP.UTF-8 %command%", launcher, "steam-123456"
                )
                self.assertTrue(has_cunny_launcher(opts, launcher, "steam-123456"))
                self.assertIn("%command%", opts)
                self.assertIn("LANG=ja_JP.UTF-8", opts)
                # Idempotent re-application
                opts2 = apply_cunny_launcher_to_launch_options(opts, launcher, "steam-123456")
                self.assertEqual(opts, opts2)

                # Non-Steam shortcut launch options via build_launch_options
                non_steam_opts = build_launch_options(
                    japanese_locale=True,
                    cunny_launcher=launcher,
                    game_id="my-vn-01",
                )
                self.assertTrue(has_cunny_launcher(non_steam_opts, launcher, "my-vn-01"))
                self.assertIn("%command%", non_steam_opts)
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_xdg

    def test_localconfig_launch_options_update_and_rungameid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            steam_root, _ = _make_fake_steam_root(Path(td))
            launcher = Path(td) / "gm-cunny-launch"
            launcher.write_text("#!/usr/bin/env python3\n", encoding="utf-8")

            existing = read_steam_app_launch_options(123456, steam_root=steam_root)
            self.assertEqual(existing, "LANG=ja_JP.UTF-8 %command%")

            new_opts = apply_cunny_launcher_to_launch_options(existing, launcher, "steam-123456")
            changed = update_steam_app_launch_options(123456, new_opts, steam_root=steam_root)
            self.assertTrue(changed)
            self.assertEqual(read_steam_app_launch_options(123456, steam_root=steam_root), new_opts)

            # App missing from localconfig.vdf gets inserted cleanly
            new_opts_2 = apply_cunny_launcher_to_launch_options("", launcher, "steam-789012")
            changed_2 = update_steam_app_launch_options(789012, new_opts_2, steam_root=steam_root)
            self.assertTrue(changed_2)
            self.assertEqual(read_steam_app_launch_options(789012, steam_root=steam_root), new_opts_2)

            # Pure text helper sanity check
            raw = '"UserLocalConfigStore"\n{\n\t"Software"\n\t{\n\t\t"Valve"\n\t\t{\n\t\t\t"Steam"\n\t\t\t{\n\t\t\t\t"apps"\n\t\t\t\t{\n\t\t\t\t}\n\t\t\t}\n\t\t}\n\t}\n}\n'
            updated_raw = update_localconfig_launch_options_text(raw, 555, "FOO=1 %command%")
            self.assertIn('"555"', updated_raw)
            self.assertIn('"LaunchOptions"', updated_raw)

            # Rungameid calculations
            self.assertEqual(compute_steam_rungameid(123456, is_native_steam=True), "123456")
            non_steam_id = 0x80001234
            expected_non_steam = str(((non_steam_id & 0xFFFFFFFF) << 32) | 0x02000000)
            self.assertEqual(compute_steam_rungameid(non_steam_id, is_native_steam=False), expected_non_steam)

    def test_import_and_delete_steam_game_preserves_original_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            steam_root, _ = _make_fake_steam_root(base)
            compat_dir = steam_root / "steamapps" / "compatdata" / "123456"
            compat_dir.mkdir(parents=True, exist_ok=True)
            (compat_dir / "pfx.marker").write_text("keep", encoding="utf-8")

            lib_file = base / "library.json"
            library = GameLibrary(path=lib_file)

            discovered = discover_installed_steam_games(steam_root)
            target = next(g for g in discovered if g.appid == 123456)
            orig_dir = Path(target.install_dir)
            self.assertTrue(orig_dir.is_dir())

            game = import_steam_game(library, target, steam_root=steam_root)
            self.assertTrue(game.is_steam_game)
            self.assertTrue(game.is_native_steam_game)
            # Original files stay in place and are NOT moved into ~/Documents/Galgame
            self.assertEqual(Path(game.game_dir).resolve(), orig_dir.resolve())
            self.assertEqual(game.steam_appid, 123456)

            # Re-importing the same Steam game returns existing record instead of duplicating
            game_again = import_steam_game(library, target, steam_root=steam_root)
            self.assertEqual(game_again.game_id, game.game_id)
            self.assertEqual(len(library.list_games()), 1)

            # Assign a local custom cover inside data_dir()/covers and test cover_for priority
            old_xdg = os.environ.get("XDG_DATA_HOME")
            os.environ["XDG_DATA_HOME"] = str(base / "xdg_data")
            try:
                covers_dir = base / "xdg_data" / "Galgame_Manager" / "covers"
                covers_dir.mkdir(parents=True, exist_ok=True)
                custom_cover = covers_dir / "custom_test.png"
                custom_cover.write_bytes(b"\x89PNG\r\n\x1a\n")
                game.custom_cover = str(custom_cover)
                self.assertEqual(game.cover_for("zh", strict=True), str(custom_cover))
                self.assertEqual(game.cover_for("ja", strict=False), str(custom_cover))

                # Removing a Steam-imported game MUST NOT delete install_dir or Steam compatdata
                res = delete_managed_game(library, game, steam_root=steam_root, restart_steam=False)
                self.assertEqual(library.list_games(), [])
                self.assertEqual(res.errors, [])
                self.assertTrue(orig_dir.is_dir(), "Steam game install_dir must never be deleted")
                self.assertTrue((orig_dir / "SakuraNoToki.exe").is_file())
                self.assertTrue((compat_dir / "pfx.marker").is_file(), "Steam compatdata must never be deleted")
                self.assertFalse(custom_cover.exists(), "Unshared local custom cover should be cleaned up")
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_xdg

    def test_main_window_ui_invariants_for_hover_menu_and_steam_launch(self) -> None:
        mw_txt = (SRC_ROOT / "gui" / "main_window.py").read_text(encoding="utf-8")
        # Old tooltip box on level-1 game cards must be removed
        self.assertNotIn("self.setToolTip(disp_title)", mw_txt)
        # New hover preview popup, zoom animation, right-click menu, local cover, and Steam launch worker
        self.assertIn("class _GameHoverPreviewPopup", mw_txt)
        self.assertIn("QVariantAnimation", mw_txt)
        self.assertIn("context_menu_requested", mw_txt)
        self.assertIn('"btn_lib_local_cover"', mw_txt)
        self.assertIn("class AddGameDialog", mw_txt)
        self.assertIn("class _SteamLaunchWorker", mw_txt)
        self.assertIn("compute_steam_rungameid", mw_txt)
        self.assertIn("launch_via_steam", mw_txt)

    def test_read_steam_playtime_map_includes_disconnected_playtime(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            steam_root = Path(td)
            cfg_dir = steam_root / "userdata" / "10001" / "config"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            vdf_text = """"UserLocalConfigStore"
{
\t"Software"
\t{
\t\t"Valve"
\t\t{
\t\t\t"Steam"
\t\t\t{
\t\t\t\t"apps"
\t\t\t\t{
\t\t\t\t\t"111111"
\t\t\t\t\t{
\t\t\t\t\t\t"Playtime" "30"
\t\t\t\t\t\t"PlaytimeDisconnected" "45"
\t\t\t\t\t\t"Playtime2wks" "15"
\t\t\t\t\t}
\t\t\t\t\t"222222"
\t\t\t\t\t{
\t\t\t\t\t\t"Playtime" "0"
\t\t\t\t\t\t"PlaytimeDisconnected" "90"
\t\t\t\t\t}
\t\t\t\t}
\t\t\t}
\t\t}
\t}
}
"""
            (cfg_dir / "localconfig.vdf").write_text(vdf_text, encoding="utf-8")
            pt_map = read_steam_playtime_map(steam_root)
            self.assertEqual(pt_map[111111].playtime_minutes, 75)
            self.assertEqual(pt_map[111111].playtime_2weeks_minutes, 15)
            self.assertEqual(pt_map[222222].playtime_minutes, 90)
            self.assertEqual(pt_map[222222].playtime_2weeks_minutes, 0)

    def test_import_steam_game_prewires_cunny_launch_options_without_restart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            steam_root = base / "steam"
            apps_dir = steam_root / "steamapps"
            common_dir = apps_dir / "common" / "PrewireVN"
            common_dir.mkdir(parents=True, exist_ok=True)
            (common_dir / "PrewireVN.exe").write_bytes(b"MZ")
            (apps_dir / "appmanifest_777888.acf").write_text(
                '"AppState"\n{\n\t"appid" "777888"\n\t"name" "Prewire VN"\n\t"installdir" "PrewireVN"\n}\n',
                encoding="utf-8",
            )
            cfg_dir = steam_root / "userdata" / "10001" / "config"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "localconfig.vdf").write_text(
                '"UserLocalConfigStore"\n{\n\t"Software"\n\t{\n\t\t"Valve"\n\t\t{\n\t\t\t"Steam"\n\t\t\t{\n\t\t\t\t"apps"\n\t\t\t\t{\n\t\t\t\t\t"777888"\n\t\t\t\t\t{\n\t\t\t\t\t\t"LaunchOptions" ""\n\t\t\t\t\t}\n\t\t\t\t}\n\t\t\t}\n\t\t}\n\t}\n}\n',
                encoding="utf-8",
            )
            library = GameLibrary(path=base / "library.json")
            discovered = discover_installed_steam_games(steam_root)
            target = next(g for g in discovered if g.appid == 777888)
            game = import_steam_game(library, target, steam_root=steam_root)
            launch_opts = read_steam_app_launch_options(777888, steam_root=steam_root)
            self.assertIn(game.game_id, launch_opts)
            self.assertIn("%command%", launch_opts)

    def test_turn2_hover_popup_zoom_visibility_vndb_and_no_steam_restart_invariants(self) -> None:
        mw_txt = (SRC_ROOT / "gui" / "main_window.py").read_text(encoding="utf-8")
        app_txt = (SRC_ROOT / "gui" / "app.py").read_text(encoding="utf-8")

        # 1. 0.3-second hover delay
        self.assertIn("self._hover_show_timer.setInterval(300)", mw_txt)
        # 2. Whole-card zoom via _GameCardSlot (not inner wallpaper zoom) and 6 edge-aligned cards per row
        self.assertIn("class _GameCardSlot", mw_txt)
        self.assertIn("MAX_COLS = 6", mw_txt)
        self.assertIn("def set_slot_geometry(", mw_txt)
        self.assertNotIn("def set_zoom(", mw_txt)
        # 3. In-window overlay hover popup with standard 336px width and auto-hiding window-edge overlay scrollbar
        self.assertIn("card.mapTo(host, QPoint(0, 0))", mw_txt)
        self.assertIn("slot.mapTo(host, QPoint(0, 0))", mw_txt)
        self.assertIn("self.setFixedSize(pw, ph)", mw_txt)
        self.assertIn("pw = self.POPUP_WIDTH", mw_txt)
        self.assertIn("anchor_center_y = anchor_rect.top() + anchor_rect.height() / 2.0", mw_txt)
        self.assertIn("if (ph - anchor_rect.height()) % 2 != 0:", mw_txt)
        self.assertIn("self._overlay_vbar = QScrollBar(Qt.Orientation.Vertical, self._overlay_host)", mw_txt)
        self.assertIn("self.cover_grid = _DropCoverScrollArea(overlay_parent=self.centralWidget())", mw_txt)
        self.assertIn("self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)", mw_txt)
        self.assertIn("def _hide_overlay_scrollbar(self) -> None:", mw_txt)
        self.assertIn("QWidget#hoverPreviewWindow", app_txt)
        # 4. Reliable card click right after Steam import
        self.assertIn("def mousePressEvent(self, event) -> None:", mw_txt)
        self.assertIn("self.art.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)", mw_txt)
        # 5. Global launch settings in More menu + first-launch prompt + native Steam always uses Steam
        self.assertIn('("btn_lib_launch_settings", self._lib_launch_settings)', mw_txt)
        self.assertIn("def _prompt_launch_mode(", mw_txt)
        self.assertIn("def _lib_launch_settings(", mw_txt)
        self.assertIn("if not game.is_native_steam_game and self._game_settings.launch_mode not in (", mw_txt)
        self.assertIn("if not game.is_native_steam_game and self._game_settings.launch_mode == LAUNCH_MODE_LOCAL:", mw_txt)
        # 5b. Immediate hover hide on leave/switch + header auto-hiding status label + Proton dir fallback to game_dir
        self.assertIn("if self._hover_card is card or self._hover_popup.isVisible():", mw_txt)
        self.assertIn("self.lbl_header_status = QLabel", mw_txt)
        self.assertIn("self._status_hide_timer.setInterval(4500)", mw_txt)
        self.assertNotIn("self.lbl_lib_status", mw_txt)
        self.assertNotIn("self.lbl_detail_status", mw_txt)
        self.assertIn("QLabel#headerStatusHint", app_txt)
        self.assertIn('"steam_launch_vdf_pending"', mw_txt)
        cunny_run_txt = (SRC_ROOT / "cunny_bin" / "cunny-run").read_text(encoding="utf-8")
        self.assertIn("*steam-runtime*|*ubuntu12_32*|*ubuntu12_64*", cunny_run_txt)
        cunny_py_txt = (SRC_ROOT / "core" / "cunny.py").read_text(encoding="utf-8")
        self.assertIn('"steam-runtime" not in p', cunny_py_txt)
        # 6. Local cover sync to Steam client without forcing restart
        self.assertIn("install_local_cover_to_steam_grid", mw_txt)
        self.assertIn('"local_cover_updated_steam_status"', mw_txt)
        # 7. Correct i18n placeholder keys for hover playtime and missing appid
        self.assertIn('tr("hover_playtime_recent", time=', mw_txt)
        self.assertIn('tr("hover_playtime_total", time=', mw_txt)
        self.assertNotIn('tr("hover_playtime_recent", hours=', mw_txt)
        self.assertNotIn('tr("hover_playtime_total", hours=', mw_txt)
        self.assertIn('tr("steam_launch_no_appid", name=', mw_txt)
        # 8. Steam-imported games fetch VNDB metadata while preserving Steam built-in cover
        self.assertIn("def _has_preserved_steam_cover(", mw_txt)
        self.assertIn("if portrait_path and not _has_preserved_steam_cover(g):", mw_txt)
        # 9. Level-2-only launch button sync via stacked-widget signals
        self.assertIn("self.pages.currentChanged.connect(", mw_txt)
        self.assertIn("self.library_pages.currentChanged.connect(", mw_txt)
        # 10. Never restart Steam when launching a game
        self.assertNotIn("steam_restart_guard", mw_txt)
        launch_start = mw_txt.index("def _lib_launch_game(self) -> None:")
        launch_end = mw_txt.index("def _lib_cunny_settings(self) -> None:", launch_start)
        launch_body = mw_txt[launch_start:launch_end]
        self.assertNotIn("_confirm_steam_restart", launch_body)
        self.assertNotIn("restart_steam", launch_body)

    def test_global_launch_mode_persists_in_game_settings(self) -> None:
        from galgame_manager.core.cunny import (
            LAUNCH_MODE_LOCAL,
            LAUNCH_MODE_STEAM,
            load_game_settings,
            save_game_settings,
        )

        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "settings.json"
            gs = load_game_settings(cfg)
            self.assertEqual(gs.launch_mode, "")

            gs.launch_mode = LAUNCH_MODE_LOCAL
            save_game_settings(gs, cfg)
            self.assertEqual(load_game_settings(cfg).launch_mode, LAUNCH_MODE_LOCAL)

            gs.launch_mode = LAUNCH_MODE_STEAM
            save_game_settings(gs, cfg)
            self.assertEqual(load_game_settings(cfg).launch_mode, LAUNCH_MODE_STEAM)

    def test_install_local_cover_syncs_to_steam_grid_and_cleans_stale_ext(self) -> None:
        from galgame_manager.core.steam_artwork import (
            encode_rgba_png,
            install_local_cover_to_steam_grid,
        )

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            steam_root = base / "steam"
            grid_dir = steam_root / "userdata" / "10001" / "config" / "grid"
            grid_dir.mkdir(parents=True, exist_ok=True)
            stale_jpg = grid_dir / "123456p.jpg"
            stale_jpg.write_bytes(b"stale")

            local_png = base / "custom_cover.png"
            local_png.write_bytes(encode_rgba_png(4, 6, [b"\x10\x20\x30\xff" * 4] * 6))

            written = install_local_cover_to_steam_grid(
                123456, local_png, steam_root=steam_root, user_id="10001"
            )
            self.assertIsNotNone(written)
            assert written is not None
            self.assertEqual(written.name, "123456p.png")
            self.assertTrue(written.is_file())
            self.assertFalse(stale_jpg.exists())

    def test_steam_imported_games_persist_across_reinstall(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            steam_root = base / "steam"
            games_root = base / "Documents_Galgame"
            games_root.mkdir(parents=True, exist_ok=True)
            backup_path = games_root / ".galgame_manager_steam_games.json"

            apps_dir = steam_root / "steamapps"
            common_dir = apps_dir / "common" / "PersistVN"
            common_dir.mkdir(parents=True, exist_ok=True)
            (common_dir / "PersistVN.exe").write_bytes(b"MZ")
            (apps_dir / "appmanifest_555666.acf").write_text(
                '"AppState"\n{\n\t"appid" "555666"\n\t"name" "Persist VN"\n\t"installdir" "PersistVN"\n}\n',
                encoding="utf-8",
            )

            lib_path = base / "app_data" / "library.json"
            library = GameLibrary(path=lib_path, steam_backup_path=backup_path)
            discovered = discover_installed_steam_games(steam_root)
            target = next(g for g in discovered if g.appid == 555666)
            game = import_steam_game(library, target, steam_root=steam_root)
            library.update_game(game.game_id, lambda g: setattr(g, "launch_mode", "local") or True)
            self.assertTrue(backup_path.is_file())

            # Simulate uninstalling the app (removing app_data/library.json) and reinstalling
            lib_path.unlink()
            reinstalled_lib = GameLibrary(path=lib_path, steam_backup_path=backup_path)
            self.assertEqual(reinstalled_lib.list_games(), [])

            restored = reinstalled_lib.discover_installed_games(
                games_root=games_root, steam_root=steam_root
            )
            self.assertEqual(len(restored), 1)
            self.assertEqual(restored[0].steam_appid, 555666)
            self.assertEqual(restored[0].launch_mode, "local")
            self.assertEqual(len(reinstalled_lib.list_games()), 1)

            # Explicitly removing the Steam game updates the persistent backup too
            reinstalled_lib.remove(restored[0].game_id)
            lib_path.unlink()
            reinstalled_lib2 = GameLibrary(path=lib_path, steam_backup_path=backup_path)
            restored2 = reinstalled_lib2.discover_installed_games(
                games_root=games_root, steam_root=steam_root
            )
            self.assertEqual(restored2, [])

    def test_vndb_steam_appid_lookup_and_main_japanese_title_priority(self) -> None:
        import io
        import json

        from galgame_manager.core.metadata import query_vndb_by_steam_appid

        captured: dict[str, object] = {}

        def _fake_opener(req, _timeout):
            captured["url"] = req.full_url
            captured["payload"] = json.loads(req.data.decode("utf-8"))
            resp_body = json.dumps(
                {
                    "results": [
                        {
                            "id": "v32920",
                            "title": "9-nine-:NewEpisode",
                            "alttitle": "9-nine- Shinshou",
                            "olang": "ja",
                            "released": "2021-04-23",
                            "titles": [
                                {"lang": "zh-Hans", "title": "9-nine- CN", "official": True, "main": False},
                                {"lang": "ja", "title": "9-nine- Alt", "official": True, "main": False},
                                {"lang": "ja", "title": "9-nine- MainJP", "official": True, "main": True},
                                {"lang": "en", "title": "9-nine-:NewEpisode", "official": True, "main": False},
                            ],
                            "developers": [{"name": "Palette", "original": "Palette"}],
                        }
                    ]
                }
            ).encode("utf-8")
            return io.BytesIO(resp_body)

        matches = query_vndb_by_steam_appid(2088570, lang="ja", opener=_fake_opener)
        self.assertEqual(len(matches), 1)
        payload = captured["payload"]
        assert isinstance(payload, dict)
        self.assertEqual(payload["filters"], ["release", "=", ["extlink", "=", ["steam", "2088570"]]])
        self.assertEqual(matches[0].score, 1.0)
        self.assertEqual(matches[0].titles.get("ja"), "9-nine- MainJP")
        self.assertEqual(matches[0].titles.get("zh"), "9-nine- CN")
        self.assertEqual(matches[0].titles.get("en"), "9-nine-:NewEpisode")

    def test_turn6_full_bleed_card_hover_typography_and_ja_title_refresh_invariants(self) -> None:
        mw_txt = (SRC_ROOT / "gui" / "main_window.py").read_text(encoding="utf-8")
        app_txt = (SRC_ROOT / "gui" / "app.py").read_text(encoding="utf-8")

        # 1. Full-bleed rounded Level-1 card without bottom title label, no blue hover border, with sheen and 16:9 center-crop
        self.assertNotIn("self.lbl_title", mw_txt)
        self.assertNotIn("gameCardTitle", app_txt)
        self.assertIn("CORNER_RADIUS = 10.0", mw_txt)
        art_start = mw_txt.index("class _PortraitCoverArt(QWidget):")
        art_end = mw_txt.index("class _GameCoverCard(QFrame):", art_start)
        art_body = mw_txt[art_start:art_end]
        self.assertIn("KeepAspectRatioByExpanding", art_body)
        self.assertNotIn("ratio <= 1.15", art_body)
        self.assertNotIn("#0969da", art_body)
        self.assertIn("set_hover_progress", art_body)

        # 2. Hover preview popup: no divider, adaptive title height, full 16:9 image, unified playtime text
        self.assertNotIn("hoverPreviewDivider", mw_txt)
        self.assertNotIn("hoverPreviewDivider", app_txt)
        self.assertNotIn("hoverPreviewSection", mw_txt)
        self.assertNotIn("hoverPreviewSection", app_txt)
        self.assertIn("self._lbl_title.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)", mw_txt)
        self.assertIn("self._lbl_playtime = QLabel()", mw_txt)
        self.assertIn("full_16_9_h = int(round(inner_w * 9.0 / 16.0))", mw_txt)
        self.assertIn("font-size: 14px;", app_txt)
        self.assertIn("font-size: 13px;", app_txt)
        self.assertIn("background-color: #ffffff;", app_txt)

        # 3. Japanese title refresh + Steam AppID VNDB lookup
        self.assertIn("query_vndb_by_steam_appid(", mw_txt)
        self.assertIn('not bool((game.titles.get(cur_lang) or "").strip())', mw_txt)

    def test_tracked_qthread_cleanup_prevents_deleted_worker_crash_on_detail_open(self) -> None:
        mw_txt = (SRC_ROOT / "gui" / "main_window.py").read_text(encoding="utf-8")

        # Safe helper handles deleted C++ QThread wrappers without raising RuntimeError
        self.assertIn("def _is_worker_running(", mw_txt)
        self.assertIn("except RuntimeError:", mw_txt)
        # Only _is_worker_running itself should call .isRunning() in main_window.py
        self.assertEqual(mw_txt.count(".isRunning()"), 1)
        # Finished cover worker clears self._lib_cover_worker so newly Steam-imported games open detail immediately
        self.assertIn("self._lib_cover_worker = None", mw_txt)
        self.assertIn('"_lib_cover_worker"', mw_txt)
        self.assertIn('"_proton_sync_worker"', mw_txt)

    def test_drop_cover_scroll_area_initializes_overlay_scrollbar_before_event_hooks(self) -> None:
        mw_txt = (SRC_ROOT / "gui" / "main_window.py").read_text(encoding="utf-8")
        cls_start = mw_txt.index("class _DropCoverScrollArea(QScrollArea):")
        cls_end = mw_txt.index("class _LargePortraitBanner(QFrame):", cls_start)
        cls_body = mw_txt[cls_start:cls_end]

        # Must not re-install an event filter on viewport() (QScrollArea already filters viewport events).
        self.assertNotIn("self.viewport().installEventFilter(self)", cls_body)
        # _overlay_vbar and _vbar_hide_timer must be initialized before setWidget and installEventFilter.
        vbar_pos = cls_body.index("self._overlay_vbar = QScrollBar(Qt.Orientation.Vertical, self._overlay_host)")
        timer_pos = cls_body.index("self._vbar_hide_timer = QTimer(self)")
        set_widget_pos = cls_body.index("self.setWidget(self._container)")
        install_filter_pos = cls_body.index("self._overlay_vbar.installEventFilter(self)")
        self.assertLess(vbar_pos, set_widget_pos)
        self.assertLess(timer_pos, set_widget_pos)
        self.assertLess(set_widget_pos, install_filter_pos)
        # eventFilter, viewportEvent, and hideEvent must safely guard _overlay_vbar.
        self.assertIn('overlay = getattr(self, "_overlay_vbar", None)', cls_body)
        self.assertIn("def viewportEvent(self, event) -> bool:", cls_body)
        self.assertIn("def hideEvent(self, event) -> None:", cls_body)

    def test_cunny_offline_cover_upscaler_weights_shaders_cache_and_wiring(self) -> None:
        import struct

        from galgame_manager.gui.cover_upscaler import (
            build_cunny_gl_shaders,
            load_cunny_4x16_weights,
            should_upscale_cover_file,
            upscaled_cover_cache_path,
            weights_file_path,
        )

        # 1. Bundled binary weights exist and decode to exact 4x16-NVL tensor shapes
        w_path = weights_file_path()
        self.assertTrue(w_path.is_file())
        weights = load_cunny_4x16_weights(w_path)
        expected_shapes = {
            "cin.weight": (16, 3, 3, 3),
            "cin.bias": (16,),
            "conv.0.weight": (16, 16, 3, 3),
            "conv.1.weight": (16, 16, 3, 3),
            "conv.2.weight": (16, 16, 3, 3),
            "conv.3.weight": (16, 16, 3, 3),
            "cout.weight": (12, 16, 3, 3),
            "cout.bias": (12,),
        }
        self.assertEqual(set(weights.keys()), set(expected_shapes.keys()))
        for name, shape in expected_shapes.items():
            actual_shape, vals = weights[name]
            self.assertEqual(actual_shape, shape)
            count = 1
            for d in shape:
                count *= d
            self.assertEqual(len(vals), count)

        # 2. Both desktop GLSL 330 core and GLES 300 es shader sets compile cleanly as text
        for gles, ver_hdr in ((False, "#version 330 core"), (True, "#version 300 es")):
            shaders = build_cunny_gl_shaders(weights, gles=gles)
            self.assertEqual(
                set(shaders.keys()),
                {"vert", "cin", "conv0", "conv1", "conv2", "conv3", "cout"},
            )
            for src in shaders.values():
                self.assertTrue(src.startswith(ver_hdr))
            self.assertIn("gl_VertexID", shaders["vert"])
            self.assertIn("texture(u_src, uv).rgb", shaders["cout"])

        # 3. All valid covers (including >900px like 1200x1800) are upscaled; tiny <16px or >4096px are skipped
        def _fake_png_header(w: int, h: int) -> bytes:
            return b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", w, h) + b"\x08\x06\x00\x00\x00"

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            p_600x900 = base / "cover_600x900.png"
            p_400x600 = base / "cover_400x600.png"
            p_tiny = base / "tiny_8x8.png"
            p_hi = base / "hi_1200x1800.png"
            p_huge = base / "huge_5000x5000.png"
            p_600x900.write_bytes(_fake_png_header(600, 900))
            p_400x600.write_bytes(_fake_png_header(400, 600))
            p_tiny.write_bytes(_fake_png_header(8, 8))
            p_hi.write_bytes(_fake_png_header(1200, 1800))
            p_huge.write_bytes(_fake_png_header(5000, 5000))

            self.assertTrue(should_upscale_cover_file(p_600x900))
            self.assertTrue(should_upscale_cover_file(p_400x600))
            self.assertTrue(should_upscale_cover_file(p_hi))
            self.assertFalse(should_upscale_cover_file(p_tiny))
            self.assertFalse(should_upscale_cover_file(p_huge))

            # 4. Deterministic cache path invalidates on content/size change
            cache_root = base / "cache"
            c1 = upscaled_cover_cache_path(p_600x900, cache_root=cache_root)
            c2 = upscaled_cover_cache_path(p_600x900, cache_root=cache_root)
            self.assertIsNotNone(c1)
            self.assertEqual(c1, c2)
            p_600x900.write_bytes(_fake_png_header(600, 900) + b"extra")
            c3 = upscaled_cover_cache_path(p_600x900, cache_root=cache_root)
            self.assertNotEqual(c1, c3)

        # 5. Static invariants: QOpenGLTexture + glUniform1i + "PNG" str + vec2 u_src_size and MainWindow wiring
        up_txt = (SRC_ROOT / "gui" / "cover_upscaler.py").read_text(encoding="utf-8")
        self.assertIn("QOpenGLTexture", up_txt)
        self.assertNotIn("rgba.mirrored(False, True)", up_txt)
        self.assertIn("fbo_out.toImage(False)", up_txt)
        self.assertIn('gl.glUniform1i(prog.uniformLocation("u_src"), 1)', up_txt)
        self.assertIn('out_img.save(buf, "PNG")', up_txt)
        self.assertNotIn('out_img.save(buf, b"PNG")', up_txt)
        self.assertIn("uniform vec2 u_src_size;", up_txt)
        self.assertNotIn("uniform ivec2 u_src_size;", up_txt)
        self.assertNotIn("glGenTextures", up_txt)
        self.assertNotIn("glTexImage2D", up_txt)

        mw_txt = (SRC_ROOT / "gui" / "main_window.py").read_text(encoding="utf-8")
        self.assertIn("from .cover_upscaler import CoverUpscaleQueue", mw_txt)
        self.assertIn("self._cover_upscaler = CoverUpscaleQueue(", mw_txt)
        self.assertIn("self._cover_upscaler.cleanup()", mw_txt)
        self.assertIn("cover_resolver=self._display_cover_path", mw_txt)
        self.assertIn("cover_path_override=disp_cover", mw_txt)

    def test_ensure_live_steam_launch_options_cef_and_vdf_fallback(self) -> None:
        from unittest import mock
        from galgame_manager.core import steam as steam_mod

        with tempfile.TemporaryDirectory() as td:
            steam_root, _ = _make_fake_steam_root(Path(td))
            launcher = Path(td) / "gm-cunny-launch"
            launcher.write_text("#!/usr/bin/env python3\n", encoding="utf-8")

            # Case 1: Live CEF available -> updates in-memory without touching localconfig.vdf
            before_vdf = read_steam_app_launch_options(123456, steam_root=steam_root)
            captured: list[tuple[int, str, bool]] = []

            def fake_set(aid: int, lo: str, *, is_native_steam: bool, port: int = 8080, timeout: float = 3.0) -> bool:
                captured.append((aid, lo, is_native_steam))
                return True

            with (
                mock.patch.object(steam_mod, "steam_cef_get_launch_options", return_value="LANG=ja_JP.UTF-8 %command%"),
                mock.patch.object(steam_mod, "steam_cef_set_launch_options", side_effect=fake_set),
            ):
                live_ready, wrote_vdf = steam_mod.ensure_live_steam_launch_options(
                    123456, launcher, "steam_123456", is_native_steam=True, steam_root=steam_root
                )
            self.assertTrue(live_ready)
            self.assertFalse(wrote_vdf)
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0][0], 123456)
            self.assertTrue(captured[0][2])
            self.assertTrue(has_cunny_launcher(captured[0][1], launcher, "steam_123456"))
            self.assertEqual(read_steam_app_launch_options(123456, steam_root=steam_root), before_vdf)

            # Case 2: CEF unavailable -> falls back to updating localconfig.vdf on disk
            with mock.patch.object(steam_mod, "steam_cef_get_launch_options", return_value=None):
                live_ready2, wrote_vdf2 = steam_mod.ensure_live_steam_launch_options(
                    123456, launcher, "steam_123456", is_native_steam=True, steam_root=steam_root
                )
            self.assertFalse(live_ready2)
            self.assertTrue(wrote_vdf2)
            after_vdf = read_steam_app_launch_options(123456, steam_root=steam_root)
            self.assertTrue(has_cunny_launcher(after_vdf, launcher, "steam_123456"))

    def test_local_playtime_tracking_and_live_steam_playtime_merge(self) -> None:
        from unittest import mock
        from galgame_manager.core import steam as steam_mod
        from galgame_manager.core.steam import SteamPlaytimeInfo

        g = ManagedGame(
            game_id="local_vn",
            name="Local VN",
            compat_dir="/tmp/compat",
            exe_path="/tmp/game.exe",
            proton_compat_name="proton_experimental",
            steam_appid=2787149075,
            playtime_minutes=99,  # Steam playtime must stay separate from local playtime
        )
        now_ts = 1800000000
        # Old session (>14 days ago): counts toward total, NOT 2-week recent
        g.record_local_session(30 * 60, finished_ts=now_ts - 20 * 86400)
        # Two short recent sessions accumulate seconds accurately (40s + 80s = 2m)
        g.record_local_session(40, finished_ts=now_ts - 3600)
        g.record_local_session(80, finished_ts=now_ts)
        self.assertEqual(g.local_playtime_minutes, 32)
        self.assertEqual(g.local_playtime_2weeks_minutes(now_ts=now_ts), 2)
        self.assertEqual(g.local_last_played, now_ts)
        # Steam playtime field remains untouched
        self.assertEqual(g.playtime_minutes, 99)

        # Live Steam CEF playtime enriches non-Steam shortcut playtime missed by localconfig.vdf
        with (
            mock.patch.object(steam_mod, "read_steam_playtime_map", return_value={}),
            mock.patch.object(steam_mod, "is_steam_running", return_value=True),
            mock.patch.object(
                steam_mod,
                "steam_cef_read_playtime_map",
                return_value={
                    2787149075: SteamPlaytimeInfo(
                        playtime_minutes=21, playtime_2weeks_minutes=0, last_played=now_ts
                    )
                },
            ),
        ):
            merged = steam_mod.read_live_steam_playtime_map([2787149075])
            self.assertIn(2787149075, merged)
            self.assertEqual(merged[2787149075].playtime_minutes, 21)

    def test_launch_options_compose_and_live_steam_compat_sync(self) -> None:
        from unittest import mock
        from galgame_manager.core import steam as steam_mod
        from galgame_manager.core.steam import (
            compose_game_launch_options,
            read_compat_tool_mappings,
            update_steam_compat_tool_mapping,
        )

        launcher = Path("/tmp/gm-cunny-launch")
        # Composes locale + WineD3D + custom env/args + CuNNy while preserving STEAM_COMPAT_DATA_PATH.
        composed = compose_game_launch_options(
            'STEAM_COMPAT_DATA_PATH="/srv/pfx" LANG=ja_JP.UTF-8 %command%',
            launcher_path=launcher,
            game_id="daitoshokan",
            launch_locale="zh_CN.UTF-8",
            wined3d_mode="on",
            custom_launch_options="PROTON_LOG=1 -windowed",
        )
        self.assertIn('STEAM_COMPAT_DATA_PATH="/srv/pfx"', composed)
        self.assertIn("HOST_LC_ALL=zh_CN.UTF-8", composed)
        self.assertIn("LANG=zh_CN.UTF-8", composed)
        self.assertNotIn("ja_JP.UTF-8", composed)
        self.assertIn("PROTON_USE_WINED3D=1", composed)
        self.assertIn("PROTON_LOG=1", composed)
        self.assertIn("gm-cunny-launch daitoshokan %command% -windowed", composed)

        # Clearing locale strips HOST_LC_ALL / LANG cleanly.
        cleared = compose_game_launch_options(
            composed,
            launcher_path=launcher,
            game_id="daitoshokan",
            launch_locale="",
            wined3d_mode="off",
            custom_launch_options="",
        )
        self.assertNotIn("HOST_LC_ALL", cleared)
        self.assertNotIn("LANG=", cleared)
        self.assertNotIn("PROTON_USE_WINED3D", cleared)
        self.assertIn("%command%", cleared)

        # Live compat tool sync prefers CEF SpecifyCompatTool, falling back to config.vdf on disk.
        with tempfile.TemporaryDirectory() as td:
            steam_root = Path(td) / "Steam"
            cfg_dir = steam_root / "config"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "config.vdf").write_text(
                '"InstallConfigStore"\n{\n\t"Software"\n\t{\n\t\t"Valve"\n\t\t{\n\t\t\t"Steam"\n\t\t\t{\n\t\t\t}\n\t\t}\n\t}\n}\n',
                encoding="utf-8",
            )
            calls: list[tuple[int, str]] = []
            with (
                mock.patch.object(steam_mod, "steam_cef_get_compat_tool", return_value="GE-Proton10-34"),
                mock.patch.object(
                    steam_mod,
                    "steam_cef_set_compat_tool",
                    side_effect=lambda aid, tool, **_kw: calls.append((aid, tool)) or True,
                ),
            ):
                live_ok, wrote = steam_mod.ensure_live_steam_compat_tool(
                    2378317053, "GE-Proton8-32", steam_root=steam_root
                )
            self.assertTrue(live_ok)
            self.assertFalse(wrote)
            self.assertEqual(calls, [(2378317053, "GE-Proton8-32")])

            with mock.patch.object(steam_mod, "steam_cef_get_compat_tool", return_value=None):
                live_ok2, wrote2 = steam_mod.ensure_live_steam_compat_tool(
                    2378317053, "GE-Proton8-32", steam_root=steam_root
                )
            self.assertFalse(live_ok2)
            self.assertTrue(wrote2)
            self.assertEqual(
                read_compat_tool_mappings(steam_root).get(2378317053),
                "GE-Proton8-32",
            )
            self.assertTrue(update_steam_compat_tool_mapping(2378317053, "", steam_root=steam_root))
            self.assertNotIn(2378317053, read_compat_tool_mappings(steam_root))

    def test_ge_proton_downloader_plan_skip_extract_and_traversal_guard(self) -> None:
        import io
        import json
        import tarfile
        from galgame_manager.core.proton_downloader import (
            DEFAULT_GE_PROTON_TARGETS,
            download_and_install_ge_proton,
            is_proton_version_installed,
            plan_ge_proton_downloads,
        )

        class _BytesResp:
            def __init__(self, payload: bytes) -> None:
                self._buf = io.BytesIO(payload)
                self.headers = {"Content-Length": str(len(payload))}

            def read(self, n: int = -1) -> bytes:
                return self._buf.read(n)

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        with tempfile.TemporaryDirectory() as td:
            steam_root = Path(td) / "Steam"
            cdir = steam_root / "compatibilitytools.d"
            cdir.mkdir(parents=True, exist_ok=True)
            # Pre-install GE-Proton8-32 so planner marks it skipped.
            existing = cdir / "GE-Proton8-32"
            existing.mkdir()
            (existing / "proton").write_text("#!/bin/sh\n", encoding="utf-8")

            api_payload = json.dumps(
                {
                    "tag_name": "GE-Proton10-35",
                    "assets": [
                        {
                            "name": "GE-Proton10-35.tar.gz",
                            "browser_download_url": "https://example.invalid/GE-Proton10-35.tar.gz",
                        }
                    ],
                }
            ).encode("utf-8")
            items = plan_ge_proton_downloads(
                DEFAULT_GE_PROTON_TARGETS,
                steam_root=steam_root,
                opener=lambda _req, _t: _BytesResp(api_payload),
            )
            self.assertEqual(
                [(i.tag, i.status) for i in items],
                [
                    ("GE-Proton10-35", "pending"),
                    ("GE-Proton10-34", "pending"),
                    ("GE-Proton9-27", "pending"),
                    ("GE-Proton8-32", "skipped"),
                ],
            )

            # Build a valid tar.gz archive for GE-Proton9-27 and test download + extraction.
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                script_bytes = b"#!/usr/bin/env python3\n"
                ti = tarfile.TarInfo("GE-Proton9-27/proton")
                ti.size = len(script_bytes)
                ti.mode = 0o755
                tf.addfile(ti, io.BytesIO(script_bytes))
            archive_bytes = buf.getvalue()

            prog_events: list[tuple[int, int]] = []
            stages: list[str] = []
            dest = download_and_install_ge_proton(
                "GE-Proton9-27",
                steam_root=steam_root,
                on_progress=lambda d, t: prog_events.append((d, t)),
                on_stage=stages.append,
                opener=lambda _req, _t: _BytesResp(archive_bytes),
            )
            self.assertEqual(dest, cdir / "GE-Proton9-27")
            self.assertTrue(is_proton_version_installed("GE-Proton9-27", steam_root=steam_root))
            self.assertIn("downloading", stages)
            self.assertIn("extracting", stages)
            self.assertEqual(prog_events[-1][0], len(archive_bytes))

            # Path traversal entry must be rejected cleanly.
            bad_buf = io.BytesIO()
            with tarfile.open(fileobj=bad_buf, mode="w:gz") as tf:
                ti = tarfile.TarInfo("../escape_evil")
                ti.size = 4
                tf.addfile(ti, io.BytesIO(b"evil"))
            with self.assertRaises(RuntimeError):
                download_and_install_ge_proton(
                    "GE-Proton10-34",
                    steam_root=steam_root,
                    opener=lambda _req, _t: _BytesResp(bad_buf.getvalue()),
                )
            self.assertFalse((steam_root / "escape_evil").exists())

    def test_gui_fast_level1_launch_options_proton_downloader_and_running_button_invariants(self) -> None:
        mw_txt = (SRC_ROOT / "gui" / "main_window.py").read_text(encoding="utf-8")
        gs_txt = (SRC_ROOT / "gui" / "game_settings_dialog.py").read_text(encoding="utf-8")
        app_txt = (SRC_ROOT / "gui" / "app.py").read_text(encoding="utf-8")

        # 1. Level-1 speedups: LRU cover pixmap cache + scaled pixmap cache + async playtime/discovery
        self.assertIn("_COVER_PIXMAP_CACHE", mw_txt)
        self.assertIn("class _PlaytimeRefreshWorker(QThread):", mw_txt)
        self.assertIn("class _LibraryDiscoverWorker(QThread):", mw_txt)
        self.assertIn("self._scaled_cache_key", mw_txt)

        # 2. Unified Launch Settings dialog (mode + UTF-8 normal checkboxes + Launch Options + Components)
        self.assertIn('("btn_lib_launch_settings", self._lib_launch_settings)', mw_txt)
        self.assertNotIn('("btn_lib_launch_options",', mw_txt)
        self.assertNotIn('("btn_lib_wt",', mw_txt)
        self.assertNotIn("localeOption", mw_txt)
        self.assertNotIn("localeOption", app_txt)
        self.assertIn("class LaunchOptionsDialog(QDialog):", mw_txt)
        self.assertIn("self.btn_winetricks = QPushButton(tr(\"btn_lib_wt\")", mw_txt)
        self.assertIn("ensure_live_steam_game_launch_options(", mw_txt)
        self.assertIn("ensure_live_steam_compat_tool(", mw_txt)

        # 3. ProtonSettingsDialog bottom-left Auto-Download Proton button + background manager
        self.assertIn("class ProtonDownloadManager(QObject):", gs_txt)
        self.assertIn("class ProtonDownloadProgressDialog(QDialog):", gs_txt)
        proton_cls = gs_txt.split("class ProtonSettingsDialog", 1)[1]
        self.assertIn("self.btn_auto_download", proton_cls)
        self.assertLess(
            proton_cls.index("btn_row.addWidget(self.btn_auto_download)"),
            proton_cls.index("btn_row.addStretch(1)"),
        )

        # 4. Green Launch Game -> Blue Running button with live Steam monitor and auto-revert
        self.assertIn('QPushButton#headerLaunchButton[running="true"]', app_txt)
        self.assertIn("def _sync_launch_button_state(self) -> None:", mw_txt)
        self.assertIn("class _SteamRunningProbeWorker(QThread):", mw_txt)
        self.assertIn("self.launch_failed.emit(game.game_id)", mw_txt)

        # 5. Dynamic Level-2 priority boosting for metadata worker and cover upscaler
        self.assertIn("def prioritize_game(self, game: ManagedGame) -> None:", mw_txt)
        self.assertIn("def _prioritize_game_metadata(self, game: ManagedGame) -> None:", mw_txt)
        self.assertIn("self._prioritize_game_metadata(target)", mw_txt)
        upscaler_txt = (SRC_ROOT / "gui" / "cover_upscaler.py").read_text(encoding="utf-8")
        self.assertIn("def prioritize(self, target_key: str) -> None:", upscaler_txt)

    def test_strip_cunny_launcher_and_steam_client_launch_resilience(self) -> None:
        import os
        import subprocess
        from unittest import mock

        from galgame_manager.core import steam as steam_mod
        from galgame_manager.core.cunny import ensure_cunny_steam_launcher
        from galgame_manager.core.steam import (
            strip_cunny_launcher_from_all_steam_games,
            strip_cunny_launcher_from_launch_options,
        )

        # 1. Pure string stripping preserves user env/args and clears bare launcher entries
        self.assertEqual(
            strip_cunny_launcher_from_launch_options(
                "/home/deck/.local/share/Galgame_Manager/bin/gm-cunny-launch 'daitoshokan' %command%"
            ),
            "",
        )
        self.assertEqual(
            strip_cunny_launcher_from_launch_options(
                "HOST_LC_ALL=ja_JP.UTF-8 LANG=ja_JP.UTF-8 /x/bin/gm-cunny-launch 'gid1' %command% --windowed"
            ),
            "HOST_LC_ALL=ja_JP.UTF-8 LANG=ja_JP.UTF-8 %command% --windowed",
        )
        self.assertEqual(
            strip_cunny_launcher_from_launch_options("PROTON_LOG=1 %command%"),
            "PROTON_LOG=1 %command%",
        )

        # 2. Batch cleanup strips gm-cunny-launch from both shortcuts.vdf and localconfig.vdf
        with tempfile.TemporaryDirectory() as td:
            steam_root, _ = _make_fake_steam_root(Path(td))
            uid_cfg = steam_root / "userdata" / "10001" / "config"
            fake_exe = Path(td) / "BGI.exe"
            fake_exe.write_bytes(b"MZ")
            fake_launcher = Path(td) / "gm-cunny-launch"
            fake_launcher.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            steam_mod.register_non_steam_shortcut(
                app_name="Daitoshokan",
                exe_path=fake_exe,
                proton_compat_name="GE-Proton8-32",
                steam_root=steam_root,
                user_id="10001",
                japanese_locale=True,
                cunny_launcher=fake_launcher,
                game_id="daito",
            )
            # Also inject gm-cunny-launch into native app 123456 in localconfig.vdf
            lcfg_path = uid_cfg / "localconfig.vdf"
            lcfg_path.write_text(
                steam_mod.update_localconfig_launch_options_text(
                    lcfg_path.read_text(encoding="utf-8"),
                    123456,
                    "/x/bin/gm-cunny-launch 'steam_123456' %command%",
                ),
                encoding="utf-8",
            )
            with mock.patch.object(steam_mod, "steam_cef_set_launch_options", return_value=False):
                cleaned_count = strip_cunny_launcher_from_all_steam_games(steam_root=steam_root)
            self.assertEqual(cleaned_count, 2)
            shortcuts_after = steam_mod.read_steam_shortcuts(steam_root=steam_root)
            self.assertNotIn("gm-cunny-launch", shortcuts_after[0].launch_options)
            self.assertIn("ja_JP.UTF-8", shortcuts_after[0].launch_options)
            self.assertIn("%command%", shortcuts_after[0].launch_options)
            self.assertEqual(read_steam_app_launch_options(123456, steam_root=steam_root), "")

            # 3. Generated gm-cunny-launch bypasses nested gamescope in Steam Gaming Mode
            old_xdg = os.environ.get("XDG_DATA_HOME")
            try:
                os.environ["XDG_DATA_HOME"] = td
                launcher = ensure_cunny_steam_launcher()
                self.assertTrue(launcher.is_file())
                env = dict(os.environ)
                env["STEAM_GAMEPADUI"] = "1"
                res = subprocess.run(
                    [str(launcher), "nonexistent_gid", "/bin/echo", "gaming-mode-ok"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(res.returncode, 0)
                self.assertEqual(res.stdout.strip(), "gaming-mode-ok")
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_xdg

        # 4. Install, uninstall, and MainWindow startup wiring invariants
        repo_root = SRC_ROOT.parent.parent
        install_txt = (repo_root / "install_steamos.sh").read_text(encoding="utf-8")
        uninstall_txt = (repo_root / "uninstall_steamos.sh").read_text(encoding="utf-8")
        mw_txt = (SRC_ROOT / "gui" / "main_window.py").read_text(encoding="utf-8")
        self.assertIn("ensure_cunny_steam_launcher", install_txt)
        self.assertIn("strip_cunny_launcher_from_all_steam_games", uninstall_txt)
        self.assertIn("ensure_cunny_steam_launcher()", mw_txt)


if __name__ == "__main__":
    unittest.main()
