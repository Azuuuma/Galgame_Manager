"""Tests for zh/ja/en translations, default path, naming, and GUI helpers."""

from __future__ import annotations

import ast
import os
import re
import string
import tempfile
import unittest
from pathlib import Path

from galgame_manager.config import __version__, cache_dir, data_dir, default_prefixes_dir
from galgame_manager.core.disc_image import disc_sort_key
from galgame_manager.core.library import safe_folder_name
from galgame_manager.i18n import (
    SUPPORTED_LANGUAGES,
    TRANSLATIONS,
    detect_system_language,
    get_language,
    has_saved_language,
    load_language,
    set_language,
    tr,
)

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "galgame_manager"


def _placeholders(template: str) -> set[str]:
    formatter = string.Formatter()
    return {field for _, field, _, _ in formatter.parse(template) if field is not None}


class I18nAndConfigTests(unittest.TestCase):
    def test_all_languages_have_identical_keys_and_placeholders(self) -> None:
        codes = [code for code, _ in SUPPORTED_LANGUAGES]
        self.assertEqual(set(codes), {"zh", "ja", "en"})
        zh_keys = set(TRANSLATIONS["zh"].keys())
        for code in codes:
            self.assertEqual(
                set(TRANSLATIONS[code].keys()),
                zh_keys,
                f"Key mismatch in language '{code}'",
            )
            for key, val in TRANSLATIONS[code].items():
                self.assertTrue(val.strip(), f"Empty translation for {code}.{key}")
                self.assertEqual(
                    _placeholders(val),
                    _placeholders(TRANSLATIONS["zh"][key]),
                    f"Placeholder mismatch in {code}.{key}",
                )

    def test_every_tr_call_in_source_exists(self) -> None:
        zh_keys = set(TRANSLATIONS["zh"].keys())
        missing: list[str] = []
        for py_file in sorted(SRC_ROOT.rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "tr":
                    if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                        key = node.args[0].value
                        if key not in zh_keys:
                            missing.append(f"{py_file.name}:{node.lineno}: {key}")
        self.assertEqual(missing, [], f"Undefined tr() keys: {missing}")

    def test_no_shutdown_steam_invoked_in_gui_or_cli(self) -> None:
        for rel in ("gui/main_window.py", "cli.py"):
            txt = (SRC_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("shutdown_steam", txt, f"{rel} should not auto-close Steam")

    def test_language_persistence_and_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_xdg = os.environ.get("XDG_DATA_HOME")
            old_cfg = os.environ.get("XDG_CONFIG_HOME")
            old_lang = os.environ.get("LANG")
            old_language = os.environ.pop("LANGUAGE", None)
            old_all = os.environ.pop("LC_ALL", None)
            old_msg = os.environ.pop("LC_MESSAGES", None)
            os.environ["XDG_DATA_HOME"] = td
            os.environ["XDG_CONFIG_HOME"] = str(Path(td) / "cfg")
            try:
                self.assertFalse(has_saved_language())
                os.environ["LANG"] = "ja_JP.UTF-8"
                self.assertEqual(load_language(), "ja")
                self.assertEqual(tr("tab_install"), TRANSLATIONS["ja"]["tab_install"])

                # KDE LANGUAGE overrides generic LANG, and plasma-localerc works when env is unset
                os.environ["LANG"] = "en_US.UTF-8"
                os.environ["LANGUAGE"] = "ja_JP:zh_CN"
                self.assertEqual(load_language(), "ja")
                os.environ.pop("LANGUAGE", None)
                os.environ.pop("LANG", None)
                cfg_dir = Path(td) / "cfg"
                cfg_dir.mkdir(parents=True, exist_ok=True)
                (cfg_dir / "plasma-localerc").write_text("[Formats]\nLANG=ja_JP.UTF-8\n", encoding="utf-8")
                self.assertEqual(load_language(), "ja")
                self.assertFalse(has_saved_language())

                set_language("en", persist=True)
                self.assertTrue(has_saved_language())
                self.assertEqual(get_language(), "en")
                # Corrupt settings.json recovers cleanly on next save
                (Path(td) / "Galgame_Manager" / "settings.json").write_text("{broken json", encoding="utf-8")
                self.assertFalse(has_saved_language())
                set_language("ja", persist=True)
                self.assertTrue(has_saved_language())
                self.assertEqual(load_language(), "ja")
                set_language("en", persist=True)
                os.environ["LANG"] = "zh_CN.UTF-8"
                # Persisted choice overrides environment LANG
                self.assertEqual(load_language(), "en")
                self.assertEqual(tr("btn_start_install"), TRANSLATIONS["en"]["btn_start_install"])
                self.assertEqual(detect_system_language(default="ja"), "zh")

                # Non-string language value in settings.json does not crash normalize_lang/load_language
                from galgame_manager.i18n import normalize_lang

                self.assertIsNone(normalize_lang(123))
                self.assertIsNone(normalize_lang(["zh"]))
                (Path(td) / "Galgame_Manager" / "settings.json").write_text('{"language": 42}', encoding="utf-8")
                self.assertFalse(has_saved_language())
                self.assertEqual(load_language(), "zh")
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_xdg
                if old_cfg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_cfg
                if old_lang is None:
                    os.environ.pop("LANG", None)
                else:
                    os.environ["LANG"] = old_lang
                if old_language is not None:
                    os.environ["LANGUAGE"] = old_language
                if old_all is not None:
                    os.environ["LC_ALL"] = old_all
                if old_msg is not None:
                    os.environ["LC_MESSAGES"] = old_msg
                set_language("zh", persist=False)

    def test_default_save_dir_and_version(self) -> None:
        self.assertEqual(__version__, "1.0.0")
        self.assertFalse(__version__.startswith("v"))
        self.assertEqual(data_dir().name, "Galgame_Manager")
        self.assertEqual(cache_dir().name, "Galgame_Manager")
        self.assertEqual(default_prefixes_dir(), Path.home() / "Documents" / "Galgame")
        self.assertEqual(TRANSLATIONS["zh"]["app_title"], "Galgame 管理器")
        self.assertEqual(TRANSLATIONS["ja"]["app_title"], "Galgame マネージャー")
        self.assertEqual(TRANSLATIONS["en"]["app_title"], "Visual Novel Manager")
        self.assertNotIn("_", TRANSLATIONS["zh"]["app_title"])
        self.assertNotIn("_", TRANSLATIONS["ja"]["app_title"])
        self.assertNotIn("_", TRANSLATIONS["en"]["app_title"])
        self.assertEqual(TRANSLATIONS["zh"]["tab_install"], "安装")
        self.assertEqual(TRANSLATIONS["ja"]["tab_install"], "インストール")
        self.assertEqual(TRANSLATIONS["en"]["tab_install"], "Install")
        self.assertEqual(TRANSLATIONS["zh"]["tab_library"], "游戏")
        self.assertEqual(TRANSLATIONS["ja"]["tab_library"], "ゲーム")
        self.assertEqual(TRANSLATIONS["en"]["tab_library"], "Games")
        self.assertEqual(TRANSLATIONS["zh"]["btn_lib_update"], "更新")
        self.assertEqual(TRANSLATIONS["zh"]["btn_lib_open_proton_dir"], "打开游戏目录")
        self.assertEqual(TRANSLATIONS["zh"]["patch_mode_extract"], "直接解压并覆盖")
        self.assertEqual(TRANSLATIONS["zh"]["patch_mode_container"], "Proton 容器执行")
        self.assertEqual(TRANSLATIONS["ja"]["patch_mode_extract"], "直接展開して上書き")
        self.assertEqual(TRANSLATIONS["ja"]["patch_mode_container"], "Proton コンテナで実行")
        self.assertEqual(safe_folder_name("Angel Beats! -1st beat-"), "Angel Beats! -1st beat-")
        self.assertEqual(safe_folder_name("Fate/stay night: Realta?"), "Fate stay night Realta")
        self.assertEqual(safe_folder_name("ヨスガノソラ"), "ヨスガノソラ")

    def test_env_dialog_removed_requested_buttons(self) -> None:
        txt = (SRC_ROOT / "gui" / "env_dialog.py").read_text(encoding="utf-8")
        for forbidden in (
            "open_discover_protonup",
            "plasma-discover",
            "_ExtrasWorker",
            "relaunch_steam",
            "env_btn_discover",
            "env_btn_extras",
            "env_btn_start_steam",
            "env_btn_shortcut",
            "_recreate_shortcut",
            "create_desktop_shortcuts",
            "btn_game_settings",
            "_open_game_settings",
        ):
            self.assertNotIn(forbidden, txt)
        self.assertIn("env_row_version", txt)
        self.assertIn("_apply_column_alignment", txt)
        # Save button sits directly left of Close button in the bottom action row
        p_log = txt.index("self._btn_export_log,")
        p_lang = txt.index("self._btn_lang,")
        p_save = txt.index("self._btn_sgdb_save,")
        p_close = txt.index("self._btn_close,")
        self.assertLess(p_log, p_lang)
        self.assertLess(p_lang, p_save)
        self.assertLess(p_save, p_close)
        self.assertIn("TextFormat.PlainText", txt)
        self.assertIn("adjustSize", txt)
        self.assertNotIn("572", txt)
        self.assertIn("grid.addWidget(ver_label, 0, 2)", txt)
        self.assertIn("ver_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)", txt)
        self.assertNotIn("QFormLayout", txt)

    def test_library_toolbar_order_and_log_export(self) -> None:
        txt = (SRC_ROOT / "gui" / "main_window.py").read_text(encoding="utf-8")
        for forbidden in ("btn_lib_sync", "btn_lib_reg", "_SyncSteamWorker", "_lib_import_reg", "_lib_sync_steam"):
            self.assertNotIn(forbidden, txt)
        expected_more_order = [
            "btn_lib_launch_settings",
            "btn_lib_cunny",
            "btn_lib_proton",
            "btn_lib_open_proton_dir",
            "btn_lib_steam_art",
            "btn_lib_update",
            "btn_lib_remove",
        ]
        positions = [txt.index(f'("{k}"') for k in expected_more_order]
        self.assertEqual(positions, sorted(positions), "Library More menu actions are not in requested order")
        self.assertNotIn('"btn_lib_open_dir"', txt)
        self.assertNotIn('"btn_lib_winecfg"', txt)
        # Log views removed from all GUI screens (background logging); export log in EnvironmentDialog
        for gui_py in (SRC_ROOT / "gui").glob("*.py"):
            gui_txt = gui_py.read_text(encoding="utf-8")
            self.assertNotIn("self.log_view", gui_txt, f"{gui_py.name} still has log_view")
            self.assertNotIn("self.log_box", gui_txt, f"{gui_py.name} still has log_box")
        self.assertIn("self._log_lines", txt)
        patch_txt = (SRC_ROOT / "gui" / "patch_dialog.py").read_text(encoding="utf-8")
        self.assertIn("self.log_forwarded.emit", patch_txt)
        env_txt = (SRC_ROOT / "gui" / "env_dialog.py").read_text(encoding="utf-8")
        self.assertIn("btn_export_log", env_txt)
        self.assertIn("self.log_forwarded.emit", env_txt)
        # Qt built-in translator & clean QMenu styling for zh/ja/en context menus
        app_txt = (SRC_ROOT / "gui" / "app.py").read_text(encoding="utf-8")
        self.assertIn("apply_qt_language", app_txt)
        self.assertIn("qtbase_zh_CN", app_txt)
        self.assertIn("qtbase_ja", app_txt)
        self.assertIn("QMenu::item:selected", app_txt)
        # Pre-install lookup dialog, auto-restart Steam, and no JP locale checkbox in advanced panel
        self.assertIn("class TitleSelectDialog", txt)
        self.assertIn("class SteamSettingsDialog", txt)
        self.assertIn("self.combo_locale = CleanComboBox()", txt)
        self.assertIn("self.combo_launch_mode = CleanComboBox()", txt)
        self.assertNotIn("QCheckBox", txt)
        self.assertEqual(TRANSLATIONS["zh"]["steam_cfg_locale_jp"], "ja_JP.UTF-8")
        self.assertEqual(TRANSLATIONS["zh"]["steam_cfg_locale_cn"], "zh_CN.UTF-8")
        self.assertEqual(TRANSLATIONS["zh"]["steam_cfg_locale_en"], "en_US.UTF-8")
        self.assertEqual(TRANSLATIONS["zh"]["btn_lib_steam_art"], "Steam设置/封面")
        self.assertEqual(TRANSLATIONS["ja"]["btn_lib_steam_art"], "Steam設定/カバー")
        self.assertEqual(TRANSLATIONS["en"]["btn_lib_steam_art"], "Steam Settings / Art")
        self.assertNotIn("chk_steam_jp_locale", txt)
        self.assertIn("def _confirm_steam_restart", txt)
        self.assertIn("restart_steam = self._confirm_steam_restart()", txt)
        self.assertNotIn("restart_steam=self.add_to_steam", txt)
        self.assertNotIn("restart_steam=True", txt)
        self.assertNotIn("btn_lookup_install_name", txt)
        # Running bar order: Force Terminate button sits above inline disc-switch buttons
        stop_pos = txt.index("run_col.addWidget(self.btn_inline_stop)")
        disc_pos = txt.index("run_col.addWidget(self.inline_disc_bar)")
        self.assertLess(stop_pos, disc_pos, "inline_disc_bar should sit below btn_inline_stop")

    def test_natural_disc_sorting_and_trailing_index_regex(self) -> None:
        names = [Path("WA2_EE_10.ISO"), Path("WA2_EE_2.ISO"), Path("WA2_EE_1.ISO")]
        ordered = [p.name for p in sorted(names, key=disc_sort_key)]
        self.assertEqual(ordered, ["WA2_EE_1.ISO", "WA2_EE_2.ISO", "WA2_EE_10.ISO"])

        rx = re.compile(r"^(.*?)[\s_\-\.]+(\d+)$")
        m1 = rx.match("WA2_EE_1")
        m2 = rx.match("WA2_EE_2")
        assert m1 and m2
        self.assertEqual(m1.group(1), "WA2_EE")
        self.assertEqual(m2.group(1), "WA2_EE")

    def test_no_trailing_or_post_paren_periods_and_hd_icon_assets(self) -> None:
        ext_re = re.compile(r"\.(exe|msi|iso|mdf|mds|md0|bin|cue|img|nrg|reg|txt|ini|inf|log|sh)$", re.I)
        for code, table in TRANSLATIONS.items():
            for key, val in table.items():
                for line in val.split("\n"):
                    self.assertNotIn("。", line, f"Unexpected '。' in {code}.{key}: {val!r}")
                    self.assertFalse(
                        bool(re.search(r"(?:）。|\)\.(?!\.\.)|(?<!\.)\.\)|。\)|。）)", line)),
                        f"Unexpected period next to paren in {code}.{key}: {val!r}",
                    )
                    if re.search(r"(?<!\.)\.$", line) and not ext_re.search(line):
                        self.fail(f"Unexpected trailing '.' in {code}.{key}: {val!r}")

        svg_path = SRC_ROOT / "assets" / "app_icon.svg"
        self.assertTrue(svg_path.is_file(), "Missing bundled vector app_icon.svg")
        svg_text = svg_path.read_text(encoding="utf-8")
        self.assertIn('viewBox="0 0 64 64"', svg_text)

        app_txt = (SRC_ROOT / "gui" / "app.py").read_text(encoding="utf-8")
        self.assertIn('setDesktopFileName("galgame_manager")', app_txt)
        self.assertIn("setWindowIcon(app_icon)", app_txt)

    def test_no_duplicate_class_or_method_definitions(self) -> None:
        duplicates: list[str] = []
        for py_file in sorted(SRC_ROOT.rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            seen_top: dict[str, int] = {}
            for node in tree.body:
                if isinstance(node, (ast.ClassDef, ast.FunctionDef)):
                    if node.name in seen_top:
                        duplicates.append(
                            f"{py_file.name}: duplicate {node.name} at lines {seen_top[node.name]} and {node.lineno}"
                        )
                    seen_top[node.name] = node.lineno
                    if isinstance(node, ast.ClassDef):
                        seen_m: dict[str, int] = {}
                        for sub in node.body:
                            if isinstance(sub, ast.FunctionDef):
                                if sub.name in seen_m:
                                    duplicates.append(
                                        f"{py_file.name}:{node.name}: duplicate {sub.name} at lines {seen_m[sub.name]} and {sub.lineno}"
                                    )
                                seen_m[sub.name] = sub.lineno
        self.assertEqual(duplicates, [], f"Duplicate definitions found: {duplicates}")

    def test_no_unused_i18n_keys(self) -> None:
        used_keys: set[str] = set()
        for py_file in sorted(SRC_ROOT.rglob("*.py")):
            if py_file.name == "i18n.py":
                continue
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "tr":
                    if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                        used_keys.add(node.args[0].value)
                elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in TRANSLATIONS["zh"]:
                    used_keys.add(node.value)
        unused = sorted(set(TRANSLATIONS["zh"].keys()) - used_keys)
        self.assertEqual(unused, [], f"Unused i18n keys: {unused}")

    def test_english_only_source_and_comments(self) -> None:
        import io
        import tokenize

        cjk_re = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
        offenders: list[str] = []

        # Non-i18n source files must contain zero CJK characters anywhere (code, comments, strings).
        for py_file in sorted(SRC_ROOT.rglob("*.py")):
            if py_file.name == "i18n.py":
                continue
            src_text = py_file.read_text(encoding="utf-8")
            for idx, line in enumerate(src_text.splitlines(), 1):
                if cjk_re.search(line):
                    offenders.append(f"{py_file.relative_to(SRC_ROOT)}:{idx}")

        # All comments across src/ and tests/ must be English-only.
        tests_root = SRC_ROOT.parents[1] / "tests"
        for py_file in list(sorted(SRC_ROOT.rglob("*.py"))) + list(sorted(tests_root.rglob("*.py"))):
            src_text = py_file.read_text(encoding="utf-8")
            for tok in tokenize.generate_tokens(io.StringIO(src_text).readline):
                if tok.type == tokenize.COMMENT and cjk_re.search(tok.string):
                    offenders.append(f"{py_file.name}:{tok.start[0]} comment")

        self.assertEqual(offenders, [], f"Non-English source/comments found: {offenders}")

    def test_cli_parser_english_help(self) -> None:
        from galgame_manager.cli import build_parser

        cjk_re = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
        parser = build_parser()
        help_text = parser.format_help()
        self.assertFalse(bool(cjk_re.search(help_text)), "CLI help contains non-English text")
        for sub in ("inspect", "protons", "list", "import-reg", "install"):
            self.assertIn(sub, help_text)

    def test_no_double_underscore_filenames(self) -> None:
        repo_root = SRC_ROOT.parents[1]
        offenders: list[str] = []
        for base in (repo_root / "src", repo_root / "tests"):
            for path in sorted(base.rglob("*")):
                if "__pycache__" in path.parts:
                    continue
                if path.is_file() and "__" in path.name:
                    offenders.append(str(path.relative_to(repo_root)))
        self.assertEqual(offenders, [], f"Double-underscore filenames found: {offenders}")

    def test_main_module_and_launcher_version(self) -> None:
        import subprocess
        import sys

        repo_root = SRC_ROOT.parents[1]
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONPATH"] = str(repo_root / "src")
        res = subprocess.run(
            [sys.executable, "-m", "galgame_manager.main", "--version"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(__version__, res.stdout)

        launcher = repo_root / "run_galgame_manager.sh"
        res2 = subprocess.run(
            ["bash", str(launcher), "--version"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertIn(__version__, res2.stdout)

    def test_gui_symmetric_four_side_margins_and_list_spacing(self) -> None:
        margin_re = re.compile(r"setContentsMargins\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)")
        asymmetric: list[str] = []
        for gui_py in sorted((SRC_ROOT / "gui").glob("*.py")):
            text = gui_py.read_text(encoding="utf-8")
            for idx, line in enumerate(text.splitlines(), 1):
                m = margin_re.search(line)
                if not m:
                    continue
                vals = tuple(int(g) for g in m.groups())
                # Allow only the right cover column top offset matching QGroupBox margin-top (26px).
                if vals == (0, 26, 0, 0):
                    continue
                if len(set(vals)) != 1:
                    asymmetric.append(f"{gui_py.name}:{idx}: {vals}")
        self.assertEqual(asymmetric, [], f"Asymmetric 4-side margins found: {asymmetric}")

        mw_txt = (SRC_ROOT / "gui" / "main_window.py").read_text(encoding="utf-8")
        self.assertIn("list_widget.setSpacing(6)", mw_txt)
        self.assertIn("self.list_widget.setSpacing(6)", mw_txt)
        self.assertNotIn("list_widget.setSpacing(4)", mw_txt)


if __name__ == "__main__":
    unittest.main()
