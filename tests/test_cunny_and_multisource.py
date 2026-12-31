"""Tests for standalone desktop CuNNy upscaling, Global Game Settings, VNDB metadata, and forced portrait covers."""

from __future__ import annotations

import io
import json
import os
import re
import stat
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

from galgame_manager.core.cunny import (
    FPS_LIMIT_OPTIONS,
    SHADER_DEFAULT,
    SHADER_OFF,
    GameSettings,
    detect_game_wined3d_recommended,
    ensure_cunny_runtime,
    load_game_settings,
    resolve_effective_cunny_settings,
    save_game_settings,
    wrap_command_with_cunny,
)
from galgame_manager.core.metadata import (
    CoverCandidate,
    TitleMatch,
    crop_image_to_portrait_bytes,
    detect_official_title,
    fetch_portrait_cover,
    inspect_image_dimensions,
    is_portrait_image,
    localize_description,
)
from galgame_manager.core.models import CURRENT_META_VERSION, ManagedGame, text_matches_language
from galgame_manager.core.patcher import sync_proton_dir_changes_to_game_dir
from galgame_manager.core.steam import register_non_steam_shortcut
from galgame_manager.core.steam_artwork import (
    encode_rgba_png,
    fetch_steam_artwork,
    get_steamgriddb_api_key,
    read_game_steam_shortcut_state,
    set_steamgriddb_api_key,
    update_managed_game_steam_artwork,
)
from galgame_manager.i18n import TRANSLATIONS, load_language, set_language

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "galgame_manager"


class _FakeResp:
    def __init__(self, body: bytes) -> None:
        self._buf = io.BytesIO(body)

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def _make_png(width: int, height: int, rgba: tuple[int, int, int, int] = (30, 140, 220, 255)) -> bytes:
    row = bytes(rgba) * width
    return encode_rgba_png(width, height, [row] * height)


def _make_jpeg_stub(width: int, height: int) -> bytes:
    sof0 = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    return b"\xff\xd8\xff\xc0" + struct.pack(">H", len(sof0) + 2) + sof0 + b"\xff\xd9"


class CunnyAndVndbTests(unittest.TestCase):
    def test_game_settings_persistence_preserves_other_settings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_xdg = os.environ.get("XDG_DATA_HOME")
            old_key = os.environ.pop("STEAMGRIDDB_API_KEY", None)
            os.environ["XDG_DATA_HOME"] = td
            try:
                set_language("ja", persist=True)
                set_steamgriddb_api_key("my_sgdb_token")

                defaults = load_game_settings()
                self.assertEqual(defaults.shader, SHADER_DEFAULT)
                self.assertEqual(defaults.shader, "4x16-NVL")
                self.assertTrue(defaults.upscaling_enabled)
                self.assertEqual(defaults.nested_res, "720P")
                self.assertEqual(defaults.fps_limit, "60")
                self.assertEqual(FPS_LIMIT_OPTIONS, ("30", "60", "90", "120", ""))

                # Explicit Off must persist across reload instead of reverting to default 4x16-NVL
                saved_off = save_game_settings(GameSettings(shader=SHADER_OFF, nested_res="720P", fps_limit="60"))
                self.assertEqual(saved_off.shader, "")
                self.assertFalse(saved_off.upscaling_enabled)
                reloaded_off = load_game_settings()
                self.assertEqual(reloaded_off.shader, "")
                self.assertFalse(reloaded_off.upscaling_enabled)

                saved = save_game_settings(
                    GameSettings(
                        shader="8x32-NVL",
                        nested_res="1080P",
                        fps_limit="",
                    )
                )
                self.assertTrue(saved.upscaling_enabled)

                reloaded = load_game_settings()
                self.assertEqual(reloaded.shader, "8x32-NVL")
                self.assertEqual(reloaded.nested_res, "1080P")
                self.assertEqual(reloaded.fps_limit, "")

                # Existing language and SteamGridDB key remain intact
                self.assertEqual(load_language(), "ja")
                self.assertEqual(get_steamgriddb_api_key(), "my_sgdb_token")
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_xdg
                if old_key is not None:
                    os.environ["STEAMGRIDDB_API_KEY"] = old_key
                set_language("zh", persist=False)

    def test_cunny_desktop_runtime_stripped_of_gamemode_and_executes_cleanly(self) -> None:
        rt = ensure_cunny_runtime()
        self.assertTrue(rt.ready, f"Expected bundled CuNNy runtime to be ready: {rt}")
        assert rt.cunny_run is not None and rt.gamescope_bin is not None

        script_text = rt.cunny_run.read_text(encoding="utf-8")
        # Game Mode and UTF-8 logic must be stripped out
        for forbidden in ("xprop", "STEAM_GAME", "GAMESCOPECTRL_BASELAYER_APPID", "IS_NON_STEAM", "gamemode", "TZ=Asia/Tokyo"):
            self.assertNotIn(forbidden, script_text)

        # Verify bundled gamescope-cunny binary is v0.0.7 (Lanczos-2 + WMMA/Winograd + CUNNY_UNCAPPED)
        bin_data = rt.gamescope_bin.read_bytes()
        for v007_marker in (b"CUNNY_LANCZOS", b"CUNNY_UNCAPPED", b"CUNNY_DISABLE_WMMA", b"cunnyLanczosPipeline"):
            self.assertIn(v007_marker, bin_data, f"Bundled gamescope-cunny missing v0.0.7 marker {v007_marker!r}")

        # Standalone runtime must not reference Decky plugin directories
        cunny_py = (SRC_ROOT / "core" / "cunny.py").read_text(encoding="utf-8")
        self.assertNotIn("homebrew", cunny_py)

        # Dry-run cunny-run with a mock gamescope-cunny binary under Wayland and X11
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_json = root / "captured.json"
            fake_gs = root / "gamescope-cunny"
            fake_gs.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                f"with open({str(out_json)!r}, 'w', encoding='utf-8') as f:\n"
                "    json.dump({'argv': sys.argv[1:], 'env': dict(os.environ)}, f)\n",
                encoding="utf-8",
            )
            fake_gs.chmod(fake_gs.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

            fake_rt = type(rt)(cunny_run=rt.cunny_run, gamescope_bin=fake_gs, resolver_py=rt.resolver_py)
            base_cmd = ["/usr/bin/proton", "waitforexitandrun", "/games/CN.exe"]
            base_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(root),
                "WAYLAND_DISPLAY": "wayland-0",
                "LANG": "zh_CN.UTF-8",
                "HOST_LC_ALL": "zh_CN.UTF-8",
            }
            settings = GameSettings(shader="8x32-NVL", nested_res="1080P", fps_limit="60")
            wrapped_cmd, wrapped_env = wrap_command_with_cunny(base_cmd, base_env, settings, runtime=fake_rt)
            res = subprocess.run(wrapped_cmd, env=wrapped_env, capture_output=True, text=True, timeout=10)
            self.assertEqual(res.returncode, 0, res.stderr)

            captured = json.loads(out_json.read_text(encoding="utf-8"))
            argv = captured["argv"]
            cenv = captured["env"]
            self.assertIn("-f", argv)
            self.assertIn("--force-composition", argv)
            self.assertIn("--disable-color-management", argv)
            self.assertIn("--filter", argv)
            self.assertEqual(argv[argv.index("--filter") + 1], "cunny-8x32-nvl")
            self.assertEqual(argv[argv.index("--backend") + 1], "wayland")
            self.assertEqual(argv[argv.index("-w") + 1], "1920")
            self.assertEqual(argv[argv.index("-h") + 1], "1080")
            self.assertEqual(argv[argv.index("-r") + 1], "60")
            self.assertEqual(argv[-3:], base_cmd)
            self.assertEqual(cenv.get("ENABLE_GAMESCOPE_WSI"), "0")
            self.assertEqual(cenv.get("DXVK_FRAME_RATE"), "60")
            self.assertEqual(cenv.get("LANG"), "zh_CN.UTF-8")

            # X11 + unlimited FPS branch
            x11_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(root),
                "DISPLAY": ":0",
                "LANG": "ja_JP.UTF-8",
            }
            settings_uncapped = GameSettings(shader="Fast-NVL", nested_res="720P", fps_limit="")
            w_cmd2, w_env2 = wrap_command_with_cunny(base_cmd, x11_env, settings_uncapped, runtime=fake_rt)
            res2 = subprocess.run(w_cmd2, env=w_env2, capture_output=True, text=True, timeout=10)
            self.assertEqual(res2.returncode, 0, res2.stderr)
            cap2 = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(cap2["argv"][cap2["argv"].index("--filter") + 1], "cunny-fast-nvl")
            self.assertEqual(cap2["argv"][cap2["argv"].index("--backend") + 1], "sdl")
            self.assertNotIn("-r", cap2["argv"])
            self.assertEqual(cap2["env"].get("SDL_VIDEODRIVER"), "x11")
            self.assertEqual(cap2["env"].get("CUNNY_UNCAPPED"), "1")

    def test_cunny_engine_detection_wined3d_recommendation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            legacy = Path(td) / "LegacyVN"
            legacy.mkdir()
            exe = legacy / "RealLive.exe"
            exe.write_bytes(b"MZ\x00\x00ddraw.dll\x00" + b"\x00" * 512)
            rec, eng, dx = detect_game_wined3d_recommended(legacy, exe)
            self.assertTrue(rec)
            self.assertEqual(eng, "RealLive")
            self.assertEqual(dx, "DDraw")

            modern = Path(td) / "ModernVN"
            modern.mkdir()
            (modern / "UnityPlayer.dll").write_bytes(b"MZ\x00\x00d3d11.dll\x00" + b"\x00" * 5000)
            m_exe = modern / "Modern.exe"
            m_exe.write_bytes(b"MZ\x00\x00d3d11.dll\x00" + b"\x00" * 5000)
            rec2, eng2, dx2 = detect_game_wined3d_recommended(modern, m_exe)
            self.assertFalse(rec2)
            self.assertEqual(eng2, "Unity")
            self.assertEqual(dx2, "D3D11/DXGI")

    def test_vndb_only_metadata_and_localized_synopsis(self) -> None:
        seen_urls: list[str] = []

        def fake_opener(req, _timeout):
            url = req.full_url
            seen_urls.append(url)
            if "api.vndb.org/kana/vn" in url:
                return _FakeResp(
                    json.dumps(
                        {
                            "results": [
                                {
                                    "id": "v22313",
                                    "title": "Sakura, Moyu.",
                                    "alttitle": "さくら、もゆ。",
                                    "olang": "ja",
                                    "released": "2019-01-31",
                                    "platforms": ["win"],
                                    "developers": [{"name": "FAVORITE", "original": "FAVORITE"}],
                                    "description": "English synopsis about magical cherry blossoms.",
                                    "titles": [
                                        {"lang": "ja", "title": "さくら、もゆ。", "official": True, "main": True},
                                        {"lang": "zh-Hans", "title": "樱花、萌放。", "official": True, "main": False},
                                        {"lang": "en", "title": "Sakura, Moyu.", "official": True, "main": False},
                                    ],
                                    "image": {"url": "https://t.vndb.org/cv/moyu.jpg", "dims": [800, 1130]},
                                    "screenshots": [
                                        {"url": "https://t.vndb.org/sf/moyu1.jpg", "dims": [1920, 1080], "sexual": 0.0, "violence": 0.0}
                                    ],
                                }
                            ]
                        }
                    ).encode("utf-8")
                )
            if "api.mymemory.translated.net/get" in url:
                if "langpair=en|ja" in url:
                    return _FakeResp(
                        json.dumps(
                            {"responseData": {"translatedText": "桜が舞う夜に始まる、魔法少女のための物語です。"}}
                        ).encode("utf-8")
                    )
                if "langpair=en|zh-CN" in url:
                    return _FakeResp(
                        json.dumps(
                            {"responseData": {"translatedText": "在樱花飘落的夜晚展开的关于魔法少女的奇幻物语。"}}
                        ).encode("utf-8")
                    )
            return _FakeResp(b"{}")

        zh_matches, _ = detect_official_title(["さくら、もゆ。"], lang="zh", source="vndb", opener=fake_opener)
        self.assertEqual(len(zh_matches), 1)
        m_zh = zh_matches[0]
        self.assertEqual(m_zh.source, "vndb")
        self.assertEqual(m_zh.official_title, "樱花、萌放。")
        self.assertEqual(m_zh.ordered_cover_urls(), ["https://t.vndb.org/cv/moyu.jpg"])
        self.assertEqual(len(m_zh.screenshots), 1)
        # Only VNDB endpoint was contacted during title/cover lookup
        self.assertTrue(all("api.vndb.org" in u for u in seen_urls))

        ja_matches, _ = detect_official_title(["さくら、もゆ。"], lang="ja", source="vndb", opener=fake_opener)
        self.assertEqual(ja_matches[0].official_title, "さくら、もゆ。")
        self.assertEqual(ja_matches[0].source, "vndb")

        en_matches, _ = detect_official_title(["さくら、もゆ。"], lang="en", source="vndb", opener=fake_opener)
        self.assertEqual(en_matches[0].official_title, "Sakura, Moyu.")
        self.assertIn("cherry blossoms", en_matches[0].description_for("en", strict=True))

        # Synopsis localization follows active UI language (zh / ja / en)
        with tempfile.TemporaryDirectory() as td:
            cache_dir = Path(td)
            loc_ja = localize_description(m_zh.description, "ja", title="さくら、もゆ。", cache_root=cache_dir, opener=fake_opener)
            loc_zh = localize_description(m_zh.description, "zh", title="樱花、萌放。", cache_root=cache_dir, opener=fake_opener)
            loc_en = localize_description(m_zh.description, "en", title="Sakura, Moyu.", cache_root=cache_dir, opener=fake_opener)
            self.assertTrue(text_matches_language(loc_ja, "ja"))
            self.assertTrue(text_matches_language(loc_zh, "zh"))
            self.assertTrue(text_matches_language(loc_en, "en"))
            self.assertIn("魔法少女のための物語", loc_ja)
            self.assertIn("奇幻物语", loc_zh)

    def test_forced_portrait_cover_skips_landscape_and_steam_localized_cdn(self) -> None:
        landscape_jpg = _make_jpeg_stub(560, 420)
        portrait_jpg = _make_jpeg_stub(700, 1000)
        schinese_portrait = _make_jpeg_stub(1200, 1800)
        schinese_hero = _make_jpeg_stub(3840, 1240)
        schinese_logo = _make_png(1600, 500)
        schinese_wide = _make_jpeg_stub(920, 430)

        img_by_url = {
            "https://t.vndb.org/cv/land.jpg": landscape_jpg,
            "https://t.vndb.org/cv/port.jpg": portrait_jpg,
        }

        def fake_cover_opener(req, _timeout):
            if req.full_url in img_by_url:
                return _FakeResp(img_by_url[req.full_url])
            raise OSError("404")

        with tempfile.TemporaryDirectory() as td:
            raw, used_url, cached = fetch_portrait_cover(
                ["https://t.vndb.org/cv/land.jpg", "https://t.vndb.org/cv/port.jpg"],
                cache_root=Path(td),
                opener=fake_cover_opener,
            )
            self.assertEqual(used_url, "https://t.vndb.org/cv/port.jpg")
            self.assertIsNotNone(raw)
            assert raw is not None
            self.assertTrue(is_portrait_image(raw))
            self.assertEqual(inspect_image_dimensions(raw), (700, 1000))
            self.assertIsNotNone(cached)

        # Verify Steam CDN prefers localized _schinese_2x assets when lang="zh"
        def fake_steam_zh_opener(req, _timeout):
            u = req.full_url
            if "store.steampowered.com/api/storesearch/" in u:
                return _FakeResp(
                    json.dumps({"items": [{"id": 555111, "type": "app", "name": "TestZH"}]}).encode("utf-8")
                )
            if u.endswith("/555111/library_600x900_schinese_2x.jpg"):
                return _FakeResp(schinese_portrait)
            if u.endswith("/555111/library_hero_schinese_2x.jpg"):
                return _FakeResp(schinese_hero)
            if u.endswith("/555111/logo_schinese_2x.png"):
                return _FakeResp(schinese_logo)
            if u.endswith("/555111/library_header_schinese_2x.jpg"):
                return _FakeResp(schinese_wide)
            raise OSError("404")

        bundle_zh = fetch_steam_artwork(
            "TestZH",
            title_match=TitleMatch(official_title="TestZH", vndb_id=""),
            lang="zh",
            steamgriddb_api_key="",
            opener=fake_steam_zh_opener,
        )
        assert bundle_zh.portrait and bundle_zh.hero and bundle_zh.logo and bundle_zh.wide
        self.assertIn("schinese", bundle_zh.portrait.source)
        self.assertIn("schinese", bundle_zh.hero.source)
        self.assertIn("schinese", bundle_zh.logo.source)
        self.assertIn("schinese", bundle_zh.wide.source)
        self.assertGreater(bundle_zh.portrait.height, bundle_zh.portrait.width)

        # Verify Tier 3 skips landscape candidate and selects VNDB portrait cover
        vndb_match = TitleMatch(
            official_title="VndbOnlyVN",
            source="vndb",
            cover_candidates=[
                CoverCandidate(url="https://t.vndb.org/cv/land.jpg"),
                CoverCandidate(url="https://t.vndb.org/cv/port.jpg"),
            ],
        )
        bundle_t3 = fetch_steam_artwork(
            "VndbOnlyVN",
            title_match=vndb_match,
            lang="zh",
            steamgriddb_api_key="",
            opener=fake_cover_opener,
        )
        assert bundle_t3.portrait is not None
        self.assertEqual((bundle_t3.portrait.width, bundle_t3.portrait.height), (700, 1000))

        # Verify portrait center-crop fallback works when Pillow or PySide6 is available
        real_landscape_png = _make_png(300, 200)
        cropped = crop_image_to_portrait_bytes(real_landscape_png)
        if cropped is not None:
            self.assertTrue(is_portrait_image(cropped))

    def test_cn_exe_steam_shortcut_sync_and_gui_structural_requirements(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            steam_root = root / "Steam"
            (steam_root / "userdata" / "999" / "config").mkdir(parents=True)
            (steam_root / "config").mkdir(parents=True)

            game_dir = root / "Games" / "SakuraMoyu"
            game_dir.mkdir(parents=True)
            orig_exe = game_dir / "Sakura.exe"
            cn_exe = game_dir / "cn.exe"
            orig_exe.write_bytes(b"MZ" + b"\x00" * 1024)
            cn_exe.write_bytes(b"MZ" + b"\x00" * 1024)

            appid, _, _ = register_non_steam_shortcut(
                app_name="SakuraMoyu",
                exe_path=orig_exe,
                proton_compat_name="GE-Proton10-34",
                steam_root=steam_root,
                user_id="999",
            )
            game = ManagedGame(
                game_id="sakuramoyu",
                name="SakuraMoyu",
                compat_dir=str(steam_root / "steamapps" / "compatdata" / str(appid)),
                exe_path=str(orig_exe),
                proton_compat_name="GE-Proton10-34",
                steam_appid=appid,
                game_dir=str(game_dir),
            )

            def _offline(_req, _timeout):
                raise OSError("offline")

            res = update_managed_game_steam_artwork(
                game,
                new_exe_path=cn_exe,
                launch_locale="zh_CN.UTF-8",
                lang="zh",
                steam_root=steam_root,
                restart_steam=False,
                opener=_offline,
            )
            self.assertEqual(res.error, "")
            self.assertTrue(res.exe_updated)
            self.assertEqual(Path(res.exe_path), cn_exe)

            synced_exe, synced_locale = read_game_steam_shortcut_state(game, steam_root=steam_root)
            self.assertEqual(synced_exe, cn_exe)
            self.assertEqual(synced_locale, "zh_CN.UTF-8")

        # Verify GUI structural requirements, font stack, and restored original light palette
        app_txt = (SRC_ROOT / "gui" / "app.py").read_text(encoding="utf-8")
        self.assertIn("background-color: #f5f7fa;", app_txt)
        self.assertIn("background-color: #0969da;", app_txt)
        self.assertIn("background-color: #ddf4ff;", app_txt)
        self.assertIn("QPushButton#headerLaunchButton", app_txt)
        self.assertIn("border: 1px solid #2da44e;", app_txt)
        self.assertIn("chevron_down.png", app_txt)
        self.assertNotIn("arrow_down.png", app_txt)
        # Drop-down chevron has no tinted background box or divider line, and all dropdowns use 4px gap
        combo_dd_css = app_txt.split("QComboBox::drop-down {", 1)[1].split("}", 1)[0]
        self.assertIn("border: none;", combo_dd_css)
        self.assertIn("background-color: transparent;", combo_dd_css)
        self.assertIn('QComboBox[popupOpen="true"]', app_txt)
        # All dropdown menus (QComboBox popup and QMenu) share identical #ffffff background and 6px radius
        combo_view_css = app_txt.split("QComboBox QAbstractItemView {", 1)[1].split("}", 1)[0]
        menu_css = app_txt.split("QMenu {", 1)[1].split("}", 1)[0]
        self.assertIn("background-color: #ffffff;", combo_view_css)
        self.assertIn("border-radius: 6px;", combo_view_css)
        self.assertIn("background-color: #ffffff;", menu_css)
        self.assertIn("border-radius: 6px;", menu_css)
        widgets_txt = (SRC_ROOT / "gui" / "widgets.py").read_text(encoding="utf-8")
        self.assertIn("class DropdownActionButton", widgets_txt)
        self.assertIn("Qt.PenCapStyle.RoundCap", widgets_txt)
        self.assertNotIn("cap_bg", widgets_txt)
        combo_cls = widgets_txt.split("class CleanComboBox", 1)[1].split("class SmoothProgressBar", 1)[0]
        self.assertIn("menu = QMenu(self)", combo_cls)
        self.assertIn("QPoint(0, self.height() + 4)", combo_cls)
        self.assertIn("QPoint(0, -(menu_h + 4))", combo_cls)
        self.assertEqual(TRANSLATIONS["zh"]["gs_row_res"], "分辨率:")
        self.assertEqual(TRANSLATIONS["ja"]["gs_row_res"], "解像度:")
        self.assertEqual(TRANSLATIONS["en"]["gs_row_res"], "Resolution:")
        for removed_icon_sym in ("HeaderActionButton", "build_gear_icon", "build_plus_icon", "build_play_icon"):
            self.assertNotIn(removed_icon_sym, widgets_txt)
        self.assertIn("FONT_FAMILIES_BY_LANG", app_txt)
        self.assertIn('"zh": ("Noto Sans CJK SC", "Noto Sans CJK JP"', app_txt)
        self.assertIn('"ja": ("Noto Sans CJK JP", "Noto Sans CJK SC"', app_txt)
        self.assertNotIn("Adwaita Sans", app_txt)
        self.assertNotIn("#1b2838", app_txt)
        self.assertNotIn("#66c0f4", app_txt)

        mw_txt = (SRC_ROOT / "gui" / "main_window.py").read_text(encoding="utf-8")
        # Header right order on Games tab: Add Game (grid only), green Launch Game -> More (detail); Environment only on Install tab
        self.assertNotIn("self.btn_game_settings", mw_txt)
        self.assertNotIn("btn_lib_back", mw_txt)
        self.assertNotIn("lbl_lib_tip", mw_txt)
        imp_pos = mw_txt.index("header_row.addWidget(self.btn_lib_import)")
        launch_pos = mw_txt.index("header_row.addWidget(self.btn_lib_launch)")
        more_pos = mw_txt.index("header_row.addWidget(self.btn_lib_more)")
        env_pos = mw_txt.index("header_row.addWidget(self.btn_env)")
        self.assertLess(imp_pos, launch_pos)
        self.assertLess(launch_pos, more_pos)
        self.assertLess(more_pos, env_pos)
        self.assertIn("self.btn_lib_more = DropdownActionButton()", mw_txt)
        self.assertIn("self.btn_lib_more.set_menu_open(True)", mw_txt)
        self.assertIn('self.btn_lib_launch.setObjectName("headerLaunchButton")', mw_txt)
        self.assertIn("btn.setFixedSize(header_w, header_h)", mw_txt)
        self.assertIn("self._lib_more_menu.setFixedWidth(self.btn_lib_more.width())", mw_txt)
        self.assertIn("menu_w = max(self._lib_more_menu.sizeHint().width(), menu_text_w + 50)", mw_txt)
        retranslate_body = mw_txt.rsplit("def retranslate_ui(self)", 1)[1].split("def append_log", 1)[0]
        self.assertLess(
            retranslate_body.index("for key, act in self._lib_more_actions:"),
            retranslate_body.index("self._sync_header_control_sizes()"),
        )
        self.assertIn("self.btn_env.setVisible(on_install)", mw_txt)
        self.assertIn("self.btn_lib_import.setVisible(on_library and not on_detail)", mw_txt)
        self.assertIn("self.btn_lib_launch.setVisible(on_detail)", mw_txt)
        self.assertIn("self.btn_lib_more.setVisible(on_detail)", mw_txt)
        # No leading button icons remain on header or install buttons
        for removed_icon_sym in ("HeaderActionButton", "build_gear_icon", "build_plus_icon", "build_play_icon"):
            self.assertNotIn(removed_icon_sym, mw_txt)
        self.assertIn("ProtonSettingsDialog", mw_txt)
        self.assertIn("def _lib_proton_settings(self)", mw_txt)
        # Environment dialog no longer contains Game Settings, places Save before Close, and widens for English lines
        env_txt = (SRC_ROOT / "gui" / "env_dialog.py").read_text(encoding="utf-8")
        self.assertNotIn("self._btn_game_settings", env_txt)
        self.assertIn("grid.addWidget(self._edit_sgdb_key, sgdb_row_idx, 2)", env_txt)
        self.assertIn("max_val_w", env_txt)
        self.assertIn("val_btn_w", env_txt)
        # Section 1 title covers both Disc Images and EXE; icon buttons use clean labels without Unicode glyphs
        self.assertEqual(TRANSLATIONS["zh"]["group_discs"], "1. 光盘镜像 / EXE")
        self.assertEqual(TRANSLATIONS["ja"]["group_discs"], "1. ディスクイメージ / EXE")
        self.assertEqual(TRANSLATIONS["en"]["group_discs"], "1. Disc Images / EXE")
        for code in ("zh", "ja", "en"):
            self.assertNotIn("⚙", TRANSLATIONS[code]["btn_env_check"])
            self.assertNotIn("▶", TRANSLATIONS[code]["btn_lib_launch"])
            self.assertNotIn("▶", TRANSLATIONS[code]["btn_start_install"])
            self.assertNotIn("＋", TRANSLATIONS[code]["btn_lib_import"])
            self.assertNotIn("＋", TRANSLATIONS[code]["btn_add_dir"])
            self.assertIn("CuNNy + Lanczos-2 AR", TRANSLATIONS[code]["gs_hint"])
            self.assertNotIn("Lanczos", TRANSLATIONS[code]["gs_shader_fast"])
            self.assertNotIn("Lanczos", TRANSLATIONS[code]["gs_shader_4x16"])
            self.assertNotIn("Lanczos", TRANSLATIONS[code]["gs_shader_8x32"])
        # Detail sub-menu omits storage path rows and Open Game Folder button
        self.assertNotIn('"game_dir", "col_dir"', mw_txt)
        self.assertNotIn('"exe_path", "lib_detail_exe"', mw_txt)
        self.assertNotIn('"compat_dir", "lib_detail_compat"', mw_txt)
        self.assertNotIn("btn_lib_open_dir", mw_txt)
        # Opens Installed Games tab automatically when installed games exist
        self.assertIn("if self.library.list_games():", mw_txt)
        # Launch, CuNNy, and Proton labels across all 3 languages
        self.assertEqual(TRANSLATIONS["zh"]["btn_lib_launch"], "启动游戏")
        self.assertEqual(TRANSLATIONS["ja"]["btn_lib_launch"], "ゲーム起動")
        self.assertEqual(TRANSLATIONS["en"]["btn_lib_launch"], "Launch Game")
        self.assertEqual(TRANSLATIONS["zh"]["btn_lib_cunny"], "设置CuNNy")
        self.assertEqual(TRANSLATIONS["ja"]["btn_lib_cunny"], "CuNNyを設定")
        self.assertEqual(TRANSLATIONS["en"]["btn_lib_cunny"], "CuNNy Settings")
        self.assertEqual(TRANSLATIONS["zh"]["btn_lib_proton"], "设置Proton")
        self.assertEqual(TRANSLATIONS["ja"]["btn_lib_proton"], "Protonを設定")
        self.assertEqual(TRANSLATIONS["en"]["btn_lib_proton"], "Proton Settings")
        self.assertIn("meta_grid.addWidget(v_name, 0, 0, 1, 4)", mw_txt)
        # Global Game Settings dialog: shader hyphen, order Off -> Fast -> 4x16 -> 8x32, no Proton selector
        gs_txt = (SRC_ROOT / "gui" / "game_settings_dialog.py").read_text(encoding="utf-8")
        p_off = gs_txt.index('tr("gs_shader_off")')
        p_fast = gs_txt.index('tr("gs_shader_fast")')
        p_4x16 = gs_txt.index('tr("gs_shader_4x16")')
        p_8x32 = gs_txt.index('tr("gs_shader_8x32")')
        self.assertLess(p_off, p_fast)
        self.assertLess(p_fast, p_4x16)
        self.assertLess(p_4x16, p_8x32)
        global_cls, rest_cls = gs_txt.split("class GameCunnyDialog", 1)
        per_game_cls, proton_cls = rest_cls.split("class ProtonSettingsDialog", 1)
        self.assertIn("combo_res", global_cls)
        self.assertNotIn("combo_proton", global_cls)
        # Per-game CuNNy dialog must NOT contain a shader or WineD3D selector
        self.assertNotIn("combo_shader", per_game_cls)
        self.assertIn("combo_res", per_game_cls)
        self.assertIn("combo_fps", per_game_cls)
        self.assertNotIn("combo_wined3d", per_game_cls)
        self.assertIn("self.btn_global", per_game_cls)
        self.assertLess(
            per_game_cls.index("btn_row.addWidget(self.btn_global)"),
            per_game_cls.index("btn_row.addStretch(1)"),
        )
        # Per-game Proton setting lives in ProtonSettingsDialog opened from the More menu
        # and must not modify global settings or affect installer Proton selection
        self.assertIn("game: ManagedGame", proton_cls)
        self.assertIn("combo_proton", proton_cls)
        self.assertIn("self.chosen_proton", proton_cls)
        self.assertNotIn("save_global_proton", gs_txt)
        self.assertNotIn("save_game_settings", proton_cls)
        default_proton_body = mw_txt.split("def _default_proton(self)", 1)[1].split("def _set_busy", 1)[0]
        self.assertNotIn("_game_settings", default_proton_body)
        lib_proton_body = mw_txt.split("def _lib_proton_settings(self)", 1)[1].split("def _open_env_dialog", 1)[0]
        self.assertIn("g.proton_compat_name = chosen_proton", lib_proton_body)
        self.assertIn("self.library.update_game", lib_proton_body)
        for code in ("zh", "ja", "en"):
            self.assertIn("CuNNy-Fast-NVL", TRANSLATIONS[code]["gs_shader_fast"])
            self.assertIn("CuNNy-4x16-NVL", TRANSLATIONS[code]["gs_shader_4x16"])
            self.assertIn("CuNNy-8x32-NVL", TRANSLATIONS[code]["gs_shader_8x32"])
            self.assertNotIn("(", TRANSLATIONS[code]["gs_runtime_ready"])
            self.assertNotIn("（", TRANSLATIONS[code]["gs_runtime_ready"])

    def test_language_validation_and_no_removed_cover_sites(self) -> None:
        zh_with_jp_names = (
            "——这是一个为了「魔法少女」的故事。\n"
            "在很久以前，有几个女孩——「魔法少女」们拯救了人类的未来。\n"
            "大雅和クロ在さくら、もゆ。的樱花夜里再次相遇・祈祷著。"
        )
        ja_real = (
            "――これは、「魔法少女」のための物語。\n"
            "ずっと昔、何人かの女の子――「魔法少女」たちが、人類の未来を救った。"
        )
        en_real = "This is a story for the sake of a magical girl in a cherry blossom town."

        self.assertTrue(text_matches_language(zh_with_jp_names, "zh"))
        self.assertFalse(text_matches_language(zh_with_jp_names, "ja"))
        self.assertFalse(text_matches_language(zh_with_jp_names, "en"))
        self.assertTrue(text_matches_language(ja_real, "ja"))
        self.assertFalse(text_matches_language(ja_real, "zh"))
        self.assertFalse(text_matches_language(ja_real, "en"))
        self.assertTrue(text_matches_language(en_real, "en"))
        self.assertGreaterEqual(CURRENT_META_VERSION, 3)

        # Ensure removed cover sites are completely absent from src/ and READMEs
        repo_root = SRC_ROOT.parents[1]
        for py_file in SRC_ROOT.rglob("*.py"):
            content = py_file.read_text(encoding="utf-8").lower()
            self.assertNotIn("bangumi", content, f"{py_file} still mentions bangumi")
            self.assertNotIn("bgm.tv", content, f"{py_file} still mentions bgm.tv")
            self.assertNotIn("dlsite", content, f"{py_file} still mentions dlsite")
            self.assertNotIn("erogamescape", content, f"{py_file} still mentions erogamescape")
        for fname in ("README.md", "README_CN.md", "README_EN.md", "README_JA.md"):
            content = (repo_root / fname).read_text(encoding="utf-8").lower()
            self.assertNotIn("bangumi", content, f"{fname} still mentions bangumi")
            self.assertNotIn("dlsite", content, f"{fname} still mentions dlsite")
            self.assertNotIn("erogamescape", content, f"{fname} still mentions erogamescape")
        self.assertFalse((repo_root / ".github").exists())

    def test_per_game_cunny_overrides_and_proton_auto_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            game_dir = root / "OrigGame"
            game_dir.mkdir()
            exe = game_dir / "Game.exe"
            exe.write_bytes(b"MZ" + b"\x00" * 256)

            global_cfg = GameSettings(shader="4x16-NVL", nested_res="720P", fps_limit="60")
            # 1. Default game inherits global shader, 720P resolution, and 60 FPS
            g_default = ManagedGame(
                game_id="g1", name="G1", compat_dir=str(root / "compat"), exe_path=str(exe),
                proton_compat_name="GE", game_dir=str(game_dir),
            )
            eff1 = resolve_effective_cunny_settings(global_cfg, g_default)
            self.assertEqual(eff1.shader, "4x16-NVL")
            self.assertEqual(eff1.nested_res, "720P")
            self.assertEqual(eff1.resolved_nested_dims, (1280, 720))
            self.assertEqual(eff1.fps_limit, "60")
            self.assertEqual(eff1.source, "global")
            rt = ensure_cunny_runtime()
            _cmd1, env1 = wrap_command_with_cunny(["/bin/true"], {}, eff1, runtime=rt)
            self.assertEqual(env1["CUNNY_AUTO_NESTED"], "1280x720")

            # Verify GE-Proton 11+ is prioritized ahead of outdated GE-Proton 10 / Latest->10
            from galgame_manager.core.proton import discover_proton_tools

            sroot = root / "SteamProto"
            compat_d = sroot / "compatibilitytools.d"
            for dname in ("GE-Proton10-34", "GE-Proton11-2", "GE-Proton11-5"):
                pdir = compat_d / dname
                pdir.mkdir(parents=True)
                (pdir / "proton").write_text("#!/bin/sh\n", encoding="utf-8")
                (pdir / "compatibilitytool.vdf").write_text(
                    f'"compatibilitytools"{{"compat_tools"{{"{dname}"{{"display_name" "{dname}"}}}}}}\n',
                    encoding="utf-8",
                )
            os.symlink(compat_d / "GE-Proton10-34", compat_d / "Proton-GE Latest")
            ordered = discover_proton_tools(sroot)
            self.assertEqual(ordered[0].compat_name, "GE-Proton11-5")
            self.assertEqual(ordered[1].compat_name, "GE-Proton11-2")

            # 2. Global Off disables upscaling regardless of per-game resolution/FPS overrides
            g_custom = ManagedGame(
                game_id="g3", name="G3", compat_dir=str(root / "compat"), exe_path=str(exe),
                proton_compat_name="GE", game_dir=str(game_dir),
                cunny_res="1080P", cunny_fps="0", cunny_wined3d="on",
            )
            eff_off = resolve_effective_cunny_settings(GameSettings(shader=SHADER_OFF, fps_limit="60"), g_custom)
            self.assertFalse(eff_off.upscaling_enabled)
            self.assertEqual(eff_off.wined3d_mode, "on")
            self.assertEqual(eff_off.source, "game")

            # 3. Per-game 1080P + unlimited FPS + WineD3D overrides global while using global 8x32-NVL shader
            eff3 = resolve_effective_cunny_settings(GameSettings(shader="8x32-NVL", fps_limit="60"), g_custom)
            self.assertEqual(eff3.shader, "8x32-NVL")
            self.assertEqual(eff3.resolved_nested_dims, (1920, 1080))
            self.assertEqual(eff3.fps_limit, "")
            self.assertEqual(eff3.wined3d_mode, "on")
            self.assertEqual(eff3.source, "game")

            wrapped_cmd, wrapped_env = wrap_command_with_cunny(["/bin/true"], {}, eff3, runtime=rt)
            self.assertEqual(wrapped_env["CUNNY_MODEL_FORCE"], "8x32-NVL")
            self.assertEqual(wrapped_env["CUNNY_AUTO_NESTED"], "1920x1080")
            self.assertEqual(wrapped_env["CUNNY_FPS"], "0")
            self.assertTrue(wrapped_cmd[0].endswith("cunny-run"))

            # 4. Automatic Proton-dir -> original-dir sync for manual patches
            compat = root / "compatdata" / "2245076076"
            proton_game = compat / "pfx" / "drive_c" / "Program Files" / "OrigGame"
            proton_game.mkdir(parents=True)
            # Clone existing exe with matching mtime/size
            (proton_game / "Game.exe").write_bytes(exe.read_bytes())
            st_orig = exe.stat()
            os.utime(proton_game / "Game.exe", ns=(st_orig.st_atime_ns, st_orig.st_mtime_ns))

            g_sync = ManagedGame(
                game_id="gsync", name="OrigGame", compat_dir=str(compat), exe_path=str(exe),
                proton_compat_name="GE", steam_appid=2245076076, game_dir=str(game_dir),
                old_install_rel="Program Files/OrigGame",
            )
            # Initially in sync -> 0 copies
            self.assertEqual(sync_proton_dir_changes_to_game_dir(g_sync), (0, 0))

            # User manually adds CN.exe + nested patch file + updates Game.exe + drops a .tmp file
            (proton_game / "CN.exe").write_bytes(b"MZ_CN_PATCH")
            (proton_game / "patch").mkdir()
            (proton_game / "patch" / "cn.xp3").write_bytes(b"XP3_DATA")
            (proton_game / "Game.exe").write_bytes(b"MZ" + b"\x01" * 512)
            # Even with an older archive mtime on the overwritten file, newer ctime + size triggers sync
            os.utime(proton_game / "Game.exe", (1600000000, 1600000000))
            (proton_game / "copying.part").write_bytes(b"partial")

            added, updated = sync_proton_dir_changes_to_game_dir(g_sync)
            self.assertEqual((added, updated), (2, 1))
            self.assertTrue((game_dir / "CN.exe").is_file())
            self.assertEqual((game_dir / "patch" / "cn.xp3").read_bytes(), b"XP3_DATA")
            self.assertEqual((game_dir / "Game.exe").read_bytes(), b"MZ" + b"\x01" * 512)
            self.assertFalse((game_dir / "copying.part").exists())
            # Idempotent on immediate re-run
            self.assertEqual(sync_proton_dir_changes_to_game_dir(g_sync), (0, 0))

    def test_synopsis_multi_backend_translation_and_wiki_subtitle_fallback(self) -> None:
        en_synopsis = "A young painter walks beneath the cherry blossom forest searching for true beauty."

        # 1. Google gtx translates cleanly when MyMemory is rate-limited
        def gtx_opener(req, _timeout):
            u = req.full_url
            if "translate.googleapis.com/translate_a/single" in u:
                if "tl=ja" in u:
                    return _FakeResp(
                        json.dumps([[["若い画家が桜の森の下を歩き、真の美しさを探し求める物語です。", en_synopsis]]]).encode("utf-8")
                    )
                if "tl=zh-CN" in u:
                    return _FakeResp(
                        json.dumps([[["一名年轻画家漫步在樱花森林之下，追寻真正之美。", en_synopsis]]]).encode("utf-8")
                    )
            raise OSError("rate limited")

        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            ja_gtx = localize_description(en_synopsis, "ja", title="サクラノ刻", cache_root=cdir, opener=gtx_opener)
            zh_gtx = localize_description(en_synopsis, "zh", title="樱之刻", cache_root=cdir, opener=gtx_opener)
            self.assertIn("桜の森の下", ja_gtx)
            self.assertIn("樱花森林", zh_gtx)

        # 2. Microsoft Edge Translator takes over when Google is blocked and MyMemory fails
        def edge_opener(req, _timeout):
            u = req.full_url
            if "edge.microsoft.com/translate/auth" in u:
                return _FakeResp(b"eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.sig1234567890")
            if "api-edge.cognitive.microsofttranslator.com/translate" in u:
                if "to=ja" in u:
                    return _FakeResp(
                        json.dumps([{"translations": [{"text": "若い画家は桜の森の下を歩きながら芸術の意味を見つめます。", "to": "ja"}]}]).encode("utf-8")
                    )
                if "to=zh-Hans" in u:
                    return _FakeResp(
                        json.dumps([{"translations": [{"text": "年轻的画家走在樱花树林下，思索艺术与人生的意义。", "to": "zh-Hans"}]}]).encode("utf-8")
                    )
            raise OSError("blocked")

        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            ja_edge = localize_description(en_synopsis, "ja", title="サクラノ刻", cache_root=cdir, opener=edge_opener)
            zh_edge = localize_description(en_synopsis, "zh", title="樱之刻", cache_root=cdir, opener=edge_opener)
            self.assertIn("桜の森の下", ja_edge)
            self.assertIn("樱花树林", zh_edge)

        # 3. Wikipedia fallback resolves full-width dash subtitled titles via base-title search
        def wiki_opener(req, _timeout):
            u = req.full_url
            if "ja.wikipedia.org/w/api.php" in u:
                if "list=search" in u:
                    return _FakeResp(
                        json.dumps({"query": {"search": [{"title": "サクラノ刻 -櫻の森の下を歩む-"}]}}).encode("utf-8")
                    )
                if "titles=%E3%82%B5%E3%82%AF%E3%83%A9%E3%83%8E%E5%88%BB+-%E6%AB%BB%E3%81%AE%E6%A3%AE%E3%81%AE%E4%B8%8B%E3%82%92%E6%AD%A9%E3%82%80-" in u:
                    return _FakeResp(
                        json.dumps(
                            {
                                "query": {
                                    "pages": {
                                        "12345": {
                                            "extract": "『サクラノ刻 -櫻の森の下を歩む-』は、枕より発売された恋愛アドベンチャーゲームです。"
                                        }
                                    }
                                }
                            }
                        ).encode("utf-8")
                    )
                return _FakeResp(json.dumps({"query": {"pages": {"-1": {}}}}).encode("utf-8"))
            raise OSError("offline")

        with tempfile.TemporaryDirectory() as td:
            ja_wiki = localize_description(
                en_synopsis,
                "ja",
                title="サクラノ刻－櫻の森の下を歩む－",
                cache_root=Path(td),
                opener=wiki_opener,
                fallback_to_source=False,
            )
            self.assertIn("恋愛アドベンチャーゲーム", ja_wiki)

    def test_metadata_source_routing_ymgal_vndb_and_env_dialog(self) -> None:
        from galgame_manager.core.metadata import (
            METADATA_SOURCE_AUTO,
            METADATA_SOURCE_VNDB,
            METADATA_SOURCE_YMGAL,
            get_metadata_source,
            query_ymgal_titles,
            resolve_effective_metadata_source,
            set_metadata_source,
        )

        # 1. Settings persistence and automatic language routing (zh -> YMGal, ja/en -> VNDB)
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "settings.json"
            self.assertEqual(get_metadata_source(cfg), METADATA_SOURCE_AUTO)
            self.assertEqual(resolve_effective_metadata_source("zh", path=cfg), METADATA_SOURCE_YMGAL)
            self.assertEqual(resolve_effective_metadata_source("ja", path=cfg), METADATA_SOURCE_VNDB)
            self.assertEqual(resolve_effective_metadata_source("en", path=cfg), METADATA_SOURCE_VNDB)

            set_metadata_source(METADATA_SOURCE_VNDB, cfg)
            self.assertEqual(get_metadata_source(cfg), METADATA_SOURCE_VNDB)
            self.assertEqual(resolve_effective_metadata_source("zh", path=cfg), METADATA_SOURCE_VNDB)

            set_metadata_source(METADATA_SOURCE_AUTO, cfg)
            self.assertEqual(get_metadata_source(cfg), METADATA_SOURCE_AUTO)

        # 2. YMGal Open API token + list search + archive detail (native Chinese synopsis)
        def ymgal_opener(req, _timeout):
            u = req.full_url
            if "/oauth/token" in u:
                return _FakeResp(json.dumps({"access_token": "tok_test", "expires_in": 3600}).encode("utf-8"))
            if "/open/archive/search-game" in u:
                self.assertEqual(req.get_header("Authorization"), "Bearer tok_test")
                self.assertEqual(req.get_header("Version"), "1")
                return _FakeResp(
                    json.dumps(
                        {
                            "success": True,
                            "code": 0,
                            "data": {
                                "result": [
                                    {
                                        "id": 17816,
                                        "name": "大図書館の羊飼い",
                                        "chineseName": "大图书馆的饲羊人",
                                        "mainImg": "https://cdn.ymgal.games/archive/main/c7/demo.webp",
                                        "orgName": "オーガスト",
                                        "releaseDate": "2013-01-25",
                                    }
                                ]
                            },
                        }
                    ).encode("utf-8")
                )
            if "/open/archive?gid=17816" in u:
                return _FakeResp(
                    json.dumps(
                        {
                            "success": True,
                            "code": 0,
                            "data": {
                                "game": {
                                    "introduction": "围绕汐美学园图书部展开的青春恋爱故事。",
                                    "extensionName": [{"name": "A Good Librarian Like a Good Shepherd"}],
                                }
                            },
                        }
                    ).encode("utf-8")
                )
            raise AssertionError(f"Unexpected URL: {u}")

        ym_matches = query_ymgal_titles("大図書館の羊飼い", lang="zh", opener=ymgal_opener)
        self.assertEqual(len(ym_matches), 1)
        ym = ym_matches[0]
        self.assertEqual(ym.source, METADATA_SOURCE_YMGAL)
        self.assertEqual(ym.official_title, "大图书馆的饲羊人")
        self.assertEqual(ym.titles.get("ja"), "大図書館の羊飼い")
        self.assertEqual(ym.titles.get("en"), "A Good Librarian Like a Good Shepherd")
        self.assertEqual(ym.developer, "オーガスト")
        self.assertEqual(ym.released, "2013-01-25")
        self.assertIn("汐美学园", ym.description_for("zh", strict=True))
        self.assertEqual(ym.ordered_cover_urls(), ["https://cdn.ymgal.games/archive/main/c7/demo.webp"])

        # 3. Auto routing selects YMGal for zh and falls back to VNDB when empty
        called_hosts: list[str] = []

        def fallback_opener(req, _timeout):
            u = req.full_url
            called_hosts.append(u)
            if "ymgal.games/oauth/token" in u:
                return _FakeResp(json.dumps({"access_token": "tok2", "expires_in": 3600}).encode("utf-8"))
            if "ymgal.games/open/archive/search-game" in u:
                return _FakeResp(json.dumps({"success": True, "code": 0, "data": {"result": []}}).encode("utf-8"))
            if "api.vndb.org/kana/vn" in u:
                return _FakeResp(
                    json.dumps(
                        {
                            "results": [
                                {
                                    "id": "v1",
                                    "title": "Fallback VN",
                                    "alttitle": "フォールバック",
                                    "olang": "ja",
                                    "released": "2020-01-01",
                                    "titles": [{"lang": "zh-Hans", "title": "兜底视觉小说", "official": True, "main": False}],
                                    "developers": [{"name": "Dev", "original": "Dev"}],
                                    "image": {"url": "https://t.vndb.org/cv/fb.jpg", "dims": [600, 900]},
                                }
                            ]
                        }
                    ).encode("utf-8")
                )
            return _FakeResp(b"{}")

        fb_matches, _ = detect_official_title(["兜底视觉小说"], lang="zh", source="auto", opener=fallback_opener)
        self.assertEqual(len(fb_matches), 1)
        self.assertEqual(fb_matches[0].source, METADATA_SOURCE_VNDB)
        self.assertTrue(any("ymgal.games" in u for u in called_hosts))
        self.assertTrue(any("api.vndb.org" in u for u in called_hosts))

        # 4. EnvironmentDialog places Metadata Source right above SteamGridDB, removes Steam status,
        # WinetricksDialog uses compact componentCardBox (no QCheckBox), and global auto-hide scrollbars are wired
        env_txt = (SRC_ROOT / "gui" / "env_dialog.py").read_text(encoding="utf-8")
        app_txt = (SRC_ROOT / "gui" / "app.py").read_text(encoding="utf-8")
        self.assertIn("sgdb_row_idx = meta_row_idx + 1", env_txt)
        self.assertNotIn("env_row_steam", env_txt)
        self.assertIn("self._combo_meta_source = CleanComboBox()", env_txt)
        self.assertIn("env_row_meta_source", env_txt)
        self.assertIn("env_meta_source_auto", env_txt)
        self.assertIn("env_meta_source_ymgal", env_txt)
        self.assertIn("env_meta_source_vndb", env_txt)
        self.assertNotIn("QCheckBox", env_txt)
        self.assertIn('options_box.setObjectName("componentCardBox")', env_txt)
        self.assertIn('btn.setObjectName("componentOption")', env_txt)
        self.assertIn("AutoHideScrollBarManager", app_txt)
        self.assertIn('QScrollBar[idleHidden="true"]::handle:vertical', app_txt)
        from galgame_manager.i18n import TRANSLATIONS
        for lc in ("zh", "ja", "en"):
            for k in ("env_meta_source_auto", "env_meta_source_ymgal", "env_meta_source_vndb"):
                val = TRANSLATIONS[lc][k]
                self.assertNotIn("(", val)
                self.assertNotIn("（", val)

        # 5. Covers default to VNDB, synopsis supports any-language translation/fallback,
        # and per-game Cover Source button is in More + right-click menu
        from galgame_manager.core.metadata import (
            COVER_SOURCE_VNDB,
            COVER_SOURCE_YMGAL,
            detect_synopsis_language,
            normalize_cover_source,
        )
        from galgame_manager.core.models import select_localized_description

        self.assertEqual(normalize_cover_source(""), COVER_SOURCE_VNDB)
        self.assertEqual(normalize_cover_source("unknown"), COVER_SOURCE_VNDB)
        self.assertEqual(normalize_cover_source("ymgal"), COVER_SOURCE_YMGAL)

        zh_src = "这是一段来自月幕的原生中文游戏简介，讲述汐美学园图书部的青春物语。"
        self.assertEqual(detect_synopsis_language(zh_src), "zh")
        self.assertEqual(
            select_localized_description("", {"zh": zh_src}, "ja", strict=True),
            "",
        )
        self.assertEqual(
            select_localized_description("", {"zh": zh_src}, "ja", strict=False),
            zh_src,
        )

        # Auto-translate zh -> ja and zh -> en via Google GTX with detected source language
        def multi_lang_opener(req, _timeout):
            u = req.full_url
            if "translate.googleapis.com" in u:
                if "sl=zh-CN&tl=ja" in u:
                    return _FakeResp(
                        json.dumps([[["汐美学園図書部の青春物語を描く作品です。", zh_src]]]).encode("utf-8")
                    )
                if "sl=zh-CN&tl=en" in u:
                    return _FakeResp(
                        json.dumps([[["A youth story set in the Shiomi Academy library club.", zh_src]]]).encode("utf-8")
                    )
            raise OSError("offline")

        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            ja_from_zh = localize_description(zh_src, "ja", cache_root=cdir, opener=multi_lang_opener)
            en_from_zh = localize_description(zh_src, "en", cache_root=cdir, opener=multi_lang_opener)
            self.assertIn("汐美学園", ja_from_zh)
            self.assertIn("Shiomi Academy", en_from_zh)

            # When completely offline, fallback_to_source=True keeps the other-language synopsis
            offline_fb = localize_description(
                zh_src,
                "ja",
                cache_root=Path(td) / "empty",
                opener=lambda _r, _t: (_ for _ in ()).throw(OSError("offline")),
                fallback_to_source=True,
            )
            self.assertEqual(offline_fb, zh_src)

        mw_txt = (SRC_ROOT / "gui" / "main_window.py").read_text(encoding="utf-8")
        self.assertIn('("btn_lib_cover_source", self._lib_cover_source)', mw_txt)
        self.assertIn("class CoverSourceDialog(QDialog):", mw_txt)
        self.assertIn("class _GameCoverSourceWorker(QThread):", mw_txt)
        self.assertIn("cover_src = normalize_cover_source(game.cover_source)", mw_txt)
        self.assertNotIn("self._cover_upscaler.request(", mw_txt)

        # 7. Audit regression checks: PatchUpdateDialog fixed info box, GameSettingsDialog preserves launch_mode,
        # GameLibrary.get exists, and read_steam_shortcuts supports user_id
        patch_txt = (SRC_ROOT / "gui" / "patch_dialog.py").read_text(encoding="utf-8")
        self.assertIn("info_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)", patch_txt)
        self.assertIn("self.edit_target.setFixedHeight(36)", patch_txt)
        self.assertIn("self.files_edit.setMinimumHeight(100)", patch_txt)
        gs_txt = (SRC_ROOT / "gui" / "game_settings_dialog.py").read_text(encoding="utf-8")
        self.assertIn("launch_mode=existing.launch_mode", gs_txt)
        from galgame_manager.core.library import GameLibrary
        from galgame_manager.core.steam import compose_game_launch_options, read_steam_shortcuts
        import inspect
        self.assertTrue(hasattr(GameLibrary, "get"))
        self.assertIn("user_id", inspect.signature(read_steam_shortcuts).parameters)

        # 8. Final audit regression checks:
        # - compose_game_launch_options preserves STEAM_COMPAT_MOUNTS and disc-mount wrappers
        # - gm-cunny-launch avoids duplicating custom CLI args already passed by Steam
        # - _SteamLaunchWorker emits launch_failed on unexpected exceptions
        # - proton_downloader blocks escaping relative symlinks and invalid tags
        composed_wrap = compose_game_launch_options(
            'STEAM_COMPAT_DATA_PATH=/tmp/pfx STEAM_COMPAT_MOUNTS=/mnt/disc /home/deck/.local/share/Galgame_Manager/wrappers/demo.sh %command%',
            launcher_path=Path("/home/deck/.local/share/Galgame_Manager/bin/gm-cunny-launch"),
            game_id="demo_id",
            launch_locale="ja_JP.UTF-8",
            custom_launch_options="--windowed",
        )
        self.assertIn("STEAM_COMPAT_DATA_PATH=/tmp/pfx", composed_wrap)
        self.assertIn("STEAM_COMPAT_MOUNTS=/mnt/disc", composed_wrap)
        self.assertIn("/wrappers/demo.sh", composed_wrap)
        self.assertTrue(composed_wrap.endswith("%command% --windowed"))

        cunny_src = (SRC_ROOT / "core" / "cunny.py").read_text(encoding="utf-8")
        self.assertIn("if extra_args and cmd[-len(extra_args):] != extra_args:", cunny_src)

        steam_worker_src = mw_txt.split("class _SteamLaunchWorker(QThread):", 1)[1].split("class _ImportGameWorker", 1)[0]
        except_part = steam_worker_src.rsplit("except Exception as exc:", 1)[1]
        self.assertIn("self.launch_failed.emit(game.game_id)", except_part)

        from galgame_manager.core.proton_downloader import _safe_extract_tar_gz, download_and_install_ge_proton
        import tarfile as _tarfile
        with tempfile.TemporaryDirectory() as td_sec:
            sec_root = Path(td_sec)
            bad_tar = sec_root / "escape.tar.gz"
            with _tarfile.open(bad_tar, "w:gz") as tf:
                ti = _tarfile.TarInfo("GE-Proton/link")
                ti.type = _tarfile.SYMTYPE
                ti.linkname = "../../../etc/passwd"
                tf.addfile(ti)
            with self.assertRaises(RuntimeError):
                _safe_extract_tar_gz(bad_tar, sec_root / "out")
            with self.assertRaises(RuntimeError):
                download_and_install_ge_proton("../evil", steam_root=sec_root)

    def test_readme_formatting_rules(self) -> None:
        repo_root = SRC_ROOT.parents[1]
        emoji_re = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]")
        for fname in ("README.md", "README_CN.md", "README_EN.md", "README_JA.md"):
            text = (repo_root / fname).read_text(encoding="utf-8")
            self.assertNotIn("；", text, f"{fname} contains Chinese semicolon")
            self.assertNotIn("：", text, f"{fname} contains Chinese colon")
            self.assertIsNone(emoji_re.search(text), f"{fname} contains emoji")
            in_code = False
            for idx, line in enumerate(text.splitlines(), 1):
                s = line.strip()
                if s.startswith("```"):
                    in_code = not in_code
                    continue
                if in_code or not s:
                    continue
                stripped_urls = re.sub(r"https?://\S+", "", s)
                self.assertNotIn(";", stripped_urls, f"{fname}:{idx} contains ';'")
                self.assertNotIn(":", stripped_urls, f"{fname}:{idx} contains ':'")
                self.assertFalse(s.endswith("。"), f"{fname}:{idx} ends with '。'")
                self.assertFalse(s.endswith("."), f"{fname}:{idx} ends with '.'")


if __name__ == "__main__":
    unittest.main()
