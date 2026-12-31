"""Qt application entry point, i18n initialization, and clean light theme."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from PySide6.QtCore import QEvent, QLibraryInfo, QLocale, QObject, Qt, QTimer, QTranslator
from PySide6.QtGui import QColor, QIcon, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QInputDialog,
    QLabel,
    QLayout,
    QMenu,
    QMessageBox,
    QProxyStyle,
    QPushButton,
    QSizePolicy,
    QStyle,
)

from ..config import cache_dir
from ..core.desktop import app_icon_svg_path, ensure_hicolor_app_icon
from ..core.steam_artwork import encode_rgba_png
from ..core.utils import atomic_write_bytes
from ..i18n import (
    detect_system_language,
    get_language,
    has_saved_language,
    load_language,
    normalize_lang,
    set_language,
    tr,
)
from .main_window import MainWindow
from .widgets import (
    cleanup_detached_qthreads,
    stop_qthread_gracefully,
    wait_qthreads_with_budget,
)

STYLESHEET_TEMPLATE = """
QWidget {
    color: #1f2328;
    font-family: __FONT_FAMILY__;
    font-size: 13px;
    font-weight: 700;
}
QMainWindow, QDialog, QMessageBox, QInputDialog, QWidget#centralSurface {
    background-color: #f5f7fa;
}
QFrame#coverCard, QFrame#detailHeroCard, QFrame#detailInfoCard {
    background-color: #ffffff;
    border: 1px solid #d0d7de;
    border-radius: 10px;
}
QFrame#coverCard QStackedWidget, QFrame#coverCard QStackedWidget > QWidget {
    background-color: transparent;
}
QFrame#gameCard {
    background-color: transparent;
    border: none;
}
QWidget#hoverPreviewWindow {
    background-color: transparent;
    border: none;
}
QFrame#hoverPreviewCard {
    background-color: #ffffff;
    border: 1px solid #cbd2d9;
    border-radius: 12px;
}
QLabel#hoverPreviewTitle {
    font-size: 14px;
    font-weight: 700;
    color: #1f2328;
    padding: 0px 12px;
}
QLabel#hoverPreviewMeta {
    font-size: 13px;
    font-weight: 700;
    color: #1f2328;
    padding: 0px 12px;
}
QStackedWidget, QStackedWidget > QWidget, QScrollArea, QScrollArea > QWidget > QWidget {
    background-color: #f5f7fa;
}
QLabel, QRadioButton, QDialogButtonBox, QWidget#runningBar {
    background: transparent;
    background-color: transparent;
    border: none;
}
QDialogButtonBox {
    dialogbuttonbox-buttons-have-icons: 0;
}
QRadioButton {
    spacing: 8px;
    padding: 2px 10px 2px 0px;
    background: transparent;
}
QRadioButton:disabled {
    color: #8c959f;
}
QRadioButton::indicator {
    width: 16px;
    height: 16px;
    border: 1px solid #8c959f;
    border-radius: 9px;
    background-color: #ffffff;
}
QRadioButton::indicator:hover {
    border-color: #0969da;
}
QRadioButton::indicator:checked {
    width: 16px;
    height: 16px;
    border: 1px solid #0969da;
    border-radius: 9px;
    background-color: qradialgradient(cx:0.5, cy:0.5, radius:0.5, fx:0.5, fy:0.5, stop:0 #ffffff, stop:0.42 #ffffff, stop:0.46 #0969da, stop:1 #0969da);
}
QRadioButton::indicator:disabled {
    border-color: #cbd2d9;
    background-color: #f1f3f5;
}
QRadioButton::indicator:checked:disabled {
    border-color: #8cb9ee;
    background-color: qradialgradient(cx:0.5, cy:0.5, radius:0.5, fx:0.5, fy:0.5, stop:0 #ffffff, stop:0.42 #ffffff, stop:0.46 #8cb9ee, stop:1 #8cb9ee);
}
QGroupBox {
    background-color: #ffffff;
    border: 1px solid #d0d7de;
    border-radius: 10px;
    margin-top: 26px;
    padding: 12px 12px 12px 12px;
    font-weight: 700;
    color: #1f2328;
}
QGroupBox::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 4px;
    top: 2px;
    padding: 0 2px;
    background: transparent;
    background-color: transparent;
    border: none;
    color: #1f2328;
}
QLineEdit, QComboBox, QListWidget, QPlainTextEdit {
    background-color: #ffffff;
    border: 1px solid #cbd2d9;
    border-radius: 6px;
    padding: 5px 10px;
    min-height: 24px;
    color: #1f2328;
    selection-background-color: #0969da;
    selection-color: #ffffff;
}
QLineEdit:focus, QComboBox:focus, QListWidget:focus, QPlainTextEdit:focus {
    border-color: #0969da;
}
QComboBox {
    combobox-popup: 0;
    padding-right: 28px;
}
QComboBox:on, QComboBox[popupOpen="true"] {
    background-color: #ddf4ff;
    border-color: #0969da;
}
QComboBox::drop-down {
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 26px;
    border: none;
    background-color: transparent;
}
QComboBox::drop-down:on {
    border: none;
    background-color: transparent;
}
QComboBox::down-arrow {
    image: url("__ARROW_ICON__");
    width: 12px;
    height: 12px;
}
QComboBoxPrivateContainer {
    background-color: transparent;
    border: none;
    padding: 0px;
    margin: 0px;
}
QComboBox QAbstractItemView {
    background-color: #ffffff;
    border: 1px solid #cbd2d9;
    border-radius: 6px;
    selection-background-color: #ddf4ff;
    selection-color: #1f2328;
    color: #1f2328;
    padding: 4px;
    outline: 0px;
}
QComboBox QAbstractItemView::item {
    min-height: 28px;
    padding: 4px 8px 4px 3px;
    border: 1px solid transparent;
    border-radius: 5px;
    color: #1f2328;
    background-color: #ffffff;
}
QComboBox QAbstractItemView::item:hover,
QComboBox QAbstractItemView::item:selected {
    background-color: #ddf4ff;
    border: 1px solid #0969da;
    color: #1f2328;
}
QAbstractItemView {
    outline: 0;
}
QFileDialog QTreeView, QFileDialog QListView#listView {
    background-color: #ffffff;
    border: 1px solid #cbd2d9;
    border-radius: 6px;
    padding: 0px;
}
QFileDialog QTreeView::item, QFileDialog QListView#listView::item {
    padding: 2px 4px;
}
QFileDialog QHeaderView {
    background-color: #f6f8fa;
    border: none;
    border-bottom: 1px solid #d0d7de;
    border-top-left-radius: 5px;
    border-top-right-radius: 5px;
}
QFileDialog QHeaderView::section {
    border-bottom: none;
}
QFileDialog QHeaderView::section:first {
    border-top-left-radius: 5px;
}
QFileDialog QHeaderView::section:last {
    border-top-right-radius: 0px;
    border-right: none;
}
QListWidget {
    padding: 6px;
    background-color: #f9fafb;
    outline: 0;
}
QListWidget::item {
    border: 1px solid #d8dee4;
    border-radius: 8px;
    padding: 10px;
    background-color: #ffffff;
    color: #1f2328;
    outline: 0;
}
QListWidget::item:selected {
    background-color: #ddf4ff;
    border-color: #0969da;
    color: #1f2328;
    outline: 0;
}
QPlainTextEdit {
    padding: 12px;
    background-color: #f9fafb;
    color: #24292f;
}
QPushButton {
    background-color: #ffffff;
    border: 1px solid #d0d7de;
    border-radius: 6px;
    padding: 5px 14px;
    min-height: 24px;
    font-weight: 700;
    color: #1f2328;
    outline: none;
}
QPushButton:focus, QPushButton:default {
    border-color: #d0d7de;
    outline: none;
}
QPushButton:hover {
    background-color: #f3f4f6;
    border-color: #8c959f;
}
QPushButton:pressed {
    background-color: #e5e8eb;
}
QPushButton:disabled {
    color: #8c959f;
    background-color: #f6f8fa;
    border-color: #d8dee4;
}
QPushButton#navTab {
    background-color: #ffffff;
    border: 1px solid #d0d7de;
    border-radius: 6px;
    padding: 8px 16px;
    min-height: 24px;
    font-size: 14px;
    font-weight: 700;
    color: #1f2328;
}
QPushButton#navTab:hover {
    background-color: #f3f4f6;
    border-color: #8c959f;
    color: #1f2328;
}
QPushButton#navTab:checked {
    background-color: #ddf4ff;
    border: 1px solid #0969da;
    color: #0969da;
    font-weight: 700;
}
QPushButton#navTab:checked:hover {
    background-color: #cdeaff;
    border-color: #0969da;
    color: #0969da;
}
QFrame#componentCardBox {
    background-color: #ffffff;
    border: 1px solid #d0d7de;
    border-radius: 10px;
}
QPushButton#componentOption {
    text-align: left;
    padding: 8px 14px;
    border-radius: 8px;
    border: 1px solid #d0d7de;
    background-color: #ffffff;
    color: #1f2328;
    font-weight: 700;
}
QPushButton#componentOption:hover {
    background-color: #f3f4f6;
    border-color: #8c959f;
    color: #1f2328;
}
QPushButton#componentOption:checked {
    background-color: #ddf4ff;
    border: 1px solid #0969da;
    color: #0969da;
}
QPushButton#componentOption:checked:hover {
    background-color: #cdeaff;
    border-color: #0969da;
    color: #0969da;
}
QPushButton#componentOption:disabled {
    background-color: #f6f8fa;
    color: #8c959f;
    border-color: #d8dee4;
}
QPushButton#headerButton {
    padding: 8px 16px;
    min-height: 24px;
    font-size: 14px;
}
QPushButton#headerLaunchButton {
    background-color: #dafbe1;
    border: 1px solid #2da44e;
    border-radius: 6px;
    padding: 8px 16px;
    min-height: 24px;
    font-size: 14px;
    font-weight: 700;
    color: #116329;
}
QPushButton#headerLaunchButton:hover {
    background-color: #c2f5ce;
    border-color: #1a7f37;
    color: #116329;
}
QPushButton#headerLaunchButton:pressed {
    background-color: #aceebb;
    border-color: #116329;
}
QPushButton#headerLaunchButton:disabled {
    background-color: #f0f9f2;
    border-color: #a6d8b3;
    color: #7ca888;
}
QPushButton#headerLaunchButton[running="true"] {
    background-color: #ddf4ff;
    border: 1px solid #0969da;
    color: #0969da;
}
QPushButton#headerLaunchButton[running="true"]:hover {
    background-color: #cdeaff;
    border-color: #0550ae;
    color: #0550ae;
}
QPushButton#headerLaunchButton[running="true"]:pressed {
    background-color: #b6e3ff;
    border-color: #0550ae;
    color: #0550ae;
}
QPushButton#primaryButton {
    background-color: #0969da;
    border: 1px solid #0969da;
    border-radius: 6px;
    color: #ffffff;
    font-size: 13px;
    font-weight: 700;
    padding: 5px 14px;
    min-height: 24px;
}
QPushButton#primaryButton:hover {
    background-color: #0550ae;
    border-color: #0550ae;
}
QPushButton#primaryButton:pressed {
    background-color: #033d8b;
    border-color: #033d8b;
}
QPushButton#primaryButton:disabled {
    background-color: #8cb9ee;
    border: 1px solid #8cb9ee;
    color: #ffffff;
}
QPushButton#primarySecondaryButton {
    border: 1px solid #d0d7de;
    border-radius: 6px;
    font-size: 13px;
    font-weight: 700;
    padding: 5px 14px;
    min-height: 24px;
}
QWidget#runningBar QPushButton#dangerButton {
    background-color: #cf222e;
    border: 1px solid #cf222e;
    border-radius: 6px;
    color: #ffffff;
    font-size: 13px;
    font-weight: 700;
    padding: 5px 14px;
    min-height: 24px;
}
QWidget#runningBar QPushButton#dangerButton:hover {
    background-color: #a40e26;
    border-color: #a40e26;
}
QWidget#runningBar QPushButton#dangerButton:pressed {
    background-color: #82071e;
    border-color: #82071e;
}
QWidget#runningBar QPushButton#dangerButton:disabled {
    background-color: #e59399;
    border-color: #e59399;
    color: #ffffff;
}
QDialog QPushButton,
QDialog QPushButton#primaryButton,
QDialog QPushButton#dangerButton,
QDialogButtonBox QPushButton,
QDialogButtonBox QPushButton#primaryButton,
QMessageBox QPushButton {
    font-size: 13px;
    padding: 5px 16px;
    min-height: 24px;
    min-width: 96px;
}
QPushButton#dangerButton {
    background-color: #ffebe9;
    border-color: #cf222e;
    color: #cf222e;
    font-weight: 700;
}
QPushButton#dangerButton:hover {
    background-color: #ffd8d5;
}
QPushButton[activeDisc="true"] {
    background-color: #dafbe1;
    border: 1px solid #2da44e;
    color: #116329;
    font-weight: 700;
}
QHeaderView {
    background-color: transparent;
    border: none;
}
QHeaderView::section {
    background-color: #f6f8fa;
    color: #1f2328;
    font-weight: 700;
    border: none;
    border-bottom: 1px solid #d0d7de;
    border-right: 1px solid #eaeef2;
    padding: 7px 10px;
}
QHeaderView::section:first {
    border-top-left-radius: 5px;
}
QHeaderView::section:last {
    border-top-right-radius: 5px;
    border-right: none;
}
QPlainTextEdit#patchFilesEdit {
    min-height: 110px;
}
QLabel#mutedHint {
    color: #57606a;
    font-size: 12px;
}
QLabel#libEmptyHint {
    color: #57606a;
    font-size: 17px;
    padding: 24px;
}
QLabel#successHint {
    color: #1a7f37;
    font-size: 12px;
}
QLabel#headerStatusHint {
    color: #1a7f37;
    font-size: 14px;
    font-weight: 700;
    padding-left: 10px;
    background: transparent;
}
QLabel#warnHint {
    color: #9a6700;
    font-size: 12px;
}
QScrollBar:vertical {
    background: transparent;
    width: 10px;
    margin: 2px 1px 2px 1px;
}
QScrollBar::handle:vertical {
    background: #cbd2d9;
    border-radius: 4px;
    min-height: 28px;
}
QScrollBar::handle:vertical:hover {
    background: #9aa4b0;
}
QScrollBar::handle:vertical:pressed {
    background: #6e7781;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
    width: 0px;
    background: none;
    border: none;
}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
    background: transparent;
}
QScrollBar:horizontal {
    background: transparent;
    height: 10px;
    margin: 1px 2px 1px 2px;
}
QScrollBar::handle:horizontal {
    background: #cbd2d9;
    border-radius: 4px;
    min-width: 28px;
}
QScrollBar::handle:horizontal:hover {
    background: #9aa4b0;
}
QScrollBar::handle:horizontal:pressed {
    background: #6e7781;
}
QScrollBar[idleHidden="true"]::handle:vertical,
QScrollBar[idleHidden="true"]::handle:horizontal {
    background: transparent;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0px;
    height: 0px;
    background: none;
    border: none;
}
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {
    background: transparent;
}
QAbstractScrollArea::corner {
    background: transparent;
}
QMenu {
    background-color: #ffffff;
    border: 1px solid #cbd2d9;
    border-radius: 6px;
    padding: 4px;
    color: #1f2328;
    font-weight: 700;
    menu-scrollable: 1;
}
QMenu::item {
    background-color: #ffffff;
    color: #1f2328;
    padding: 6px 14px;
    margin: 1px 0px;
    border: 1px solid transparent;
    border-radius: 5px;
    min-height: 20px;
}
QMenu::item:selected {
    background-color: #ddf4ff;
    border: 1px solid #0969da;
    color: #1f2328;
}
QMenu::item:disabled {
    color: #8c959f;
    background-color: transparent;
    border-color: transparent;
}
QMenu::icon {
    padding-left: 6px;
}
QMenu::separator {
    height: 1px;
    background-color: #e5e8eb;
    margin: 4px 8px;
}
"""


def build_app_icon() -> QIcon:
    """Return the themed app icon first, then bundled SVG, then a generic optical disc icon."""
    themed = QIcon.fromTheme("galgame_manager")
    if not themed.isNull():
        return themed
    svg_path = app_icon_svg_path()
    if svg_path.is_file():
        return QIcon(str(svg_path))
    fallback = QIcon.fromTheme("media-optical")
    return fallback if not fallback.isNull() else QIcon()


def _write_polyline_png(
    path: Path,
    points: tuple[tuple[float, float], tuple[float, float], tuple[float, float]],
    rgb: tuple[int, int, int],
    *,
    size: int = 48,
    half_stroke: float = 0.08,
    aa_px: float = 1.1,
    reuse_existing: bool = True,
) -> Path:
    """Render an anti-aliased HiDPI 2-segment polyline PNG (used for dropdown chevrons)."""
    if reuse_existing:
        try:
            if path.is_file() and path.stat().st_size > 0:
                return path
        except OSError:
            pass
    r, g, b = rgb
    p1, pm, p2 = points
    aa = aa_px / float(size)

    def _dist_seg(px: float, py: float, a: tuple[float, float], c: tuple[float, float]) -> float:
        vx, vy = c[0] - a[0], c[1] - a[1]
        wx, wy = px - a[0], py - a[1]
        seg_len_sq = vx * vx + vy * vy
        t = max(0.0, min(1.0, (wx * vx + wy * vy) / seg_len_sq)) if seg_len_sq > 0.0 else 0.0
        dx, dy = px - (a[0] + t * vx), py - (a[1] + t * vy)
        return (dx * dx + dy * dy) ** 0.5

    rows: list[bytes] = []
    for y in range(size):
        ny = (y + 0.5) / float(size)
        row = bytearray()
        for x in range(size):
            nx = (x + 0.5) / float(size)
            d = min(_dist_seg(nx, ny, p1, pm), _dist_seg(nx, ny, pm, p2))
            if d <= half_stroke - aa:
                alpha = 255
            elif d >= half_stroke + aa:
                alpha = 0
            else:
                alpha = int(round(255.0 * (half_stroke + aa - d) / (2.0 * aa)))
            row.extend((r, g, b, alpha) if alpha > 0 else (0, 0, 0, 0))
        rows.append(bytes(row))
    atomic_write_bytes(path, encode_rgba_png(size, size, rows))
    return path


def _ensure_arrow_icon() -> Path:
    return _write_polyline_png(
        cache_dir() / "chevron_down.png",
        ((0.14, 0.34), (0.50, 0.68), (0.86, 0.34)),
        (0x57, 0x60, 0x6A),
        size=36,
        half_stroke=0.068,
        aa_px=1.0,
    )


class _CleanFusionStyle(QProxyStyle):
    """Disable Fusion's combobox scrollers, focus rects, and mnemonic underlines."""

    def styleHint(self, hint, option=None, widget=None, returnData=None):
        if hint == QStyle.StyleHint.SH_ComboBox_Popup:
            return 0
        if hint == QStyle.StyleHint.SH_ComboBox_ListMouseTracking:
            return 1
        if hint == QStyle.StyleHint.SH_UnderlineShortcut:
            return 0
        return super().styleHint(hint, option, widget, returnData)

    def drawPrimitive(self, element, option, painter, widget=None):
        if element == QStyle.PrimitiveElement.PE_FrameFocusRect:
            return
        super().drawPrimitive(element, option, painter, widget)


_QT_TRANSLATOR: QTranslator | None = None
_QT_LOCALE_MAP: dict[str, tuple[str, str]] = {
    "zh": ("qtbase_zh_CN", "zh_CN"),
    "ja": ("qtbase_ja", "ja_JP"),
    "en": ("qtbase_en", "en_US"),
}
# Put the language-matched Noto Sans CJK face first so half-width Latin (embedded Source Sans
# metrics) and full-width JP/SC glyphs render from one unified family without falling back to
# SteamOS's default Noto Sans -> Noto Sans CJK KR chain.
FONT_FAMILIES_BY_LANG: dict[str, tuple[str, ...]] = {
    "zh": ("Noto Sans CJK SC", "Noto Sans CJK JP", "Noto Sans", "DejaVu Sans"),
    "ja": ("Noto Sans CJK JP", "Noto Sans CJK SC", "Noto Sans", "DejaVu Sans"),
    "en": ("Noto Sans CJK JP", "Noto Sans CJK SC", "Noto Sans", "DejaVu Sans"),
}
# Matches fullwidth/ASCII mnemonic suffixes such as "(&O)" in Qt CJK translations.
_CJK_MNEMONIC_RE = re.compile(r"\s*[\uff08(]&[A-Za-z0-9][\uff09)]")
# Fix simplified Chinese typo in upstream Qt qtbase translation ("Undo").
_ZH_UNDO_OLD = "\u64a4\u6d88"
_ZH_UNDO_NEW = "\u64a4\u9500"


def font_families_for_language(lang_code: str) -> tuple[str, ...]:
    """Return ordered font family fallback chain matching `lang_code` (`zh`/`ja`/`en`)."""
    code = (lang_code or "en").strip().lower()
    return FONT_FAMILIES_BY_LANG.get(code, FONT_FAMILIES_BY_LANG["en"])


def build_app_stylesheet(lang_code: str) -> str:
    """Build the QSS stylesheet with cached dropdown chevron icon and language-matched font families."""
    arrow_icon = _ensure_arrow_icon()
    families = font_families_for_language(lang_code)
    font_css = ", ".join(f'"{fam}"' for fam in families) + ", sans-serif"
    return (
        STYLESHEET_TEMPLATE.replace("__FONT_FAMILY__", font_css)
        .replace("__ARROW_ICON__", arrow_icon.as_posix())
    )


def _clean_cjk_ui_text(text: str, lang: str) -> str:
    if lang not in ("zh", "ja") or not text:
        return text
    cleaned = _CJK_MNEMONIC_RE.sub("", text)
    if lang == "zh" and cleaned.startswith(_ZH_UNDO_OLD):
        cleaned = _ZH_UNDO_NEW + cleaned[len(_ZH_UNDO_OLD) :]
    return cleaned


class _CleanQtTranslator(QTranslator):
    """Strip CJK mnemonic suffixes like `(&O)` / `(&C)` / `(&Y)` from Qt's built-in UI strings."""

    def __init__(self, lang_code: str, parent=None) -> None:
        super().__init__(parent)
        self._lang = lang_code

    def translate(self, context: str, sourceText: str, disambiguation: str | None = None, n: int = -1) -> str:
        text = super().translate(context, sourceText, disambiguation, n)
        if not text:
            return ""
        return _clean_cjk_ui_text(text, self._lang)


def apply_qt_language(lang_code: str, app: QApplication | None = None) -> bool:
    """Load Qt's built-in `qtbase` translator and apply language-matched font stack & stylesheet."""
    global _QT_TRANSLATOR
    code = (lang_code or "en").strip().lower()
    qm_name, locale_name = _QT_LOCALE_MAP.get(code, ("qtbase_en", "en_US"))
    QLocale.setDefault(QLocale(locale_name))

    qapp = app or QApplication.instance()
    if qapp is None:
        return False

    families = font_families_for_language(code)
    app_font = qapp.font()
    app_font.setFamily(families[0])
    app_font.setFamilies(list(families))
    app_font.setBold(True)
    qapp.setFont(app_font)
    qapp.setStyleSheet(build_app_stylesheet(code))

    if _QT_TRANSLATOR is not None:
        old_translator = _QT_TRANSLATOR
        _QT_TRANSLATOR = None
        qapp.removeTranslator(old_translator)
        old_translator.deleteLater()

    translations_dir = QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
    translator = _CleanQtTranslator(code, qapp) if code in ("zh", "ja") else QTranslator(qapp)
    if translator.load(qm_name, translations_dir):
        qapp.installTranslator(translator)
        _QT_TRANSLATOR = translator
        return True
    translator.deleteLater()
    return False


def _clean_dialog_buttons(dialog: QDialog) -> None:
    """Strip any residual CJK mnemonic suffixes like `(&C)` / `(&O)` from dialog buttons."""
    lang = get_language()
    if lang not in ("zh", "ja"):
        return
    for btn in dialog.findChildren(QPushButton):
        raw = btn.text()
        cleaned = _clean_cjk_ui_text(raw, lang)
        if cleaned != raw:
            btn.setText(cleaned)


def _clean_context_menu_actions(menu: QMenu) -> None:
    """Tidy CJK mnemonic suffixes like `(&U)` in Qt standard context menus while keeping shortcuts intact."""
    lang = get_language()
    if lang not in ("zh", "ja"):
        return
    for action in menu.actions():
        if action.isSeparator():
            continue
        raw = action.text()
        cleaned = _clean_cjk_ui_text(raw, lang)
        if cleaned != raw:
            action.setText(cleaned)


def _polish_message_box(box: QMessageBox) -> None:
    """Hide default alert icon, center text and buttons, and unify button height."""
    grid = box.layout()
    text_lbl = box.findChild(QLabel, "qt_msgbox_label")
    info_lbl = box.findChild(QLabel, "qt_msgbox_informativelabel")
    icon_lbl = box.findChild(QLabel, "qt_msgboxex_icon_label")
    btn_box = box.findChild(QDialogButtonBox, "qt_msgbox_buttonbox")
    checkbox = box.checkBox()

    has_info = bool(box.informativeText().strip())

    def _natural_text_width(lbl: QLabel | None) -> int:
        if lbl is None:
            return 0
        raw = lbl.text()
        if not raw:
            return 0
        fm = lbl.fontMetrics()
        return max((fm.horizontalAdvance(line) for line in raw.splitlines()), default=0)

    raw_w = max(
        _natural_text_width(text_lbl),
        _natural_text_width(info_lbl) if has_info else 0,
    )
    target_w = max(280, min(640, raw_w + 16))

    if icon_lbl is not None:
        icon_lbl.setVisible(False)

    if isinstance(grid, QGridLayout):
        # Preserve any extra widgets (e.g. detailed text) while clearing Qt's asymmetric
        # 2-column grid, alert icon, and hidden spacers so text stays dead-center.
        known = {w for w in (icon_lbl, text_lbl, info_lbl, checkbox, btn_box) if w is not None}
        extras = []
        while grid.count():
            item = grid.takeAt(0)
            if item is None:
                continue
            w = item.widget()
            if w is not None and w not in known:
                extras.append(w)

        row = 0
        if text_lbl is not None:
            text_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            text_lbl.setWordWrap(True)
            text_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            text_lbl.setMinimumWidth(target_w)
            text_lbl.setMaximumWidth(target_w)
            grid.addWidget(text_lbl, row, 0, 1, 1, Qt.AlignmentFlag.AlignHCenter)
            row += 1

        if info_lbl is not None:
            if has_info:
                info_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                info_lbl.setWordWrap(True)
                info_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
                info_lbl.setMinimumWidth(target_w)
                info_lbl.setMaximumWidth(target_w)
                info_lbl.setVisible(True)
                grid.addWidget(info_lbl, row, 0, 1, 1, Qt.AlignmentFlag.AlignHCenter)
                row += 1
            else:
                info_lbl.setVisible(False)

        if checkbox is not None:
            grid.addWidget(checkbox, row, 0, 1, 1, Qt.AlignmentFlag.AlignHCenter)
            row += 1

        for extra in extras:
            grid.addWidget(extra, row, 0, 1, 1)
            row += 1

        if btn_box is not None:
            btn_box.setCenterButtons(True)
            btn_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            grid.addWidget(btn_box, row, 0, 1, 1)

        for col in range(grid.columnCount()):
            grid.setColumnStretch(col, 1 if col == 0 else 0)
            grid.setColumnMinimumWidth(col, target_w if col == 0 else 0)
        grid.setHorizontalSpacing(0)
        grid.setVerticalSpacing(18)
        grid.setContentsMargins(24, 24, 24, 24)
        grid.setSizeConstraint(QLayout.SizeConstraint.SetFixedSize)
    else:
        if text_lbl is not None:
            text_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if info_lbl is not None:
            info_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if btn_box is not None:
            btn_box.setCenterButtons(True)

    for btn in box.findChildren(QPushButton):
        btn.setFixedHeight(36)


def _center_dialog_on_parent(obj: QDialog) -> None:
    """Center a dialog over its parent window (or available screen geometry)."""
    parent = obj.parentWidget()
    ref_win = parent.window() if parent is not None else None
    screen = (
        (ref_win.screen() if ref_win is not None else None)
        or obj.screen()
        or QApplication.primaryScreen()
    )
    if screen is None:
        return
    avail = screen.availableGeometry()
    if ref_win is not None and ref_win.isVisible():
        anchor = ref_win.frameGeometry()
    else:
        anchor = avail
    w = max(obj.width(), obj.sizeHint().width())
    h = max(obj.height(), obj.sizeHint().height())
    nx = anchor.x() + (anchor.width() - w) // 2
    ny = anchor.y() + (anchor.height() - h) // 2
    nx = max(avail.left(), min(nx, avail.right() - w))
    ny = max(avail.top(), min(ny, avail.bottom() - h))
    obj.move(nx, ny)


class _DialogCenteringFilter(QObject):
    """Ensure all popup dialogs open centered and Qt context menus look clean & localized."""

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.Type.Polish and isinstance(obj, QMenu):
            obj.setWindowFlags(
                obj.windowFlags()
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.NoDropShadowWindowHint
            )
            obj.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            obj.setAutoFillBackground(False)
        elif event.type() == QEvent.Type.Show and isinstance(obj, QMenu):
            _clean_context_menu_actions(obj)
        elif event.type() == QEvent.Type.Show and isinstance(obj, QDialog):
            app_icon = QApplication.windowIcon()
            if not app_icon.isNull() and obj.windowIcon().isNull():
                obj.setWindowIcon(app_icon)
            _clean_dialog_buttons(obj)
            if isinstance(obj, QMessageBox):
                _polish_message_box(obj)
                obj.adjustSize()
                # QMessageBox::showEvent runs after this filter and calls updateSize(),
                # so re-assert centered layout + size right after showEvent completes.
                def _finalize_box(b: QMessageBox = obj) -> None:
                    try:
                        if b.isVisible():
                            _polish_message_box(b)
                            b.adjustSize()
                            _center_dialog_on_parent(b)
                    except RuntimeError:
                        pass

                QTimer.singleShot(0, obj, _finalize_box)
            elif isinstance(obj, QInputDialog):
                for btn in obj.findChildren(QPushButton):
                    btn.setFixedHeight(36)
                obj.setMinimumWidth(max(obj.minimumWidth(), 520))
                obj.adjustSize()
            _center_dialog_on_parent(obj)
        return super().eventFilter(obj, event)


def _finalize_shutdown_qthreads(win: MainWindow, *, timeout_ms: int = 800) -> list:
    """Stop and briefly wait on any QThreads still active after the event loop exits."""
    win_workers = win.running_background_workers()
    for w in win_workers:
        stop_qthread_gracefully(w)
    remaining_win = wait_qthreads_with_budget(win_workers, timeout_ms=timeout_ms)
    remaining_detached = cleanup_detached_qthreads(
        timeout_ms=0 if remaining_win else timeout_ms
    )
    return [*remaining_win, *remaining_detached]


def run_gui(argv: list[str] | None = None) -> int:
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(argv if argv is not None else sys.argv)
    app.setDesktopFileName("galgame_manager")
    app_font = app.font()
    app_font.setBold(True)
    app.setFont(app_font)
    ensure_hicolor_app_icon()
    app_icon = build_app_icon()
    if not app_icon.isNull():
        app.setWindowIcon(app_icon)
    app.setStyle(_CleanFusionStyle("Fusion"))
    dialog_filter = _DialogCenteringFilter(app)
    app.installEventFilter(dialog_filter)
    from .widgets import AutoHideScrollBarManager

    scrollbar_filter = AutoHideScrollBarManager(app)
    app.installEventFilter(scrollbar_filter)
    for effect in (
        Qt.UIEffect.UI_AnimateCombo,
        Qt.UIEffect.UI_AnimateMenu,
        Qt.UIEffect.UI_FadeMenu,
        Qt.UIEffect.UI_AnimateTooltip,
        Qt.UIEffect.UI_FadeTooltip,
    ):
        app.setEffectEnabled(effect, False)

    palette = app.palette()
    palette.setColor(QPalette.ColorRole.Window, QColor("#f5f7fa"))
    palette.setColor(QPalette.ColorRole.WindowText, QColor("#1f2328"))
    palette.setColor(QPalette.ColorRole.Base, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor("#f9fafb"))
    palette.setColor(QPalette.ColorRole.Text, QColor("#1f2328"))
    palette.setColor(QPalette.ColorRole.Button, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor("#1f2328"))
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#0969da"))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    app.setPalette(palette)

    if has_saved_language():
        load_language()
    else:
        qloc = normalize_lang(QLocale.system().name()) or "zh"
        detected = detect_system_language(default=qloc)
        set_language(detected, persist=True)

    apply_qt_language(get_language(), app)
    app.setApplicationName(tr("app_title"))

    win = MainWindow()
    if not app_icon.isNull():
        win.setWindowIcon(app_icon)
    win.showMaximized()
    rc = app.exec()
    stragglers = _finalize_shutdown_qthreads(win, timeout_ms=800)
    if stragglers:
        # All protected disk I/O finished in closeEvent; bypass PySide::destroyQCoreApplication()
        # so Qt does not abort with SIGABRT when destroying a read-only thread stuck in SSL poll().
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except Exception:
                pass
        os._exit(rc)
    return rc
