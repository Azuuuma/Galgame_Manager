"""Main PySide6 window (light theme, 4K HiDPI safe, clean game-folder workflow)."""

from __future__ import annotations

import copy
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QPoint,
    QRect,
    QRectF,
    QSize,
    Qt,
    QThread,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QTextBlockFormat,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGraphicsOpacityEffect,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QScrollBar,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..config import cache_dir, data_dir, default_downloads_dir, default_prefixes_dir
from ..core.cunny import (
    EffectiveCunnyConfig,
    GameSettings,
    LAUNCH_MODE_LOCAL,
    LAUNCH_MODE_STEAM,
    WINED3D_AUTO,
    WINED3D_OFF,
    WINED3D_ON,
    detect_game_wined3d_recommended,
    ensure_cunny_runtime,
    ensure_cunny_steam_launcher,
    load_game_settings,
    normalize_wined3d_mode,
    resolve_effective_cunny_settings,
    save_game_settings,
    wrap_command_with_cunny,
)
from ..core.disc_image import DISC_NUM_RE
from ..core.library import (
    DeleteGameResult,
    GameLibrary,
    delete_managed_game,
    import_steam_game,
    safe_folder_name,
    slugify_game_name,
)
from ..core.metadata import (
    COVER_SOURCE_VNDB,
    COVER_SOURCE_YMGAL,
    METADATA_SOURCE_VNDB,
    METADATA_SOURCE_YMGAL,
    TitleMatch,
    build_title_query_candidates,
    clean_folder_title,
    cover_cache_path,
    detect_official_title,
    detect_synopsis_language,
    ensure_landscape_previews_cached,
    ensure_portrait_cover_cached,
    extract_disc_folder_name,
    fetch_portrait_cover,
    fetch_steam_store_screenshot_urls,
    format_match_sources,
    get_cached_description,
    localize_description,
    normalize_cover_source,
    query_vndb_by_steam_appid,
    query_vndb_titles,
    query_ymgal_titles,
    resolve_effective_metadata_source,
    select_vndb_landscape_screenshot_urls,
)
from ..core.models import (
    CURRENT_META_VERSION,
    DiscImage,
    ExecutableCandidate,
    InstallConfig,
    InstallerCandidate,
    ManagedGame,
    MountBackend,
    MountMode,
    MountedDisc,
    ProtonTool,
    RunnerBackend,
    text_matches_language,
)
from ..core.patcher import (
    find_game_reg_backups,
    resolve_game_compat_dir,
    resolve_proton_patch_target,
    sync_proton_dir_changes_to_game_dir,
)
from ..core.prefix import (
    build_dpi_reg_text,
    locate_proton_game_dir,
    read_prefix_dpi,
    resolve_wineprefix,
    unix_path_to_windows_z,
    verify_reg_imported,
    write_utf16le_reg,
)
from ..core.proton import ProtonRunner, discover_proton_tools
from ..core.session import (
    InstallSession,
    apply_title_match_metadata,
    bootstrap_and_import_steam_compat,
    collect_game_executables,
    import_existing_game,
    scan_game_folder_executables,
)
from ..core.steam import (
    SteamInstalledGame,
    SteamPlaytimeInfo,
    build_launch_options,
    compose_game_launch_options,
    compute_steam_rungameid,
    discover_installed_steam_games,
    discover_steam_user_ids,
    ensure_live_steam_compat_tool,
    ensure_live_steam_game_launch_options,
    find_steam_game_preview_images,
    is_steam_game_process_running,
    is_steam_running,
    launch_via_steam,
    parse_custom_launch_options,
    read_live_steam_playtime_map,
    read_steam_playtime_map,
    read_steam_shortcuts,
    register_non_steam_shortcut,
    steam_cef_add_shortcut,
    steam_cef_get_launch_options,
    steam_cef_is_app_running,
    steam_cef_set_shortcut_exe,
)
from ..core.steam_artwork import (
    SteamArtworkUpdateResult,
    install_local_cover_to_steam_grid,
    read_game_steam_launch_locale,
    read_game_steam_shortcut_state,
    update_managed_game_steam_artwork,
)
from ..core.utils import safe_resolve, sanitized_env, terminate_process_group
from ..i18n import get_language, set_language, tr
from .cover_upscaler import CoverUpscaleQueue
from .env_dialog import EnvironmentDialog, WinetricksDialog
from .game_settings_dialog import (
    GameCunnyDialog,
    GameSettingsDialog,
    ProtonDownloadManager,
    ProtonSettingsDialog,
)
from .patch_dialog import PatchUpdateDialog
from .widgets import (
    CleanComboBox,
    DiscListWidget,
    DropdownActionButton,
    cleanup_detached_qthreads,
    detach_qthread,
    export_log_text,
    extract_dropped_game_paths,
    make_form_key_label,
    open_dir_dialog,
    open_file_dialog,
    stop_qthread_gracefully,
    wait_qthreads_with_budget,
)

TRAILING_DISC_INDEX_RE = re.compile(r"^(.*?)[\s_\-\.]+(\d+)$")


def guess_game_name(discs: list[DiscImage]) -> str:
    """Derive a clean default game name, prioritizing the source's enclosing folder name."""
    if not discs:
        return ""
    first = discs[0]
    folder_name = extract_disc_folder_name(first.primary_path)
    if folder_name:
        return folder_name

    raw = first.primary_path.name if first.is_local_dir else first.primary_path.stem

    if len(discs) >= 2 and not first.is_local_dir:
        m1 = TRAILING_DISC_INDEX_RE.match(discs[0].primary_path.stem)
        m2 = TRAILING_DISC_INDEX_RE.match(discs[1].primary_path.stem)
        if m1 and m2 and m1.group(1).lower() == m2.group(1).lower() and m1.group(1).strip():
            raw = m1.group(1)

    cleaned = DISC_NUM_RE.sub("", raw)
    cleaned = clean_folder_title(cleaned)
    cleaned = re.sub(r"[_\-\.\s]+", " ", cleaned).strip()
    return cleaned or first.volume_label or raw


class PrepareWorker(QThread):
    progress_changed = Signal(object, object, str)
    prepared = Signal(object)  # list[InstallerCandidate]
    failed = Signal(str)

    def __init__(self, session: InstallSession) -> None:
        super().__init__()
        self.session = session
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        try:
            candidates = self.session.prepare(
                progress=lambda done, total, msg: self.progress_changed.emit(done, total, msg),
                is_cancelled=lambda: self._cancelled,
            )
            self.prepared.emit(candidates)
        except Exception as exc:
            self.failed.emit(str(exc))


class ProcessWaitWorker(QThread):
    log_line = Signal(str)
    finished_code = Signal(int)

    def __init__(self, proc: subprocess.Popen[str]) -> None:
        super().__init__()
        self.proc = proc

    def run(self) -> None:
        if self.proc.stdout is not None:
            try:
                for line in self.proc.stdout:
                    text = line.rstrip("\r\n")
                    if text:
                        self.log_line.emit(text)
            except (ValueError, OSError):
                pass
            finally:
                try:
                    self.proc.stdout.close()
                except OSError:
                    pass
        code = self.proc.wait()
        self.finished_code.emit(code)


class _TitleLookupWorker(QThread):
    found = Signal(object, str)  # (list[TitleMatch], used_query)
    failed = Signal(str)

    def __init__(self, queries: list[str], *, lang: str | None = None) -> None:
        super().__init__()
        self.queries = list(queries)
        self.lang = (lang or get_language() or "zh").strip().lower()
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        if self._stop:
            return
        if not self.queries:
            self.found.emit([], "")
            return
        try:
            matches, used = detect_official_title(
                self.queries,
                lang=self.lang,
                source=COVER_SOURCE_VNDB,
                timeout=5.0,
                is_cancelled=lambda: self._stop,
            )
            if not self._stop:
                self.found.emit(matches, used)
        except Exception as exc:
            if not self._stop:
                self.failed.emit(str(exc))


def _is_worker_running(worker: QThread | None) -> bool:
    """Return True if `worker` is alive and running, safely ignoring deleted C++ wrappers."""
    if worker is None:
        return False
    try:
        return bool(worker.isRunning())
    except RuntimeError:
        return False


def _detach_title_lookup_worker(
    worker: _TitleLookupWorker | None,
    on_detach: Callable[[QThread], None] | None,
) -> None:
    """Disconnect a running title lookup worker, request stop, and detach it safely."""
    if worker is None:
        return
    try:
        worker.found.disconnect()
        worker.failed.disconnect()
    except (TypeError, RuntimeError):
        pass
    stop_qthread_gracefully(worker)
    if _is_worker_running(worker):
        if on_detach is not None:
            on_detach(worker)
        else:
            detach_qthread(worker)
    else:
        try:
            worker.deleteLater()
        except RuntimeError:
            pass


def _paint_rounded_cover(
    painter: QPainter,
    bounds: QRectF,
    pixmap: QPixmap | None,
    placeholder: str,
    dpr: float,
    *,
    text_rect: QRectF | None = None,
) -> None:
    """Render an aspect-preserving HiDPI rounded cover image or gradient placeholder."""
    if bounds.width() <= 0 or bounds.height() <= 0:
        return
    if pixmap is not None and not pixmap.isNull():
        tw = max(1, int(round(bounds.width() * dpr)))
        th = max(1, int(round(bounds.height() * dpr)))
        scaled = pixmap.scaled(
            tw, th, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
        )
        scaled.setDevicePixelRatio(dpr)
        dw = scaled.width() / dpr
        dh = scaled.height() / dpr
        dest = QRectF(
            bounds.x() + (bounds.width() - dw) / 2.0,
            bounds.y() + (bounds.height() - dh) / 2.0,
            dw,
            dh,
        )
        clip = QPainterPath()
        clip.addRoundedRect(dest, 8.0, 8.0)
        painter.setClipPath(clip)
        painter.drawPixmap(dest.topLeft(), scaled)
    else:
        clip = QPainterPath()
        clip.addRoundedRect(bounds, 8.0, 8.0)
        painter.setClipPath(clip)
        grad = QLinearGradient(bounds.left(), bounds.top(), bounds.left(), bounds.bottom())
        grad.setColorAt(0.0, QColor("#eef3f8"))
        grad.setColorAt(1.0, QColor("#dce5ef"))
        painter.fillRect(bounds, grad)
        painter.setPen(QColor("#57606a"))
        painter.drawText(
            text_rect if text_rect is not None else bounds,
            Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
            placeholder,
        )


class _CoverDownloadWorker(QThread):
    loaded = Signal(int, bytes)  # (token, image_bytes)

    def __init__(self, urls: list[str] | str, token: int) -> None:
        super().__init__()
        self.urls = [urls] if isinstance(urls, str) else list(urls)
        self.token = token
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        if self._stop:
            return
        data, _used_url, _cached = fetch_portrait_cover(
            self.urls,
            timeout=8.0,
            force_crop_fallback=True,
            is_cancelled=lambda: self._stop,
        )
        if not self._stop:
            self.loaded.emit(self.token, data or b"")


class _ProtonSyncWorker(QThread):
    """Background worker syncing manually added/updated files from Proton dirs back to original game dirs."""

    log_line = Signal(str)

    def __init__(self, games: list[ManagedGame], *, min_age_seconds: float = 0.0) -> None:
        super().__init__()
        self.games = list(games)
        self.min_age_seconds = min_age_seconds
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        for game in self.games:
            if self._stop:
                return
            try:
                sync_proton_dir_changes_to_game_dir(
                    game,
                    min_age_seconds=self.min_age_seconds,
                    log=self.log_line.emit,
                )
            except Exception:
                continue


class _DescriptionLocalizeWorker(QThread):
    """Background worker localizing a game's synopsis to match the active UI language."""

    localized = Signal(int, str, str, str)  # (token, target_id, lang, text)

    def __init__(
        self,
        en_text: str,
        lang: str,
        *,
        title: str,
        token: int,
        target_id: str,
    ) -> None:
        super().__init__()
        self.en_text = en_text
        self.lang = lang
        self.title = title
        self.token = token
        self.target_id = target_id
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        if self._stop:
            return
        text = localize_description(
            self.en_text,
            self.lang,
            title=self.title,
            timeout=12.0,
            fallback_to_source=False,
            is_cancelled=lambda: self._stop,
        )
        if not self._stop:
            self.localized.emit(self.token, self.target_id, self.lang, text)


class _PortraitCoverCanvas(QWidget):
    """Aspect-preserving rounded vertical cover canvas used on the Home preview card."""

    clicked = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._pixmap: QPixmap | None = None
        self._placeholder: str = ""
        self._clickable: bool = False
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def aspect_ratio(self) -> float:
        if self._pixmap is not None and not self._pixmap.isNull() and self._pixmap.height() > 0:
            return max(0.55, min(1.0, self._pixmap.width() / self._pixmap.height()))
        return 0.72

    def set_clickable(self, clickable: bool) -> None:
        self._clickable = clickable
        self.setCursor(Qt.CursorShape.PointingHandCursor if clickable else Qt.CursorShape.ArrowCursor)

    def set_pixmap_bytes(self, raw: bytes, placeholder: str = "") -> bool:
        self._placeholder = placeholder
        if raw:
            img = QImage.fromData(raw)
            if not img.isNull():
                self._pixmap = QPixmap.fromImage(img)
                self.update()
                return True
        self._pixmap = None
        self.update()
        return False

    def clear_pixmap(self, placeholder: str = "") -> None:
        self._pixmap = None
        self._placeholder = placeholder
        self.update()

    def mouseReleaseEvent(self, event) -> None:
        if self._clickable and event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHints(
            QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform
        )
        rect = QRectF(0, 0, self.width(), self.height())
        _paint_rounded_cover(
            painter,
            rect,
            self._pixmap,
            self._placeholder or tr("cover_loading"),
            max(1.0, float(self.devicePixelRatioF())),
            text_rect=QRectF(self.rect().adjusted(8, 8, -8, -8)),
        )
        painter.end()


def _set_readable_desc_text(
    edit: QPlainTextEdit,
    text: str,
    *,
    line_height_pct: float = 152.0,
    para_gap: float = 8.0,
) -> None:
    """Populate a synopsis QPlainTextEdit with comfortable line height and paragraph spacing."""
    edit.setPlainText(text)
    if not text:
        return
    cursor = edit.textCursor()
    cursor.select(QTextCursor.SelectionType.Document)
    fmt = QTextBlockFormat()
    fmt.setLineHeight(line_height_pct, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
    fmt.setBottomMargin(para_gap)
    cursor.mergeBlockFormat(fmt)
    cursor.clearSelection()
    cursor.movePosition(QTextCursor.MoveOperation.Start)
    edit.setTextCursor(cursor)


class _CoverPreviewWidget(QFrame):
    """Right-hand card displaying only the full-height portrait cover art."""

    clicked = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("coverCard")
        self.setMinimumHeight(210)
        self.setFixedWidth(360)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self._status_key: str = "cover_empty"
        self._clickable: bool = False
        self._current_match: TitleMatch | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(0)

        self._stack = QStackedWidget()
        self._stack.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        outer.addWidget(self._stack, 1)

        # Page 0: centered empty/status hint
        self._lbl_status = QLabel()
        self._lbl_status.setObjectName("mutedHint")
        self._lbl_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._lbl_status.setWordWrap(True)
        self._lbl_status.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._lbl_status.setStyleSheet("font-size: 15px; color: #57606a; background: transparent;")
        self._stack.addWidget(self._lbl_status)

        # Page 1: full portrait cover filling the entire card
        self._canvas = _PortraitCoverCanvas()
        self._canvas.clicked.connect(self.clicked.emit)
        self._stack.addWidget(self._canvas)
        self._stack.setCurrentIndex(0)
        self._update_status_text()

    def _update_status_text(self) -> None:
        self._lbl_status.setText(tr(self._status_key))

    def set_status(self, status_key: str, *, clickable: bool = False) -> None:
        self._current_match = None
        self._status_key = status_key
        self._clickable = clickable
        self.setCursor(Qt.CursorShape.PointingHandCursor if clickable else Qt.CursorShape.ArrowCursor)
        self._canvas.set_clickable(clickable)
        self._canvas.clear_pixmap()
        self._update_status_text()
        self._stack.setCurrentIndex(0)
        self._sync_cover_width()

    def _sync_cover_width(self) -> None:
        avail_h = max(240, self.height() - 26)
        ratio = self._canvas.aspect_ratio()
        ideal_w = int(round(avail_h * ratio)) + 26
        win = self.window()
        win_w = win.width() if win is not None and win.width() > 400 else 1200
        # Keep right cover card <= 42% of window width so left install cards stay wide
        max_w = max(240, int((win_w - 36) * 0.42))
        final_w = max(220, min(ideal_w, max_w))
        if abs(self.width() - final_w) >= 2 or self.minimumWidth() != final_w:
            self.setFixedWidth(final_w)
        inner_w = max(120, self.width() - 24)
        self._lbl_status.setMinimumWidth(inner_w)
        self._lbl_status.setMaximumWidth(inner_w)
        if self.layout() is not None:
            self.layout().activate()
        self._stack.updateGeometry()
        self._lbl_status.updateGeometry()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        inner_w = max(120, self.width() - 24)
        self._lbl_status.setMinimumWidth(inner_w)
        self._lbl_status.setMaximumWidth(inner_w)
        QTimer.singleShot(0, self, self._sync_cover_width)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self, self._sync_cover_width)

    def set_match_loading(self, match: TitleMatch, *, clickable: bool = True) -> None:
        self._current_match = match
        self._clickable = clickable
        self._canvas.set_clickable(clickable)
        self._canvas.clear_pixmap(tr("cover_loading"))
        self._stack.setCurrentIndex(1)
        self._sync_cover_width()

    def set_cover_bytes(
        self,
        raw: bytes,
        *,
        match: TitleMatch | None = None,
        tooltip: str = "",
        clickable: bool = True,
    ) -> bool:
        if match is not None:
            self._current_match = match
        self._clickable = clickable
        self._canvas.set_clickable(clickable)
        self._canvas.setToolTip(tooltip)
        ok = self._canvas.set_pixmap_bytes(raw, placeholder=tr("cover_no_image"))
        self._sync_cover_width()
        if ok or self._current_match is not None:
            self._stack.setCurrentIndex(1)
        else:
            self.set_status("cover_failed", clickable=clickable)
        return ok

    def retranslate_ui(self) -> None:
        self._update_status_text()
        if self._canvas._pixmap is None:
            self._canvas.clear_pixmap(
                tr("cover_no_image") if self._current_match is not None else tr("cover_loading")
            )

    def mouseReleaseEvent(self, event) -> None:
        if (
            self._clickable
            and self._stack.currentIndex() == 0
            and event.button() == Qt.MouseButton.LeftButton
        ):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


def _has_preserved_steam_cover(game: ManagedGame) -> bool:
    """Return True when a native Steam game already has a built-in Steam or custom portrait cover to keep."""
    if not game.is_native_steam_game:
        return False
    if game.custom_cover and Path(game.custom_cover).is_file():
        return True
    return bool(game.cover_portrait and Path(game.cover_portrait).is_file())


class _LibraryCoverWorker(QThread):
    """Two-phase parallel worker with dynamic priority boosting for the active Level-2 detail game."""

    metadata_ready = Signal(str, str, str, str, str, str, str, object, object, object)
    # (game_id, cover_path, released, developer, description, lang, localized_desc, titles_map, developers_map, preview_images)

    def __init__(
        self,
        games: list[ManagedGame],
        lang: str = "zh",
        *,
        priority_game_id: str | None = None,
    ) -> None:
        super().__init__()
        self.games = list(games)
        self.lang = (lang or "zh").strip().lower()
        self._stop = False
        self._sched_lock = threading.Lock()
        self._sched_cond = threading.Condition(self._sched_lock)
        self._priority_game_id: str | None = priority_game_id
        self._p1_queue: list[ManagedGame] = []
        self._p2_queue: list[dict[str, object]] = []
        self._seen_p1_ids: set[str] = set()
        self._active_tasks: int = 0
        self._started_sched: bool = False

    def stop(self) -> None:
        with self._sched_cond:
            self._stop = True
            self._sched_cond.notify_all()

    def prioritize_game(self, game: ManagedGame) -> None:
        """Promote `game` to the very front of both Phase 1 (cover/meta) and Phase 2 (previews/desc)."""
        gid = game.game_id
        with self._sched_cond:
            self._priority_game_id = gid
            if not self._started_sched:
                if not any(g.game_id == gid for g in self.games):
                    self.games.insert(0, game)
                self._sched_cond.notify_all()
                return
            for idx, queued in enumerate(self._p1_queue):
                if queued.game_id == gid:
                    if idx > 0:
                        self._p1_queue.insert(0, self._p1_queue.pop(idx))
                    break
            else:
                if gid not in self._seen_p1_ids:
                    self._seen_p1_ids.add(gid)
                    self._p1_queue.insert(0, game)
            for idx, ctx in enumerate(self._p2_queue):
                ctx_game = ctx.get("game")
                if isinstance(ctx_game, ManagedGame) and ctx_game.game_id == gid:
                    if idx > 0:
                        self._p2_queue.insert(0, self._p2_queue.pop(idx))
                    break
            self._sched_cond.notify_all()

    def _fetch_phase1_cover_and_meta(self, game: ManagedGame) -> dict[str, object] | None:
        if self._stop:
            return None
        preserve_steam_cover = _has_preserved_steam_cover(game)
        needs_upgrade = game.meta_version < CURRENT_META_VERSION
        existing_lang_cover = game.cover_for(self.lang, strict=True)
        has_lang_cover = True if preserve_steam_cover else bool(existing_lang_cover)
        has_lang_title = (not needs_upgrade) and bool((game.titles.get(self.lang) or "").strip())
        has_meta = (not needs_upgrade) and bool(game.released or game.description or game.developer)
        has_lang_desc = (not needs_upgrade) and bool(game.description_for(self.lang, strict=True))
        existing_previews = game.valid_preview_images()
        has_previews = bool(existing_previews)
        if has_lang_cover and has_lang_title and has_meta and has_lang_desc and has_previews:
            return None

        p_path = "" if preserve_steam_cover else existing_lang_cover
        released = game.released
        developer = game.developer
        description = game.description if text_matches_language(game.description, "en") else ""
        titles_map: dict[str, str] = dict(game.titles) if isinstance(game.titles, dict) else {}
        developers_map: dict[str, str] = dict(game.developers) if isinstance(game.developers, dict) else {}
        native_lang_desc = "" if needs_upgrade else game.description_for(self.lang, strict=True)

        best: TitleMatch | None = None
        cover_match: TitleMatch | None = None
        meta_match: TitleMatch | None = None
        fallback_source_desc = ""
        queries: list[str] = []
        for cand in (
            game.name.strip() if game.name else "",
            game.title_for(self.lang).strip(),
            (game.titles.get("ja") or "").strip(),
            (game.titles.get("en") or "").strip(),
            Path(game.game_dir).name.strip() if game.game_dir else "",
        ):
            if cand and cand not in queries:
                queries.append(cand)

        if not (has_lang_cover and has_lang_title and has_meta and has_lang_desc and has_previews):
            cover_src = normalize_cover_source(game.cover_source)
            meta_src = resolve_effective_metadata_source(lang=self.lang)

            # 1. Cover lookup: fixed to VNDB by default unless overridden per game.
            need_cover_lookup = (not preserve_steam_cover and not p_path) or (cover_src == meta_src) or (not has_previews)
            if need_cover_lookup:
                c_matches: list[TitleMatch] = []
                if (
                    cover_src == COVER_SOURCE_VNDB
                    and game.is_native_steam_game
                    and game.steam_appid is not None
                ):
                    try:
                        c_matches = query_vndb_by_steam_appid(
                            game.steam_appid, lang=self.lang, timeout=6.0
                        )
                    except Exception:
                        c_matches = []
                if self._stop:
                    return None
                if not c_matches and queries:
                    try:
                        c_matches, _ = detect_official_title(
                            queries,
                            lang=self.lang,
                            source=cover_src,
                            timeout=6.0,
                            is_cancelled=lambda: self._stop,
                        )
                    except Exception:
                        c_matches = []
                if c_matches:
                    cover_match = c_matches[0]
            if self._stop:
                return None

            # 2. Synopsis & localized metadata lookup: follows configured metadata source (auto by language).
            if meta_src == cover_src and cover_match is not None:
                meta_match = cover_match
            elif not (has_lang_title and has_meta and has_lang_desc):
                m_matches: list[TitleMatch] = []
                if (
                    meta_src == METADATA_SOURCE_VNDB
                    and game.is_native_steam_game
                    and game.steam_appid is not None
                ):
                    try:
                        m_matches = query_vndb_by_steam_appid(
                            game.steam_appid, lang=self.lang, timeout=6.0
                        )
                    except Exception:
                        m_matches = []
                if self._stop:
                    return None
                if not m_matches and queries:
                    try:
                        m_matches, _ = detect_official_title(
                            queries,
                            lang=self.lang,
                            source=meta_src,
                            timeout=6.0,
                            is_cancelled=lambda: self._stop,
                        )
                    except Exception:
                        m_matches = []
                if m_matches:
                    meta_match = m_matches[0]
            if self._stop:
                return None

            best = cover_match or meta_match
            if cover_match is not None and not preserve_steam_cover and not p_path:
                urls = cover_match.ordered_cover_urls()
                if urls:
                    cached_p = ensure_portrait_cover_cached(
                        urls,
                        timeout=8.0,
                        is_cancelled=lambda: self._stop,
                    )
                    if cached_p is not None:
                        p_path = str(cached_p)
            if self._stop:
                return None

            for src_match in (cover_match, meta_match):
                if src_match is None:
                    continue
                if src_match.released and (src_match is meta_match or not released):
                    released = src_match.released
                dev_val = src_match.developer_for(self.lang) or src_match.developer
                if dev_val and (src_match is meta_match or not developer):
                    developer = dev_val
                if src_match.description and text_matches_language(src_match.description, "en"):
                    description = src_match.description
                for lk, tv in src_match.titles.items():
                    if tv:
                        titles_map[lk] = tv
                for lk, dv in src_match.developers.items():
                    if dv:
                        developers_map[lk] = dv

            for src_match in (meta_match, cover_match):
                if src_match is None:
                    continue
                if not native_lang_desc:
                    native_lang_desc = src_match.description_for(self.lang, strict=True)
                if not fallback_source_desc:
                    cand_desc = src_match.description_for(self.lang, strict=False)
                    if cand_desc:
                        fallback_source_desc = cand_desc

        # Emit cover & basic metadata IMMEDIATELY without waiting for screenshots or synopsis translation.
        if not self._stop and (
            p_path or released or developer or description or native_lang_desc or titles_map or developers_map or needs_upgrade
        ):
            self.metadata_ready.emit(
                game.game_id,
                "" if preserve_steam_cover else p_path,
                released,
                developer,
                description,
                self.lang,
                native_lang_desc,
                titles_map,
                developers_map,
                list(existing_previews),
            )

        needs_phase2_previews = not has_previews
        needs_phase2_desc = not native_lang_desc
        if not (needs_phase2_previews or needs_phase2_desc):
            return None
        return {
            "game": game,
            "best": best,
            "cover_match": cover_match,
            "meta_match": meta_match,
            "queries": queries,
            "preserve_steam_cover": preserve_steam_cover,
            "p_path": p_path,
            "released": released,
            "developer": developer,
            "description": description,
            "fallback_source_desc": fallback_source_desc,
            "native_lang_desc": native_lang_desc,
            "titles_map": titles_map,
            "developers_map": developers_map,
            "existing_previews": existing_previews,
            "needs_phase2_previews": needs_phase2_previews,
            "needs_phase2_desc": needs_phase2_desc,
        }

    def _fetch_phase2_previews_and_desc(self, ctx: dict[str, object]) -> None:
        if self._stop:
            return
        game = ctx["game"]
        assert isinstance(game, ManagedGame)
        best = ctx["best"]
        cover_match = ctx.get("cover_match")
        meta_match = ctx.get("meta_match")
        queries = ctx.get("queries")
        preserve_steam_cover = bool(ctx["preserve_steam_cover"])
        p_path = str(ctx["p_path"] or "")
        released = str(ctx["released"] or "")
        developer = str(ctx["developer"] or "")
        description = str(ctx["description"] or "")
        fallback_source_desc = str(ctx.get("fallback_source_desc") or "")
        native_lang_desc = str(ctx["native_lang_desc"] or "")
        titles_map = ctx["titles_map"]
        developers_map = ctx["developers_map"]
        preview_paths = list(ctx["existing_previews"])  # type: ignore[arg-type]

        if ctx["needs_phase2_previews"]:
            shot_sources: list[TitleMatch] = []
            for m in (cover_match, meta_match, best):
                if isinstance(m, TitleMatch) and m not in shot_sources and m.screenshots:
                    shot_sources.append(m)
            for m in shot_sources:
                if self._stop or len(preview_paths) >= 4:
                    break
                need = 4 - len(preview_paths)
                shot_urls = select_vndb_landscape_screenshot_urls(m.screenshots, max_count=need)
                for cp in ensure_landscape_previews_cached(
                    shot_urls,
                    timeout=8.0,
                    is_cancelled=lambda: self._stop,
                    max_images=need,
                ):
                    cp_str = str(cp)
                    if cp_str not in preview_paths:
                        preview_paths.append(cp_str)
            if (
                not self._stop
                and len(preview_paths) < 4
                and game.is_native_steam_game
                and game.steam_appid is not None
            ):
                need = 4 - len(preview_paths)
                store_urls = fetch_steam_store_screenshot_urls(
                    game.steam_appid,
                    timeout=6.0,
                    is_cancelled=lambda: self._stop,
                    max_count=need,
                )
                for cp in ensure_landscape_previews_cached(
                    store_urls,
                    timeout=8.0,
                    is_cancelled=lambda: self._stop,
                    max_images=need,
                ):
                    cp_str = str(cp)
                    if cp_str not in preview_paths:
                        preview_paths.append(cp_str)

        if self._stop:
            return
        localized_desc = native_lang_desc
        if not localized_desc and ctx["needs_phase2_desc"]:
            source_desc = description if (self.lang == "en" and description) else (
                fallback_source_desc or description or game.description_for(self.lang, strict=False)
            )
            if not source_desc and isinstance(queries, list) and queries:
                seen_sources = {
                    m.source
                    for m in (cover_match, meta_match)
                    if isinstance(m, TitleMatch) and m.source
                }
                for alt_src in (METADATA_SOURCE_VNDB, METADATA_SOURCE_YMGAL):
                    if self._stop or alt_src in seen_sources:
                        continue
                    try:
                        alt_matches, _ = detect_official_title(
                            queries,
                            lang=self.lang,
                            source=alt_src,
                            timeout=5.0,
                            is_cancelled=lambda: self._stop,
                        )
                    except Exception:
                        alt_matches = []
                    if alt_matches:
                        alt_m = alt_matches[0]
                        cand_strict = alt_m.description_for(self.lang, strict=True)
                        if cand_strict:
                            localized_desc = cand_strict
                            break
                        cand_any = alt_m.description_for(self.lang, strict=False)
                        if cand_any:
                            source_desc = cand_any
                            if not description and alt_m.description and text_matches_language(alt_m.description, "en"):
                                description = alt_m.description
                            break
            if not localized_desc and not self._stop:
                loc_title = (
                    (titles_map.get(self.lang) if isinstance(titles_map, dict) else "")
                    or game.title_for(self.lang)
                    or game.name
                )
                localized_desc = localize_description(
                    source_desc,
                    self.lang,
                    title=loc_title,
                    timeout=12.0,
                    fallback_to_source=True,
                    is_cancelled=lambda: self._stop,
                )
        if self._stop:
            return
        if preview_paths or localized_desc:
            self.metadata_ready.emit(
                game.game_id,
                "" if preserve_steam_cover else p_path,
                released,
                developer,
                description,
                self.lang,
                localized_desc,
                titles_map,
                developers_map,
                preview_paths,
            )

    def _pop_next_task(self) -> tuple[str, object] | None:
        """Select the highest-priority pending task: active detail game first, then Phase 1 covers, then Phase 2."""
        with self._sched_cond:
            while True:
                if self._stop:
                    return None
                prio_id = self._priority_game_id

                # 1. Active Level-2 detail game in Phase 1 (cover + VNDB metadata)
                if prio_id:
                    for idx, g in enumerate(self._p1_queue):
                        if g.game_id == prio_id:
                            self._active_tasks += 1
                            return ("p1", self._p1_queue.pop(idx))
                    # 2. Active Level-2 detail game in Phase 2 (synopsis + previews) ahead of other games
                    for idx, ctx in enumerate(self._p2_queue):
                        cg = ctx.get("game")
                        if isinstance(cg, ManagedGame) and cg.game_id == prio_id:
                            self._active_tasks += 1
                            return ("p2", self._p2_queue.pop(idx))

                # 3. Any remaining Phase 1 game (covers first)
                if self._p1_queue:
                    self._active_tasks += 1
                    return ("p1", self._p1_queue.pop(0))

                # 4. Any remaining Phase 2 game (background previews + translations)
                if self._p2_queue:
                    self._active_tasks += 1
                    return ("p2", self._p2_queue.pop(0))

                # All queues empty and no worker is still producing Phase 2 items -> finished!
                if self._active_tasks == 0:
                    return None
                self._sched_cond.wait(timeout=0.5)

    def _scheduler_worker_loop(self) -> None:
        while not self._stop:
            task = self._pop_next_task()
            if task is None:
                return
            kind, payload = task
            try:
                if kind == "p1":
                    assert isinstance(payload, ManagedGame)
                    ctx = self._fetch_phase1_cover_and_meta(payload)
                    if ctx is not None and not self._stop:
                        with self._sched_cond:
                            if payload.game_id == self._priority_game_id:
                                self._p2_queue.insert(0, ctx)
                            else:
                                self._p2_queue.append(ctx)
                            self._sched_cond.notify_all()
                else:
                    assert isinstance(payload, dict)
                    self._fetch_phase2_previews_and_desc(payload)
            except Exception:
                pass
            finally:
                with self._sched_cond:
                    self._active_tasks = max(0, self._active_tasks - 1)
                    self._sched_cond.notify_all()

    def run(self) -> None:
        with self._sched_cond:
            prio_id = self._priority_game_id
            ordered = sorted(
                self.games,
                key=lambda g: (
                    0 if (prio_id and g.game_id == prio_id) else 1,
                    0 if not g.cover_for(self.lang) else 1,
                ),
            )
            self._p1_queue = list(ordered)
            self._seen_p1_ids = {g.game_id for g in ordered}
            self._p2_queue = []
            self._active_tasks = 0
            self._started_sched = True

        worker_count = min(4, max(1, len(self._p1_queue)))
        threads = [
            threading.Thread(
                target=self._scheduler_worker_loop,
                name=f"gm-meta-worker-{i}",
                daemon=True,
            )
            for i in range(worker_count)
        ]
        for t in threads:
            t.start()
        for t in threads:
            while t.is_alive():
                t.join(timeout=0.25)
                if self._stop:
                    return


_COVER_PIXMAP_CACHE: OrderedDict[tuple[str, int, int], QPixmap] = OrderedDict()
_COVER_PIXMAP_CACHE_MAX = 64


def _load_cached_cover_pixmap(path_str: str) -> QPixmap | None:
    """Decode and LRU-cache cover QPixmaps keyed by `(path, mtime_ns, size)` to keep Level-1 instant."""
    if not path_str:
        return None
    p = Path(path_str)
    try:
        st = p.stat()
    except OSError:
        return None
    if st.st_size <= 0:
        return None
    key = (path_str, st.st_mtime_ns, st.st_size)
    cached = _COVER_PIXMAP_CACHE.get(key)
    if cached is not None and not cached.isNull():
        _COVER_PIXMAP_CACHE.move_to_end(key)
        return cached
    img = QImage(path_str)
    if img.isNull():
        return None
    pm = QPixmap.fromImage(img)
    if pm.isNull():
        return None
    _COVER_PIXMAP_CACHE[key] = pm
    _COVER_PIXMAP_CACHE.move_to_end(key)
    while len(_COVER_PIXMAP_CACHE) > _COVER_PIXMAP_CACHE_MAX:
        _COVER_PIXMAP_CACHE.popitem(last=False)
    return pm


class _PlaytimeRefreshWorker(QThread):
    """Non-blocking worker reading live Steam playtime from CEF/localconfig without stalling the UI."""

    loaded = Signal(object)  # dict[int, SteamPlaytimeInfo]

    def __init__(self, appids: list[int]) -> None:
        super().__init__()
        self.appids = list(appids)
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        if self._stop:
            return
        try:
            data = read_live_steam_playtime_map(self.appids)
        except Exception:
            data = {}
        if not self._stop:
            self.loaded.emit(data)


class _LibraryDiscoverWorker(QThread):
    """Background worker scanning for newly installed/external games without freezing Level-1 switches."""

    discovered = Signal(object)  # list[ManagedGame]

    def __init__(self, library: GameLibrary, default_proton: str) -> None:
        super().__init__()
        self.library = library
        self.default_proton = default_proton
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        if self._stop:
            return
        try:
            found = self.library.discover_installed_games(default_proton=self.default_proton)
        except Exception:
            found = []
        if not self._stop:
            self.discovered.emit(found)


class _SteamLiveSyncWorker(QThread):
    """Background worker syncing Proton compat tool or Launch Options live to Steam via CEF."""

    synced = Signal(bool, bool, str)  # (live_ready, wrote_vdf, detail)

    def __init__(self, task: Callable[[], tuple[bool, bool, str]]) -> None:
        super().__init__()
        self._task = task
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        if self._stop:
            return
        try:
            live_ready, wrote_vdf, detail = self._task()
        except Exception as exc:
            live_ready, wrote_vdf, detail = False, False, str(exc)
        if not self._stop:
            self.synced.emit(live_ready, wrote_vdf, detail)


class _SteamRunningProbeWorker(QThread):
    """Background probe checking whether tracked Steam-launched games are still running."""

    statuses = Signal(object)  # dict[str, bool]

    def __init__(self, targets: list[tuple[str, int | None, str]]) -> None:
        super().__init__()
        self.targets = list(targets)
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        out: dict[str, bool] = {}
        for gid, appid, exe_name in self.targets:
            if self._stop:
                return
            alive = is_steam_game_process_running(appid, exe_name=exe_name)
            if not alive and appid is not None:
                cef_alive = steam_cef_is_app_running(appid, timeout=1.2)
                if cef_alive is True:
                    alive = True
            out[gid] = alive
        if not self._stop:
            self.statuses.emit(out)


class _PortraitCoverArt(QWidget):
    """Full-bleed rounded vertical cover art surface with Steam-style hover sheen."""

    CORNER_RADIUS = 10.0

    def __init__(self, title: str, parent=None) -> None:
        super().__init__(parent)
        self._title = title
        self._pixmap: QPixmap | None = None
        self._scaled_cache_key: tuple[int, int, int] | None = None
        self._scaled_pixmap: QPixmap | None = None
        self._hover_progress: float = 0.0
        self.setMinimumSize(120, 180)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def set_hover_progress(self, progress: float) -> None:
        clamped = max(0.0, min(1.0, float(progress)))
        if abs(self._hover_progress - clamped) > 0.001:
            self._hover_progress = clamped
            self.update()

    def set_image_path(self, path_str: str) -> None:
        pm = _load_cached_cover_pixmap(path_str)
        self._pixmap = pm
        self._scaled_cache_key = None
        self._scaled_pixmap = None
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHints(
            QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform
        )
        radius = self.CORNER_RADIUS
        outer = QRectF(0.5, 0.5, max(1.0, self.width() - 1.0), max(1.0, self.height() - 1.0))
        clip = QPainterPath()
        clip.addRoundedRect(outer, radius, radius)

        painter.save()
        painter.setClipPath(clip)
        if self._pixmap is not None and not self._pixmap.isNull():
            dpr = max(1.0, float(self.devicePixelRatioF()))
            tw = max(1, int(round(self.width() * dpr)))
            th = max(1, int(round(self.height() * dpr)))
            cache_key = (int(self._pixmap.cacheKey()), tw, th)
            if self._scaled_cache_key == cache_key and self._scaled_pixmap is not None:
                scaled = self._scaled_pixmap
            else:
                # Always center-crop to fill the full portrait card so 16:9 covers match standard card size.
                scaled = self._pixmap.scaled(
                    tw,
                    th,
                    Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    Qt.TransformationMode.SmoothTransformation,
                )
                scaled.setDevicePixelRatio(dpr)
                self._scaled_cache_key = cache_key
                self._scaled_pixmap = scaled
            dw = scaled.width() / dpr
            dh = scaled.height() / dpr
            x = (self.width() - dw) / 2.0
            y = (self.height() - dh) / 2.0
            painter.drawPixmap(QRectF(x, y, dw, dh).topLeft(), scaled)
        else:
            grad = QLinearGradient(0, 0, 0, self.height())
            grad.setColorAt(0.0, QColor("#eef3f8"))
            grad.setColorAt(1.0, QColor("#dce5ef"))
            painter.fillRect(outer, grad)
            painter.setPen(QColor("#57606a"))
            painter.drawText(
                self.rect().adjusted(12, 12, -12, -12),
                Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                self._title,
            )
        t = self._hover_progress
        w = float(self.width())
        h = float(self.height())
        # Steam-style subtle diagonal glass sheen anchored at the top-right corner
        # even when idle, gliding smoothly down-left across the cover on hover.
        vx = -0.34 * h
        vy = w
        vlen = (vx * vx + vy * vy) ** 0.5 or 1.0
        nx, ny = vx / vlen, vy / vlen
        cx = 0.5 * w
        cy = h * (0.12 + 0.35 * t)
        span = 0.55 * h
        sheen = QLinearGradient(
            cx - nx * span,
            cy - ny * span,
            cx + nx * span,
            cy + ny * span,
        )
        soft_alpha = int(round(14.0 + 18.0 * t))
        peak_alpha = int(round(24.0 + 28.0 * t))
        sheen.setColorAt(0.0, QColor(255, 255, 255, soft_alpha))
        sheen.setColorAt(0.42, QColor(255, 255, 255, peak_alpha))
        sheen.setColorAt(0.52, QColor(255, 255, 255, int(round(peak_alpha * 0.18))))
        sheen.setColorAt(0.62, QColor(255, 255, 255, 0))
        painter.fillRect(outer, sheen)
        painter.restore()

        border_path = QPainterPath()
        border_path.addRoundedRect(outer, radius, radius)
        painter.setPen(QPen(QColor("#d0d7de"), 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(border_path)
        painter.end()


class _GameCoverCard(QFrame):
    """Clickable full-bleed portrait game card in the Installed Games grid with hover zoom."""

    clicked = Signal(object)  # ManagedGame
    hovered = Signal(object)  # _GameCoverCard
    unhovered = Signal(object)  # _GameCoverCard
    context_menu_requested = Signal(object, object)  # (ManagedGame, QPoint globalPos)

    BASE_RECT = QRect(5, 8, 190, 285)
    HOVER_RECT = QRect(0, 0, 200, 301)

    def __init__(
        self,
        game: ManagedGame,
        parent=None,
        *,
        cover_resolver: Callable[[str, str], str] | None = None,
    ) -> None:
        super().__init__(parent)
        self.game = game
        self._cover_resolver = cover_resolver
        cur_lang = get_language()
        disp_title = game.title_for(cur_lang)
        self._base_rect = QRect(self.BASE_RECT)
        self._hover_rect = QRect(self.HOVER_RECT)
        self.setObjectName("gameCard")
        self.setGeometry(self._base_rect)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pressed: bool = False

        vbox = QVBoxLayout(self)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(0)

        self.art = _PortraitCoverArt(disp_title)
        self.art.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        raw_cover = game.cover_for(cur_lang)
        disp_cover = (
            self._cover_resolver(game.game_id, raw_cover)
            if self._cover_resolver is not None
            else raw_cover
        )
        self.art.set_image_path(disp_cover)
        vbox.addWidget(self.art, 1)

        self._hover_progress: float = 0.0
        self._zoom_anim = QVariantAnimation(self)
        self._zoom_anim.setDuration(180)
        self._zoom_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._zoom_anim.valueChanged.connect(self._apply_hover_progress)

    def set_slot_geometry(self, base_rect: QRect, hover_rect: QRect) -> None:
        self._base_rect = QRect(base_rect)
        self._hover_rect = QRect(hover_rect)
        self._apply_hover_progress(self._hover_progress)

    def _apply_hover_progress(self, value: object) -> None:
        t = max(0.0, min(1.0, float(value)))
        self._hover_progress = t
        self.art.set_hover_progress(t)
        b = self._base_rect
        h = self._hover_rect
        x = int(round(b.x() + (h.x() - b.x()) * t))
        y = int(round(b.y() + (h.y() - b.y()) * t))
        w = int(round(b.width() + (h.width() - b.width()) * t))
        hh = int(round(b.height() + (h.height() - b.height()) * t))
        self.setGeometry(x, y, w, hh)

    def _animate_zoom(self, target: float) -> None:
        self._zoom_anim.stop()
        self._zoom_anim.setStartValue(self._hover_progress)
        self._zoom_anim.setEndValue(target)
        self._zoom_anim.start()

    def update_game(self, game: ManagedGame) -> None:
        self.game = game
        cur_lang = get_language()
        disp_title = game.title_for(cur_lang)
        self.art._title = disp_title
        raw_cover = game.cover_for(cur_lang)
        disp_cover = (
            self._cover_resolver(game.game_id, raw_cover)
            if self._cover_resolver is not None
            else raw_cover
        )
        self.art.set_image_path(disp_cover)

    def enterEvent(self, event) -> None:
        parent = self.parentWidget()
        if parent is not None:
            parent.raise_()
        self.raise_()
        self._animate_zoom(1.0)
        self.hovered.emit(self)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._animate_zoom(0.0)
        self.unhovered.emit(self)
        super().leaveEvent(event)

    def contextMenuEvent(self, event) -> None:
        self.context_menu_requested.emit(self.game, event.globalPos())
        event.accept()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        was_pressed = self._pressed
        self._pressed = False
        if (
            event.button() == Qt.MouseButton.LeftButton
            and (was_pressed or self.rect().contains(event.position().toPoint()))
            and self.rect().contains(event.position().toPoint())
        ):
            event.accept()
            self.clicked.emit(self.game)
            return
        super().mouseReleaseEvent(event)


class _GameCardSlot(QWidget):
    """Grid cell allowing its child `_GameCoverCard` to scale cleanly without grid reflow."""

    SLOT_WIDTH = 200
    SLOT_HEIGHT = 301

    def __init__(self, card: _GameCoverCard, parent=None) -> None:
        super().__init__(parent)
        self.setFixedSize(self.SLOT_WIDTH, self.SLOT_HEIGHT)
        self.card = card
        self.card.setParent(self)
        self.card.setGeometry(_GameCoverCard.BASE_RECT)
        self.card.show()

    def set_slot_geometry(self, slot_w: int, slot_h: int, base_rect: QRect, hover_rect: QRect) -> None:
        self.setFixedSize(slot_w, slot_h)
        self.card.set_slot_geometry(base_rect, hover_rect)


class _HoverPreviewImageCanvas(QWidget):
    """16:9 image canvas inside the Steam-style hover preview card."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._pixmap: QPixmap | None = None
        self._placeholder: str = ""
        self.setFixedSize(310, 174)

    def set_image_path(self, path: Path | None, placeholder: str = "") -> None:
        self._placeholder = placeholder
        if path is not None and path.is_file():
            img = QImage(str(path))
            if not img.isNull():
                self._pixmap = QPixmap.fromImage(img)
                self.update()
                return
        self._pixmap = None
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHints(
            QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform
        )
        rect = QRectF(0, 0, self.width(), self.height())

        if self._pixmap is not None and not self._pixmap.isNull():
            dpr = max(1.0, float(self.devicePixelRatioF()))
            tw = max(1, int(round(self.width() * dpr)))
            th = max(1, int(round(self.height() * dpr)))
            ratio = self._pixmap.width() / max(1, self._pixmap.height())
            mode = (
                Qt.AspectRatioMode.KeepAspectRatioByExpanding
                if ratio >= 1.15
                else Qt.AspectRatioMode.KeepAspectRatio
            )
            if mode == Qt.AspectRatioMode.KeepAspectRatio:
                painter.fillRect(rect, QColor("#eef2f6"))
            scaled = self._pixmap.scaled(tw, th, mode, Qt.TransformationMode.SmoothTransformation)
            scaled.setDevicePixelRatio(dpr)
            dw = scaled.width() / dpr
            dh = scaled.height() / dpr
            x = (self.width() - dw) / 2.0
            y = (self.height() - dh) / 2.0
            painter.drawPixmap(QRectF(x, y, dw, dh).topLeft(), scaled)
        else:
            grad = QLinearGradient(0, 0, 0, self.height())
            grad.setColorAt(0.0, QColor("#eef3f8"))
            grad.setColorAt(1.0, QColor("#dce5ef"))
            painter.fillRect(rect, grad)
            painter.setPen(QColor("#57606a"))
            painter.drawText(
                self.rect().adjusted(10, 10, -10, -10),
                Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                self._placeholder,
            )
        painter.end()


class _GameHoverPreviewPopup(QWidget):
    """In-window Steam-style hover preview card centered on the hovered game card."""

    POPUP_WIDTH = 336

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("hoverPreviewWindow")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAutoFillBackground(False)
        self.setFixedWidth(self.POPUP_WIDTH)
        self.hide()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._card_frame = QFrame(self)
        self._card_frame.setObjectName("hoverPreviewCard")
        outer.addWidget(self._card_frame)

        vbox = QVBoxLayout(self._card_frame)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(0)

        vbox.addSpacing(12)
        vbox.addStretch(1)

        self._lbl_title = QLabel()
        self._lbl_title.setObjectName("hoverPreviewTitle")
        self._lbl_title.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._lbl_title.setWordWrap(True)
        self._lbl_title.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        vbox.addWidget(self._lbl_title, 0)

        vbox.addSpacing(12)
        vbox.addStretch(1)

        self._canvas = _HoverPreviewImageCanvas()
        vbox.addWidget(self._canvas, 0, Qt.AlignmentFlag.AlignHCenter)

        self._canvas_gap = QWidget(self._card_frame)
        self._canvas_gap.setFixedHeight(12)
        self._canvas_gap.setStyleSheet("background: transparent;")
        vbox.addWidget(self._canvas_gap, 0)
        vbox.addStretch(1)

        self._lbl_playtime = QLabel()
        self._lbl_playtime.setObjectName("hoverPreviewMeta")
        self._lbl_playtime.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._lbl_playtime.setWordWrap(True)
        self._lbl_playtime.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        vbox.addWidget(self._lbl_playtime, 0)

        vbox.addSpacing(12)
        vbox.addStretch(1)

        self._preview_paths: list[Path] = []
        self._preview_idx: int = 0
        self._title_text: str = ""
        self._current_game_id: str = ""
        self._slide_timer = QTimer(self)
        self._slide_timer.setInterval(2200)
        self._slide_timer.timeout.connect(self._advance_slide)

        self._opacity_effect = QGraphicsOpacityEffect(self)
        self._opacity_effect.setOpacity(0.0)
        self.setGraphicsEffect(self._opacity_effect)
        self._fading_out = False
        self._fade_anim = QVariantAnimation(self)
        self._fade_anim.valueChanged.connect(self._on_fade_value)
        self._fade_anim.finished.connect(self._on_fade_finished)

    def _on_fade_value(self, value) -> None:
        try:
            self._opacity_effect.setOpacity(max(0.0, min(1.0, float(value))))
        except (TypeError, ValueError):
            pass

    def _on_fade_finished(self) -> None:
        if self._fading_out:
            self._fading_out = False
            self._opacity_effect.setOpacity(0.0)
            self.hide()

    @staticmethod
    def _format_duration(minutes: int) -> str:
        if minutes < 60:
            return tr("hover_playtime_mins", mins=minutes)
        return tr("hover_playtime_hours", hours=f"{minutes / 60.0:.1f}")

    def _advance_slide(self) -> None:
        if len(self._preview_paths) <= 1:
            self._slide_timer.stop()
            return
        self._preview_idx = (self._preview_idx + 1) % len(self._preview_paths)
        self._canvas.set_image_path(self._preview_paths[self._preview_idx], self._title_text)

    def hide_preview(self, *, immediate: bool = False) -> None:
        self._slide_timer.stop()
        if immediate or not self.isVisible():
            self._fade_anim.stop()
            self._fading_out = False
            self._opacity_effect.setOpacity(0.0)
            self.hide()
            return
        cur = float(self._opacity_effect.opacity())
        if cur <= 0.01:
            self._fade_anim.stop()
            self._fading_out = False
            self._opacity_effect.setOpacity(0.0)
            self.hide()
            return
        if self._fading_out and self._fade_anim.state() == QVariantAnimation.State.Running:
            return
        self._fade_anim.stop()
        self._fading_out = True
        self._fade_anim.setDuration(max(60, int(round(170 * cur))))
        self._fade_anim.setEasingCurve(QEasingCurve.Type.InQuad)
        self._fade_anim.setStartValue(cur)
        self._fade_anim.setEndValue(0.0)
        self._fade_anim.start()

    def refresh_preview_images(self, game: ManagedGame) -> None:
        """Update slides live when background VNDB/Steam Store preview images finish caching."""
        if not self.isVisible() or self._current_game_id != game.game_id:
            return
        new_paths = find_steam_game_preview_images(
            steam_appid=game.steam_appid,
            is_native_steam=game.is_native_steam_game,
            preferred_images=game.valid_preview_images(),
        )
        if not new_paths or new_paths == self._preview_paths:
            return
        self._preview_paths = new_paths
        self._preview_idx = 0
        if self._canvas.isVisible():
            self._canvas.set_image_path(self._preview_paths[0], self._title_text)
        if len(self._preview_paths) > 1:
            self._slide_timer.start()
        else:
            self._slide_timer.stop()

    def show_for_card(
        self,
        card: _GameCoverCard,
        game: ManagedGame,
        playtime: SteamPlaytimeInfo | None,
        *,
        cover_path_override: str | None = None,
        use_local_playtime: bool = False,
    ) -> None:
        host = self.parentWidget() or card.window()
        if host is None:
            self.hide_preview()
            return

        cur_lang = get_language()
        title = game.title_for(cur_lang) or game.name
        self._title_text = title
        self._lbl_title.setText(title)

        if use_local_playtime:
            total_mins = max(0, int(game.local_playtime_minutes or 0))
            recent_mins = max(0, int(game.local_playtime_2weeks_minutes() or 0))
        else:
            total_mins = (
                max(0, int(playtime.playtime_minutes))
                if playtime is not None
                else max(0, int(game.playtime_minutes or 0))
            )
            recent_mins = max(0, int(playtime.playtime_2weeks_minutes)) if playtime is not None else 0
        pt_lines: list[str] = [tr("hover_playtime_section")]
        if total_mins > 0 or recent_mins > 0:
            if recent_mins > 0:
                pt_lines.append(
                    tr("hover_playtime_recent", time=self._format_duration(recent_mins))
                )
            pt_lines.append(
                tr("hover_playtime_total", time=self._format_duration(max(total_mins, recent_mins)))
            )
        else:
            pt_lines.append(tr("hover_playtime_none"))
        pt_text = "\n".join(pt_lines)
        self._lbl_playtime.setText(pt_text)

        card_rect = QRect(card.mapTo(host, QPoint(0, 0)), card.size())
        slot = card.parentWidget()
        anchor_rect = (
            QRect(slot.mapTo(host, QPoint(0, 0)), slot.size())
            if isinstance(slot, _GameCardSlot)
            else card_rect
        )
        avail = host.rect().adjusted(4, 4, -4, -4)
        pw = self.POPUP_WIDTH
        self.setFixedWidth(pw)
        inner_w = pw - 2

        self._lbl_title.setFixedWidth(inner_w)
        self._lbl_title.setMinimumHeight(0)
        self._lbl_title.setMaximumHeight(16777215)
        self._lbl_title.ensurePolished()
        title_h = self._lbl_title.heightForWidth(inner_w)
        if title_h <= 0:
            title_h = self._lbl_title.sizeHint().height()
        title_h += 2
        self._lbl_title.setMinimumHeight(title_h)

        self._lbl_playtime.setFixedWidth(inner_w)
        self._lbl_playtime.setMinimumHeight(0)
        self._lbl_playtime.setMaximumHeight(16777215)
        self._lbl_playtime.ensurePolished()
        pt_h = self._lbl_playtime.heightForWidth(inner_w)
        if pt_h <= 0:
            pt_h = self._lbl_playtime.sizeHint().height()
        pt_h += 2
        self._lbl_playtime.setMinimumHeight(pt_h)

        self._current_game_id = game.game_id
        self._preview_paths = find_steam_game_preview_images(
            steam_appid=game.steam_appid,
            is_native_steam=game.is_native_steam_game,
            cover_path=cover_path_override if cover_path_override is not None else game.cover_for(cur_lang),
            preferred_images=game.valid_preview_images(),
        )
        self._preview_idx = 0
        has_preview = bool(self._preview_paths)
        self._canvas.setVisible(has_preview)
        self._canvas_gap.setVisible(has_preview)

        full_16_9_h = int(round(inner_w * 9.0 / 16.0))
        max_host_h = max(240, avail.height())
        if has_preview:
            needed_h = 50 + title_h + full_16_9_h + pt_h
            ph = min(needed_h, max_host_h)
            # Match height parity with the main card slot so top and bottom offsets from center are pixel-identical.
            if (ph - anchor_rect.height()) % 2 != 0:
                if ph + 1 <= max_host_h:
                    ph += 1
                elif ph > 240:
                    ph -= 1
            avail_canvas_h = max(120, ph - 50 - title_h - pt_h)
            canvas_h = min(full_16_9_h, avail_canvas_h)
            canvas_w = inner_w if canvas_h == full_16_9_h else min(inner_w, int(round(canvas_h * 16.0 / 9.0)))
            self._canvas.setFixedSize(canvas_w, canvas_h)
            self._canvas.set_image_path(self._preview_paths[0], title)
        else:
            needed_h = 38 + title_h + pt_h
            ph = min(needed_h, max_host_h)
            if (ph - anchor_rect.height()) % 2 != 0 and ph + 1 <= max_host_h:
                ph += 1
            self._canvas.set_image_path(None, title)

        if len(self._preview_paths) > 1:
            self._slide_timer.start()
        else:
            self._slide_timer.stop()

        self.setFixedSize(pw, ph)
        gap = 10

        def _clamp(val: int, lo: int, hi: int) -> int:
            if hi < lo:
                return lo
            return max(lo, min(val, hi))

        anchor_center_y = anchor_rect.top() + anchor_rect.height() / 2.0
        y_side = _clamp(int(round(anchor_center_y - ph / 2.0)), avail.top(), avail.bottom() + 1 - ph)
        x_vert = _clamp(
            int(round(anchor_rect.left() + (anchor_rect.width() - pw) / 2.0)),
            avail.left(),
            avail.right() + 1 - pw,
        )
        candidates = [
            QPoint(card_rect.right() + 1 + gap, y_side),          # right of card
            QPoint(card_rect.left() - gap - pw, y_side),          # left of card
            QPoint(x_vert, card_rect.bottom() + 1 + gap),         # below card
            QPoint(x_vert, card_rect.top() - gap - ph),           # above card
        ]

        chosen: QPoint | None = None
        for pt in candidates:
            rect = QRect(pt, QSize(pw, ph))
            if avail.contains(rect) and not rect.intersects(card_rect):
                chosen = pt
                break

        if chosen is None:
            best_area = -1
            for pt in candidates:
                rect = QRect(pt, QSize(pw, ph))
                if rect.intersects(card_rect):
                    continue
                inter = rect.intersected(avail)
                area = max(0, inter.width()) * max(0, inter.height())
                if area > best_area:
                    best_area = area
                    chosen = pt

        if chosen is None:
            self.hide_preview(immediate=True)
            return
        self._fade_anim.stop()
        self._fading_out = False
        self.setGeometry(chosen.x(), chosen.y(), pw, ph)
        self._opacity_effect.setOpacity(0.0)
        self.raise_()
        self.show()
        self._fade_anim.setDuration(220)
        self._fade_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._fade_anim.setStartValue(0.0)
        self._fade_anim.setEndValue(1.0)
        self._fade_anim.start()


class _DropCoverScrollArea(QScrollArea):
    """Responsive portrait cover grid with drag-and-drop import support (6 cards per row, edge-aligned)."""

    MAX_COLS = 6
    H_SPACING = 6
    HOVER_INSET_X = 5
    HOVER_INSET_Y = 8
    SCROLLBAR_HIDE_MS = 1200
    paths_dropped = Signal(list)

    def __init__(self, parent=None, *, overlay_parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setAcceptDrops(True)
        self.viewport().setAcceptDrops(True)
        self.viewport().setMouseTracking(True)

        self._slots: list[_GameCardSlot] = []
        self._empty_label = QLabel()
        self._empty_label.setObjectName("libEmptyHint")
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_label.setWordWrap(True)
        self._empty_label.setVisible(False)
        self._last_cols = 0
        self._last_rows = 0
        self._last_vw = 0

        # Auto-hiding overlay vertical scrollbar pinned to the window's rightmost gutter so it never covers art.
        self._syncing_vbar = False
        self._overlay_host = overlay_parent if overlay_parent is not None else self
        self._overlay_vbar = QScrollBar(Qt.Orientation.Vertical, self._overlay_host)
        self._overlay_vbar.setObjectName("overlayScrollBar")
        self._overlay_vbar.hide()
        self._vbar_hide_timer = QTimer(self)
        self._vbar_hide_timer.setSingleShot(True)
        self._vbar_hide_timer.setInterval(self.SCROLLBAR_HIDE_MS)
        self._vbar_hide_timer.timeout.connect(self._hide_overlay_scrollbar)

        self._container = QWidget()
        self._container.setObjectName("centralSurface")
        self._container.setMouseTracking(True)
        self._grid = QGridLayout(self._container)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(self.H_SPACING)
        self._grid.setVerticalSpacing(0)
        self._grid.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.setWidget(self._container)

        native_vbar = self.verticalScrollBar()
        native_vbar.rangeChanged.connect(self._on_native_vbar_range_changed)
        native_vbar.valueChanged.connect(self._on_native_vbar_value_changed)
        self._overlay_vbar.valueChanged.connect(self._on_overlay_vbar_value_changed)
        self._overlay_vbar.sliderPressed.connect(self._vbar_hide_timer.stop)
        self._overlay_vbar.sliderReleased.connect(self._schedule_overlay_scrollbar_hide)
        self._overlay_vbar.installEventFilter(self)

    def _position_overlay_scrollbar(self) -> None:
        overlay = getattr(self, "_overlay_vbar", None)
        if overlay is None:
            return
        host = self._overlay_host
        bar_w = 10
        if host is self:
            x = max(0, self.width() - bar_w - 1)
            y = 2
        else:
            top_left = self.mapTo(host, QPoint(0, 0))
            x = max(0, host.width() - bar_w - 1)
            y = top_left.y() + 2
        h = max(0, self.height() - 4)
        overlay.setGeometry(x, y, bar_w, h)
        overlay.raise_()

    def _sync_overlay_scrollbar_metrics(self) -> None:
        overlay = getattr(self, "_overlay_vbar", None)
        if overlay is None:
            return
        native = self.verticalScrollBar()
        self._syncing_vbar = True
        try:
            overlay.setRange(native.minimum(), native.maximum())
            overlay.setPageStep(native.pageStep())
            overlay.setSingleStep(native.singleStep())
            overlay.setValue(native.value())
        finally:
            self._syncing_vbar = False
        if native.maximum() <= native.minimum():
            self._vbar_hide_timer.stop()
            overlay.hide()

    def _on_native_vbar_range_changed(self, _min_val: int, _max_val: int) -> None:
        self._sync_overlay_scrollbar_metrics()
        self._position_overlay_scrollbar()

    def _on_native_vbar_value_changed(self, value: int) -> None:
        if self._syncing_vbar:
            return
        self._syncing_vbar = True
        try:
            self._overlay_vbar.setValue(value)
        finally:
            self._syncing_vbar = False
        self._reveal_overlay_scrollbar()

    def _on_overlay_vbar_value_changed(self, value: int) -> None:
        if self._syncing_vbar:
            return
        self._syncing_vbar = True
        try:
            self.verticalScrollBar().setValue(value)
        finally:
            self._syncing_vbar = False
        self._reveal_overlay_scrollbar()

    def _reveal_overlay_scrollbar(self) -> None:
        overlay = getattr(self, "_overlay_vbar", None)
        if overlay is None:
            return
        self._sync_overlay_scrollbar_metrics()
        native = self.verticalScrollBar()
        if native.maximum() <= native.minimum():
            return
        self._position_overlay_scrollbar()
        overlay.show()
        overlay.raise_()
        if overlay.isSliderDown() or overlay.underMouse():
            self._vbar_hide_timer.stop()
        else:
            self._vbar_hide_timer.start()

    def _schedule_overlay_scrollbar_hide(self) -> None:
        overlay = getattr(self, "_overlay_vbar", None)
        if (
            overlay is not None
            and overlay.isVisible()
            and not overlay.isSliderDown()
            and not overlay.underMouse()
        ):
            self._vbar_hide_timer.start()

    def _hide_overlay_scrollbar(self) -> None:
        overlay = getattr(self, "_overlay_vbar", None)
        if overlay is None or overlay.isSliderDown() or overlay.underMouse():
            return
        overlay.hide()

    def eventFilter(self, obj, event) -> bool:
        overlay = getattr(self, "_overlay_vbar", None)
        if overlay is not None and obj is overlay:
            etype = event.type()
            if etype in (QEvent.Type.Enter, QEvent.Type.MouseMove, QEvent.Type.MouseButtonPress):
                self._vbar_hide_timer.stop()
            elif etype == QEvent.Type.Leave:
                self._schedule_overlay_scrollbar_hide()
            return False
        return super().eventFilter(obj, event)

    def viewportEvent(self, event) -> bool:
        if getattr(self, "_overlay_vbar", None) is not None:
            etype = event.type()
            if etype == QEvent.Type.Wheel:
                self._reveal_overlay_scrollbar()
            elif etype == QEvent.Type.MouseMove:
                if event.position().x() >= self.viewport().width() - 24:
                    self._reveal_overlay_scrollbar()
            elif etype == QEvent.Type.Leave:
                self._schedule_overlay_scrollbar_hide()
        return super().viewportEvent(event)

    def wheelEvent(self, event) -> None:
        super().wheelEvent(event)
        self._reveal_overlay_scrollbar()

    def set_empty_text(self, text: str) -> None:
        self._empty_label.setText(text)

    def set_cards(self, cards: list[_GameCoverCard]) -> None:
        while self._grid.count():
            item = self._grid.takeAt(0)
            w = item.widget()
            if w is not None and w is not self._empty_label:
                w.setParent(None)
                w.deleteLater()
        self._slots = [_GameCardSlot(card) for card in cards]
        self._last_cols = 0
        self._last_vw = 0
        self._reflow()

    def _reflow(self) -> None:
        if not self._slots:
            for c in range(max(self._last_cols + 2, 8)):
                self._grid.setColumnStretch(c, 0)
            for r in range(max(self._last_rows + 2, 4)):
                self._grid.setRowStretch(r, 0)
            self._last_cols = 0
            self._last_rows = 0
            self._last_vw = 0
            self._empty_label.setVisible(True)
            self._grid.addWidget(self._empty_label, 0, 0)
            self._grid.setColumnStretch(0, 1)
            self._grid.setRowStretch(0, 1)
            self._sync_overlay_scrollbar_metrics()
            return

        self._empty_label.setVisible(False)
        self._grid.removeWidget(self._empty_label)
        vw = max(240, self.viewport().width())
        if vw >= 960:
            cols = self.MAX_COLS
        else:
            cols = max(1, min(self.MAX_COLS, (vw + self.H_SPACING) // (156 + self.H_SPACING)))
        if cols == self._last_cols and vw == self._last_vw and self._grid.count() == len(self._slots):
            self._position_overlay_scrollbar()
            self._sync_overlay_scrollbar_metrics()
            return

        base_slot_w = max(140, (vw - (cols - 1) * self.H_SPACING) // cols)
        rem = max(0, vw - (cols * base_slot_w + (cols - 1) * self.H_SPACING))
        base_w = max(120, base_slot_w - 2 * self.HOVER_INSET_X)
        base_h = int(round(base_w * 1.5))
        hover_w = base_slot_w
        hover_h = base_h + 2 * self.HOVER_INSET_Y

        rows = (len(self._slots) - 1) // cols + 1
        prev_cols = self._last_cols
        prev_rows = self._last_rows
        self._last_cols = cols
        self._last_rows = rows
        self._last_vw = vw

        while self._grid.count():
            self._grid.takeAt(0)
        for c in range(max(cols + 2, prev_cols + 2, 8)):
            self._grid.setColumnStretch(c, 0)
        for r in range(max(rows + 2, prev_rows + 2, 4)):
            self._grid.setRowStretch(r, 0)

        for idx, slot in enumerate(self._slots):
            col = idx % cols
            col_w = base_slot_w + (1 if col < rem else 0)
            if cols == 1:
                bx = (col_w - base_w) // 2
                hx = (col_w - hover_w) // 2
            elif col == 0:
                bx = 0
                hx = 0
            elif col == cols - 1:
                bx = col_w - base_w
                hx = col_w - hover_w
            else:
                bx = (col_w - base_w) // 2
                hx = (col_w - hover_w) // 2
            slot.set_slot_geometry(
                col_w,
                hover_h,
                QRect(bx, self.HOVER_INSET_Y, base_w, base_h),
                QRect(hx, 0, hover_w, hover_h),
            )
            self._grid.addWidget(slot, idx // cols, col)
            slot.show()
            slot.card.show()
        self._grid.setRowStretch(rows, 1)
        self._container.updateGeometry()
        self._position_overlay_scrollbar()
        self._sync_overlay_scrollbar_metrics()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._reflow()
        self._position_overlay_scrollbar()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self, self._reflow)

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        timer = getattr(self, "_vbar_hide_timer", None)
        if timer is not None:
            timer.stop()
        overlay = getattr(self, "_overlay_vbar", None)
        if overlay is not None:
            overlay.hide()

    def dragEnterEvent(self, event) -> None:
        if extract_dropped_game_paths(event):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:
        if extract_dropped_game_paths(event):
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:
        paths = extract_dropped_game_paths(event)
        if paths:
            self.paths_dropped.emit(paths)
            event.acceptProposedAction()
            return
        super().dropEvent(event)


class _LargePortraitBanner(QFrame):
    """Enlarged vertical portrait cover panel on the Installed Game Detail page."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("detailHeroCard")
        self.setFixedWidth(316)
        self.setMinimumHeight(210)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self._pixmap: QPixmap | None = None
        self._placeholder_text = ""

    def _sync_width(self) -> None:
        # 1px QFrame border + 12px visual inset on each side = 26px total overhead
        avail_h = max(210, self.height() - 26)
        ratio = 0.72
        if self._pixmap is not None and not self._pixmap.isNull() and self._pixmap.height() > 0:
            ratio = max(0.55, min(1.0, self._pixmap.width() / self._pixmap.height()))
        win = self.window()
        win_w = win.width() if win is not None and win.width() > 400 else 1200
        max_w = max(240, int((win_w - 36) * 0.44))
        target_w = int(round(avail_h * ratio)) + 26
        final_w = max(220, min(target_w, max_w, 580))
        if abs(self.width() - final_w) >= 2 or self.minimumWidth() != final_w:
            self.setFixedWidth(final_w)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_width()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self, self._sync_width)

    def set_image_path(self, path_str: str, placeholder: str = "") -> None:
        self._placeholder_text = placeholder
        if path_str and Path(path_str).is_file():
            img = QImage(path_str)
            if not img.isNull():
                self._pixmap = QPixmap.fromImage(img)
                self._sync_width()
                self.update()
                return
        self._pixmap = None
        self._sync_width()
        self.update()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHints(
            QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform
        )
        # 1px QFrame border + 12px equal inner padding on all four sides
        avail = QRectF(self.rect().adjusted(13, 13, -13, -13))
        _paint_rounded_cover(
            painter,
            avail,
            self._pixmap,
            self._placeholder_text or tr("lib_detail_cover_loading"),
            max(1.0, float(self.devicePixelRatioF())),
        )
        painter.end()


def _format_title_match_label(match: TitleMatch) -> str:
    extras: list[str] = []
    if match.romanized and match.romanized.lower() != match.official_title.lower():
        extras.append(match.romanized)
    if match.released:
        extras.append(match.released)
    return f"{match.official_title}  ({' / '.join(extras)})" if extras else match.official_title


def resolve_save_parent_dir(current_save_text: str, orig_name: str, manually_edited: bool) -> Path:
    """Return the parent directory whose child folder should be updated to the chosen game name."""
    default_root = default_prefixes_dir()
    text = current_save_text.strip()
    if not text or not manually_edited:
        return default_root
    cur = Path(text).expanduser()
    if cur == default_root:
        return default_root
    orig_keys = {
        k.lower()
        for k in (orig_name.strip(), slugify_game_name(orig_name), safe_folder_name(orig_name))
        if k
    }
    if cur.name.lower() in orig_keys:
        return cur.parent
    return cur


class TitleSelectDialog(QDialog):
    """Pre-install dialog letting the user confirm or look up the official game title online."""

    def __init__(
        self,
        current_name: str,
        parent_dir: Path,
        *,
        confirm_label: str | None = None,
        on_detach_worker: Callable[[QThread], None] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("prelookup_title"))
        self.setMinimumSize(640, 320)
        self.resize(700, 340)
        self._parent_dir = parent_dir
        self._current_name = current_name
        self._on_detach_worker = on_detach_worker
        self._lookup_worker: _TitleLookupWorker | None = None
        self._prewarm_workers: list[_DescriptionLocalizeWorker] = []
        self._prewarmed_keys: set[tuple[str, str]] = set()
        self._matches: list[TitleMatch] = []
        self.chosen_name = current_name
        self.chosen_match: TitleMatch | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        self.lbl_prompt = QLabel(tr("prelookup_manual_prompt"))
        self.lbl_prompt.setWordWrap(True)
        layout.addWidget(self.lbl_prompt)

        self.list_widget = QListWidget()
        self.list_widget.setSpacing(6)
        self.list_widget.currentItemChanged.connect(self._on_item_changed)
        self.list_widget.itemDoubleClicked.connect(lambda _it: self._on_accept())
        self.list_widget.setVisible(False)
        layout.addWidget(self.list_widget, 1)

        form_row = QHBoxLayout()
        form_row.setContentsMargins(0, 0, 0, 0)
        form_row.setSpacing(12)
        form_row.addWidget(QLabel(tr("prelookup_lbl_name")))
        self.edit_chosen = QLineEdit(current_name)
        self.edit_chosen.textChanged.connect(self._update_preview)
        self.btn_lookup_text = QPushButton(tr("btn_lookup_title"))
        self.btn_lookup_text.clicked.connect(self._lookup_current_name)
        form_row.addWidget(self.edit_chosen, 1)
        form_row.addWidget(self.btn_lookup_text)
        layout.addLayout(form_row)

        self.lbl_lookup_status = QLabel("")
        self.lbl_lookup_status.setWordWrap(True)
        self.lbl_lookup_status.setObjectName("mutedHint")
        self.lbl_lookup_status.setVisible(False)
        layout.addWidget(self.lbl_lookup_status)

        self.lbl_preview = QLabel("")
        self.lbl_preview.setWordWrap(True)
        self.lbl_preview.setObjectName("mutedHint")
        layout.addWidget(self.lbl_preview)

        self._update_preview(current_name)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok_btn.setText(confirm_label or tr("prelookup_ok"))
        ok_btn.setObjectName("primaryButton")
        ok_btn.setFixedHeight(36)
        cancel_btn = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        cancel_btn.setText(tr("btn_cancel"))
        cancel_btn.setFixedHeight(36)
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _populate_matches(self, matches: list[TitleMatch]) -> None:
        self._matches = list(matches)
        self.list_widget.blockSignals(True)
        self.list_widget.clear()
        seen_lower: set[str] = set()
        cur_text = self.edit_chosen.text().strip() or self._current_name
        for m in matches:
            item = QListWidgetItem(_format_title_match_label(m))
            item.setData(Qt.ItemDataRole.UserRole, m.official_title)
            item.setData(Qt.ItemDataRole.UserRole + 1, m)
            self.list_widget.addItem(item)
            seen_lower.add(m.official_title.strip().lower())
        keep_row = self.list_widget.count()
        if cur_text.lower() not in seen_lower:
            keep_item = QListWidgetItem(tr("prelookup_keep", name=cur_text))
            keep_item.setData(Qt.ItemDataRole.UserRole, cur_text)
            keep_item.setData(Qt.ItemDataRole.UserRole + 1, None)
            self.list_widget.addItem(keep_item)
        else:
            keep_row = 0

        default_row = 0 if matches[0].score >= 0.60 else keep_row
        self.list_widget.setCurrentRow(default_row)
        self.list_widget.blockSignals(False)
        self.list_widget.setVisible(True)
        if self.height() < 380:
            self.resize(self.width(), 420)
        item0 = self.list_widget.item(default_row)
        picked = item0.data(Qt.ItemDataRole.UserRole) if item0 is not None else None
        if picked:
            self.edit_chosen.setText(str(picked))
        self.chosen_match = item0.data(Qt.ItemDataRole.UserRole + 1) if item0 is not None else None
        self._prewarm_match_description(self.chosen_match)

    def _prewarm_match_description(self, match: TitleMatch | None) -> None:
        if match is None or not match.description:
            return
        cur_lang = get_language()
        if cur_lang == "en" or match.description_for(cur_lang, strict=True):
            return
        cached = get_cached_description(match.description, cur_lang)
        if cached:
            match.descriptions[cur_lang] = cached
            return
        key = (match.vndb_id or match.official_title, cur_lang)
        if key in self._prewarmed_keys:
            return
        self._prewarmed_keys.add(key)
        w = _DescriptionLocalizeWorker(
            match.description,
            cur_lang,
            title=match.official_title,
            token=0,
            target_id=key[0],
        )

        def _store(_tok: int, _tid: str, lang: str, text: str, m: TitleMatch = match) -> None:
            if text and text_matches_language(text, lang):
                m.descriptions[lang] = text

        w.localized.connect(_store)
        self._prewarm_workers.append(w)
        w.finished.connect(lambda worker=w: self._prewarm_workers.remove(worker) if worker in self._prewarm_workers else None)
        w.start()

    def _detach_lookup_worker(self) -> None:
        w = self._lookup_worker
        self._lookup_worker = None
        _detach_title_lookup_worker(w, self._on_detach_worker)

    def _run_lookup(self, queries: list[str]) -> None:
        if not queries:
            self.lbl_lookup_status.setText(tr("lookup_empty"))
            self.lbl_lookup_status.setVisible(True)
            return
        self._detach_lookup_worker()
        self.btn_lookup_text.setEnabled(False)
        self.lbl_lookup_status.setText(tr("lookup_searching", query=queries[0]))
        self.lbl_lookup_status.setVisible(True)
        w = _TitleLookupWorker(queries)
        w.found.connect(self._on_lookup_found)
        w.failed.connect(self._on_lookup_failed)
        self._lookup_worker = w
        w.start()

    def _lookup_current_name(self) -> None:
        typed = self.edit_chosen.text().strip()
        if not typed:
            self.lbl_lookup_status.setText(tr("lookup_empty"))
            self.lbl_lookup_status.setVisible(True)
            return
        self._run_lookup([typed])

    def _on_lookup_found(self, matches: list[TitleMatch], _used_query: str) -> None:
        self.btn_lookup_text.setEnabled(True)
        if not matches:
            self.lbl_lookup_status.setText(tr("lookup_not_found"))
            self.lbl_lookup_status.setVisible(True)
            return
        self._populate_matches(matches)
        src = format_match_sources(matches[0].source)
        self.lbl_lookup_status.setText(tr("lookup_found", title=matches[0].official_title, source=src))
        self.lbl_lookup_status.setVisible(True)

    def _on_lookup_failed(self, err: str) -> None:
        self.btn_lookup_text.setEnabled(True)
        self.lbl_lookup_status.setText(tr("lookup_failed", err=err[:120]))
        self.lbl_lookup_status.setVisible(True)

    def _on_item_changed(self, current: QListWidgetItem | None, _prev: QListWidgetItem | None) -> None:
        if current is not None:
            val = current.data(Qt.ItemDataRole.UserRole)
            if val:
                self.edit_chosen.setText(str(val))
            self.chosen_match = current.data(Qt.ItemDataRole.UserRole + 1)
            self._prewarm_match_description(self.chosen_match)

    def _update_preview(self, text: str) -> None:
        name = text.strip() or self._current_name
        preview_dir = self._parent_dir / safe_folder_name(name)
        self.lbl_preview.setText(tr("prelookup_dir_preview", path=preview_dir))

    def _on_accept(self) -> None:
        self.chosen_name = self.edit_chosen.text().strip() or self._current_name
        cur_item = self.list_widget.currentItem()
        matched: TitleMatch | None = (
            cur_item.data(Qt.ItemDataRole.UserRole + 1) if cur_item is not None else None
        )
        if matched is None or matched.official_title.strip().lower() != self.chosen_name.lower():
            matched = next(
                (m for m in self._matches if m.official_title.strip().lower() == self.chosen_name.lower()),
                None,
            )
        self.chosen_match = matched
        self.accept()

    def done(self, result: int) -> None:
        self._detach_lookup_worker()
        for w in list(self._prewarm_workers):
            try:
                w.localized.disconnect()
                w.finished.disconnect()
            except (TypeError, RuntimeError):
                pass
            stop_qthread_gracefully(w)
            if _is_worker_running(w):
                if self._on_detach_worker is not None:
                    self._on_detach_worker(w)
                else:
                    detach_qthread(w)
            else:
                try:
                    w.deleteLater()
                except RuntimeError:
                    pass
        self._prewarm_workers.clear()
        super().done(result)


class FinalizeWorker(QThread):
    completed = Signal(object, bool)  # (ManagedGame, restarted_steam)
    failed = Signal(str)

    def __init__(
        self,
        session: InstallSession,
        exe_path: Path,
        add_to_steam: bool,
        steam_uid: str | None,
        *,
        restart_steam: bool = False,
        steam_app_name: str | None = None,
        title_match: TitleMatch | None = None,
        cover_portrait_path: Path | None = None,
    ) -> None:
        super().__init__()
        self.session = session
        self.exe_path = exe_path
        self.add_to_steam = add_to_steam
        self.steam_uid = steam_uid
        self.restart_steam = restart_steam
        self.steam_app_name = steam_app_name
        self.title_match = title_match
        self.cover_portrait_path = cover_portrait_path

    def run(self) -> None:
        try:
            record = self.session.finalize_steam_and_library(
                self.exe_path,
                add_to_steam=self.add_to_steam,
                steam_user_id=self.steam_uid,
                steam_app_name=self.steam_app_name,
                restart_steam=self.restart_steam,
                title_match=self.title_match,
                cover_portrait_path=self.cover_portrait_path,
            )
            self.completed.emit(record, bool(self.restart_steam))
        except Exception as exc:
            self.failed.emit(str(exc))


def _apply_two_line_item_sizing(list_widget: QListWidget) -> None:
    """Give two-line QListWidget items uniform 12px gaps (6px list padding + 6px item spacing)."""
    list_widget.setSpacing(6)
    fm = list_widget.fontMetrics()
    item_h = max(60, fm.lineSpacing() * 2 + 28)
    for idx in range(list_widget.count()):
        item = list_widget.item(idx)
        if item is not None:
            item.setSizeHint(QSize(0, item_h))


class _SteamArtworkWorker(QThread):
    log_line = Signal(str)
    completed = Signal(object, str, str)  # SteamArtworkUpdateResult, game_id, game_name

    def __init__(
        self,
        game: ManagedGame,
        *,
        new_exe_path: Path | None = None,
        launch_locale: str | None = None,
        lang: str | None = None,
        restart_steam: bool = True,
    ) -> None:
        super().__init__()
        self.game = game
        self.new_exe_path = new_exe_path
        self.launch_locale = launch_locale
        self.lang = (lang or get_language() or "zh").strip().lower()
        self.restart_steam = restart_steam

    def run(self) -> None:
        try:
            res = update_managed_game_steam_artwork(
                self.game,
                new_exe_path=self.new_exe_path,
                launch_locale=self.launch_locale,
                lang=self.lang,
                restart_steam=self.restart_steam,
                log=self.log_line.emit,
            )
            if (
                not res.error
                and not self.restart_steam
                and res.appid is not None
                and self.new_exe_path is not None
                and res.exe_updated
            ):
                steam_cef_set_shortcut_exe(res.appid, self.new_exe_path)
        except Exception as exc:
            res = SteamArtworkUpdateResult(appid=self.game.steam_appid, error=str(exc))
        self.completed.emit(res, self.game.game_id, self.game.name)


class SteamSettingsDialog(QDialog):
    """Dialog to choose a game's target `.exe` before updating its Steam shortcut and artwork."""

    def __init__(
        self,
        game: ManagedGame,
        candidates: list[ExecutableCandidate],
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("steam_cfg_title"))
        self.setMinimumSize(760, 440)
        self.resize(820, 500)
        self.selected_exe: Path | None = None
        self._start_dir = (
            Path(game.game_dir)
            if game.game_dir and Path(game.game_dir).is_dir()
            else (Path(game.exe_path).parent if game.exe_path else Path.home())
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        prompt = QLabel(tr("steam_cfg_prompt", name=game.name))
        prompt.setWordWrap(True)
        layout.addWidget(prompt)

        self.list_widget = QListWidget()
        tag_map = {
            "current": tr("steam_cfg_tag_current"),
            "proton_dir": tr("steam_cfg_tag_proton"),
        }
        for cand in candidates:
            tag = tag_map.get(cand.source, tr("steam_cfg_tag_game_dir"))
            item = QListWidgetItem(f"[{tag}] {cand.display_name}\n   {cand.exe_path}")
            item.setData(Qt.ItemDataRole.UserRole, cand.exe_path)
            self.list_widget.addItem(item)
        _apply_two_line_item_sizing(self.list_widget)
        self.list_widget.currentItemChanged.connect(self._on_item_changed)
        self.list_widget.itemClicked.connect(lambda item: self._on_item_changed(item, None))
        self.list_widget.itemDoubleClicked.connect(lambda _item: self._on_accept())
        layout.addWidget(self.list_widget, 1)

        path_row = QHBoxLayout()
        path_row.setContentsMargins(0, 0, 0, 0)
        path_row.setSpacing(12)
        lbl_exe = QLabel(tr("picker_exe_label"))
        self.exe_edit = QLineEdit()
        self.exe_edit.setFixedHeight(36)
        self.exe_edit.setPlaceholderText(tr("picker_manual_ph"))
        btn_browse = QPushButton(tr("picker_browse"))
        btn_browse.setFixedWidth(132)
        btn_browse.setFixedHeight(36)
        btn_browse.clicked.connect(self._browse_exe)
        path_row.addWidget(lbl_exe)
        path_row.addWidget(self.exe_edit, 1)
        path_row.addWidget(btn_browse)
        layout.addLayout(path_row)

        if self.list_widget.count() > 0:
            self.list_widget.setCurrentRow(0)
        elif game.exe_path:
            self.exe_edit.setText(game.exe_path)

        bottom_row = QHBoxLayout()
        bottom_row.setContentsMargins(0, 0, 0, 0)
        bottom_row.setSpacing(12)

        ok_btn = QPushButton(tr("steam_cfg_ok"), self)
        ok_btn.setObjectName("primaryButton")
        ok_btn.setFixedHeight(36)
        ok_btn.clicked.connect(self._on_accept)

        cancel_btn = QPushButton(tr("btn_cancel"), self)
        cancel_btn.setFixedHeight(36)
        cancel_btn.clicked.connect(self.reject)

        bottom_row.addStretch(1)
        bottom_row.addWidget(ok_btn)
        bottom_row.addWidget(cancel_btn)
        layout.addLayout(bottom_row)

    def _on_item_changed(self, current: QListWidgetItem | None, _previous: QListWidgetItem | None) -> None:
        if current is None:
            return
        exe_p = current.data(Qt.ItemDataRole.UserRole)
        if exe_p is not None:
            self.exe_edit.setText(str(exe_p))

    def _browse_exe(self) -> None:
        start = str(self._start_dir) if self._start_dir.is_dir() else str(default_downloads_dir())
        picked = open_file_dialog(
            self, tr("picker_browse_title"), start, tr("picker_browse_filter")
        )
        if not picked:
            return
        self.exe_edit.setText(picked)
        picked_res = safe_resolve(Path(picked))
        matched_row = -1
        for row in range(self.list_widget.count()):
            item = self.list_widget.item(row)
            item_p = item.data(Qt.ItemDataRole.UserRole)
            if isinstance(item_p, Path) and safe_resolve(item_p) == picked_res:
                matched_row = row
                break
        self.list_widget.blockSignals(True)
        if matched_row >= 0:
            self.list_widget.setCurrentRow(matched_row)
        else:
            self.list_widget.clearSelection()
            self.list_widget.setCurrentRow(-1)
        self.list_widget.blockSignals(False)

    def _on_accept(self) -> None:
        raw = self.exe_edit.text().strip()
        if not raw:
            QMessageBox.warning(self, tr("picker_none_title"), tr("picker_none_msg"))
            return
        p = Path(raw).expanduser()
        if not p.is_file():
            QMessageBox.warning(self, tr("dlg_invalid_path_title"), tr("dlg_invalid_exe_path"))
            return
        self.selected_exe = safe_resolve(p)
        self.accept()


class LaunchOptionsDialog(QDialog):
    """Unified Launch Settings dialog: global launch mode, UTF-8 locale, Steam launch options, and components."""

    def __init__(
        self,
        game: ManagedGame,
        *,
        initial_launch_mode: str = LAUNCH_MODE_STEAM,
        initial_locale: str = "",
        on_open_winetricks: Callable[[QDialog], None] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._game = game
        self._on_open_winetricks = on_open_winetricks
        disp_name = game.title_for(get_language())
        self.setWindowTitle(tr("lo_title", name=disp_name))
        self.setMinimumWidth(620)
        self.selected_launch_mode: str = (
            LAUNCH_MODE_LOCAL if initial_launch_mode == LAUNCH_MODE_LOCAL else LAUNCH_MODE_STEAM
        )
        self.selected_locale: str = (initial_locale or "").strip()
        self.selected_wined3d: str = normalize_wined3d_mode(game.cunny_wined3d)
        self.selected_custom: str = (game.custom_launch_options or "").strip()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        # 1. Global Launch Mode (dropdown matching Launch Options style)
        mode_box = QGroupBox(tr("launch_settings_title"))
        mode_vbox = QVBoxLayout(mode_box)
        mode_vbox.setContentsMargins(0, 0, 0, 0)
        mode_vbox.setSpacing(12)

        lbl_mode_desc = QLabel(tr("launch_settings_desc"))
        lbl_mode_desc.setWordWrap(True)
        lbl_mode_desc.setObjectName("mutedHint")
        mode_vbox.addWidget(lbl_mode_desc)

        mode_grid = QGridLayout()
        mode_grid.setContentsMargins(0, 0, 0, 0)
        mode_grid.setHorizontalSpacing(12)
        mode_grid.setVerticalSpacing(12)
        mode_grid.setColumnStretch(0, 0)
        mode_grid.setColumnStretch(1, 1)

        lbl_mode_key = make_form_key_label(tr("lo_row_launch_mode"))
        mode_grid.addWidget(lbl_mode_key, 0, 0)
        self.combo_launch_mode = CleanComboBox()
        self.combo_launch_mode.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.combo_launch_mode.addItem(tr("launch_mode_steam"), LAUNCH_MODE_STEAM)
        self.combo_launch_mode.addItem(tr("launch_mode_local"), LAUNCH_MODE_LOCAL)
        m_idx = self.combo_launch_mode.findData(self.selected_launch_mode)
        if m_idx >= 0:
            self.combo_launch_mode.setCurrentIndex(m_idx)
        mode_grid.addWidget(self.combo_launch_mode, 0, 1)
        mode_vbox.addLayout(mode_grid)
        layout.addWidget(mode_box)

        # 2. Steam Launch Options (UTF-8 Locale + WineD3D + custom args + effective command preview)
        cmd_box = QGroupBox(tr("btn_lib_launch_options"))
        grid = QGridLayout(cmd_box)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(12)
        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 1)

        lbl_locale_key = make_form_key_label(tr("lo_row_locale"))
        grid.addWidget(lbl_locale_key, 0, 0)
        self.combo_locale = CleanComboBox()
        self.combo_locale.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.combo_locale.addItem(tr("lo_locale_none"), "")
        self.combo_locale.addItem(tr("steam_cfg_locale_jp"), "ja_JP.UTF-8")
        self.combo_locale.addItem(tr("steam_cfg_locale_cn"), "zh_CN.UTF-8")
        self.combo_locale.addItem(tr("steam_cfg_locale_en"), "en_US.UTF-8")
        loc_idx = self.combo_locale.findData(self.selected_locale)
        self.combo_locale.setCurrentIndex(loc_idx if loc_idx >= 0 else 0)
        self.combo_locale.currentIndexChanged.connect(self._refresh_preview)
        grid.addWidget(self.combo_locale, 0, 1)

        lbl_wined3d_key = make_form_key_label(tr("gc_row_wined3d"))
        grid.addWidget(lbl_wined3d_key, 1, 0)
        self.combo_wined3d = CleanComboBox()
        self.combo_wined3d.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.combo_wined3d.addItem(tr("gc_wined3d_auto"), WINED3D_AUTO)
        self.combo_wined3d.addItem(tr("gc_wined3d_on"), WINED3D_ON)
        self.combo_wined3d.addItem(tr("gc_wined3d_off"), WINED3D_OFF)
        w_idx = self.combo_wined3d.findData(self.selected_wined3d)
        if w_idx >= 0:
            self.combo_wined3d.setCurrentIndex(w_idx)
        self.combo_wined3d.currentIndexChanged.connect(self._refresh_preview)
        grid.addWidget(self.combo_wined3d, 1, 1)

        lbl_custom_key = make_form_key_label(tr("lo_row_custom"))
        grid.addWidget(lbl_custom_key, 2, 0)
        self.edit_custom = QLineEdit(self.selected_custom)
        self.edit_custom.setFixedHeight(36)
        self.edit_custom.setPlaceholderText(tr("lo_custom_ph"))
        self.edit_custom.textChanged.connect(self._refresh_preview)
        grid.addWidget(self.edit_custom, 2, 1)

        lbl_preview_key = make_form_key_label(tr("lo_row_preview"), align_top=True)
        grid.addWidget(lbl_preview_key, 3, 0)
        self.lbl_preview = QLabel()
        self.lbl_preview.setTextFormat(Qt.TextFormat.PlainText)
        self.lbl_preview.setWordWrap(True)
        self.lbl_preview.setStyleSheet("color: #57606a; font-weight: 700; background-color: transparent;")
        grid.addWidget(self.lbl_preview, 3, 1)

        # Keep form key column perfectly aligned across both Launch Settings and Launch Options boxes.
        key_col_w = max(
            lbl.sizeHint().width()
            for lbl in (lbl_mode_key, lbl_locale_key, lbl_wined3d_key, lbl_custom_key, lbl_preview_key)
        )
        mode_grid.setColumnMinimumWidth(0, key_col_w)
        grid.setColumnMinimumWidth(0, key_col_w)

        layout.addWidget(cmd_box)

        hint = QLabel(tr("lo_hint"))
        hint.setWordWrap(True)
        hint.setObjectName("mutedHint")
        layout.addWidget(hint)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(12)
        self.btn_winetricks = QPushButton(tr("btn_lib_wt"), self)
        self.btn_winetricks.setFixedHeight(36)
        self.btn_winetricks.clicked.connect(self._open_winetricks)
        btn_save = QPushButton(tr("gs_btn_save"), self)
        btn_save.setObjectName("primaryButton")
        btn_save.setFixedHeight(36)
        btn_save.clicked.connect(self._on_save)
        btn_cancel = QPushButton(tr("btn_cancel"), self)
        btn_cancel.setFixedHeight(36)
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(self.btn_winetricks)
        btn_row.addStretch(1)
        btn_row.addWidget(btn_save)
        btn_row.addWidget(btn_cancel)
        layout.addLayout(btn_row)

        self._refresh_preview()
        self.adjustSize()

    def _open_winetricks(self) -> None:
        if self._on_open_winetricks is not None:
            self._on_open_winetricks(self)

    def _current_locale(self) -> str:
        return str(self.combo_locale.currentData() or "").strip()

    def _refresh_preview(self) -> None:
        preview = compose_game_launch_options(
            "",
            launch_locale=self._current_locale(),
            wined3d_mode=str(self.combo_wined3d.currentData() or WINED3D_AUTO),
            custom_launch_options=self.edit_custom.text().strip(),
        )
        self.lbl_preview.setText(preview or "%command%")

    def _on_save(self) -> None:
        self.selected_launch_mode = (
            LAUNCH_MODE_LOCAL
            if str(self.combo_launch_mode.currentData() or "") == LAUNCH_MODE_LOCAL
            else LAUNCH_MODE_STEAM
        )
        self.selected_locale = self._current_locale()
        self.selected_wined3d = normalize_wined3d_mode(
            str(self.combo_wined3d.currentData() or WINED3D_AUTO)
        )
        self.selected_custom = self.edit_custom.text().strip()
        self.accept()


class CoverSourceDialog(QDialog):
    """Per-game cover source selector allowing override of the default VNDB cover source."""

    def __init__(self, game: ManagedGame, parent=None) -> None:
        super().__init__(parent)
        cur_lang = get_language()
        self.setWindowTitle(tr("cover_src_title", name=game.title_for(cur_lang)))
        self.setMinimumWidth(420)
        self.chosen_source: str = normalize_cover_source(game.cover_source)
        self.chosen_label: str = ""

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        lbl = make_form_key_label(tr("cover_src_label"))
        self.combo_source = CleanComboBox()
        self.combo_source.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        entries = (
            (COVER_SOURCE_VNDB, tr("env_meta_source_vndb")),
            (COVER_SOURCE_YMGAL, tr("env_meta_source_ymgal")),
        )
        sel_idx = 0
        for idx, (code, label) in enumerate(entries):
            self.combo_source.addItem(label, code)
            if code == self.chosen_source:
                sel_idx = idx
        self.combo_source.setCurrentIndex(sel_idx)
        row.addWidget(lbl, 0)
        row.addWidget(self.combo_source, 1)
        layout.addLayout(row)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(12)
        btn_row.addStretch(1)
        btn_ok = QPushButton(tr("gs_btn_save"))
        btn_ok.setObjectName("primaryButton")
        btn_ok.setFixedHeight(34)
        btn_ok.clicked.connect(self._on_save)
        btn_cancel = QPushButton(tr("btn_cancel"))
        btn_cancel.setFixedHeight(34)
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(btn_ok)
        btn_row.addWidget(btn_cancel)
        layout.addLayout(btn_row)

        self.adjustSize()
        self.resize(max(self.width(), 440), self.sizeHint().height())

    def _on_save(self) -> None:
        self.chosen_source = normalize_cover_source(str(self.combo_source.currentData() or ""))
        self.chosen_label = self.combo_source.currentText()
        self.accept()


class _GameCoverSourceWorker(QThread):
    """Fetch a single game's portrait cover strictly from the user-selected cover source."""

    cover_fetched = Signal(str, str)  # (game_id, cached_cover_path_or_empty)

    def __init__(self, game: ManagedGame, source: str, *, lang: str) -> None:
        super().__init__()
        self.game = game
        self.source = normalize_cover_source(source)
        self.lang = (lang or "zh").strip().lower()
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        if self._stop:
            return
        queries: list[str] = []
        for cand in (
            (self.game.titles.get("ja") or "").strip(),
            self.game.name.strip() if self.game.name else "",
            self.game.title_for(self.lang).strip(),
            (self.game.titles.get("en") or "").strip(),
            Path(self.game.game_dir).name.strip() if self.game.game_dir else "",
        ):
            if cand and cand not in queries:
                queries.append(cand)

        matches: list[TitleMatch] = []
        if (
            self.source == COVER_SOURCE_VNDB
            and self.game.is_native_steam_game
            and self.game.steam_appid is not None
        ):
            try:
                matches = query_vndb_by_steam_appid(
                    self.game.steam_appid, lang=self.lang, timeout=6.0
                )
            except Exception:
                matches = []

        if not matches and not self._stop:
            query_fn = {
                COVER_SOURCE_YMGAL: query_ymgal_titles,
                COVER_SOURCE_VNDB: query_vndb_titles,
            }.get(self.source, query_vndb_titles)
            for q in queries[:3]:
                if self._stop:
                    return
                try:
                    found = query_fn(q, lang=self.lang, limit=6, timeout=6.0)
                except Exception:
                    found = []
                if found and found[0].ordered_cover_urls():
                    matches = found
                    break
                if found and not matches:
                    matches = found

        cover_path = ""
        if matches and not self._stop:
            urls = matches[0].ordered_cover_urls()
            if urls:
                cached = ensure_portrait_cover_cached(
                    urls, timeout=8.0, is_cancelled=lambda: self._stop
                )
                if cached is not None:
                    cover_path = str(cached)
        if not self._stop:
            self.cover_fetched.emit(self.game.game_id, cover_path)


class _DeleteGameWorker(QThread):
    log_line = Signal(str)
    completed = Signal(object, str)  # (DeleteGameResult, game_id)

    def __init__(self, library: GameLibrary, game: ManagedGame, *, restart_steam: bool = True) -> None:
        super().__init__()
        self.library = library
        self.game = game
        self.restart_steam = restart_steam

    def run(self) -> None:
        res = delete_managed_game(
            self.library,
            self.game,
            restart_steam=self.restart_steam,
            log=self.log_line.emit,
        )
        self.completed.emit(res, self.game.game_id)


class ExecutablePickerDialog(QDialog):
    """Post-install or import dialog to pick the main executable and Steam display name."""

    def __init__(
        self,
        game_name: str,
        dest_dir: Path,
        candidates: list[ExecutableCandidate],
        drive_c: Path,
        reg_count: int,
        steam_users: list[str],
        steam_running: bool,
        *,
        volume_label: str = "",
        on_detach_worker: Callable[[QThread], None] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("picker_title"))
        self.setMinimumSize(680, 500)
        self.resize(780, 560)
        self.selected_exe: Path | None = None
        self.steam_app_name: str = game_name
        self.chosen_match: TitleMatch | None = None
        self._initial_game_name = game_name
        self._volume_label = volume_label
        self._candidates = candidates
        self._on_detach_worker = on_detach_worker
        self._lookup_worker: _TitleLookupWorker | None = None
        self.drive_c = drive_c

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        prompt = QLabel(tr("picker_prompt", name=game_name, dest=dest_dir))
        prompt.setWordWrap(True)
        layout.addWidget(prompt)

        if reg_count > 0:
            note = QLabel(tr("picker_reg_backup", count=reg_count))
            note.setWordWrap(True)
            note.setObjectName("successHint")
            layout.addWidget(note)

        self.list_widget = QListWidget()
        for cand in candidates:
            tag = tr("picker_tag_shortcut") if cand.source == "shortcut" else tr("picker_tag_new_exe")
            item = QListWidgetItem(f"[{tag}] {cand.display_name}\n   {cand.exe_path}")
            item.setData(Qt.ItemDataRole.UserRole, cand.exe_path)
            self.list_widget.addItem(item)
        _apply_two_line_item_sizing(self.list_widget)
        if self.list_widget.count() > 0:
            self.list_widget.setCurrentRow(0)
        self.list_widget.itemDoubleClicked.connect(lambda _item: self._on_accept())
        layout.addWidget(self.list_widget, 1)

        fields_grid = QGridLayout()
        fields_grid.setContentsMargins(0, 0, 0, 0)
        fields_grid.setHorizontalSpacing(12)
        fields_grid.setVerticalSpacing(12)
        fields_grid.setColumnStretch(1, 1)

        lbl_exe = QLabel(tr("picker_exe_label"))
        lbl_exe.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.manual_edit = QLineEdit()
        self.manual_edit.setPlaceholderText(tr("picker_manual_ph"))
        btn_browse = QPushButton(tr("picker_browse"))
        btn_browse.setFixedWidth(132)
        btn_browse.clicked.connect(self._browse_exe)
        fields_grid.addWidget(lbl_exe, 0, 0)
        fields_grid.addWidget(self.manual_edit, 0, 1)
        fields_grid.addWidget(btn_browse, 0, 2)

        # Steam display name with on-demand online official title lookup (VNDB)
        lbl_steam_name = QLabel(tr("picker_steam_name"))
        lbl_steam_name.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.edit_steam_name = QLineEdit(game_name)
        self.btn_lookup_name = QPushButton(tr("btn_lookup_title"))
        self.btn_lookup_name.setFixedWidth(132)
        self.btn_lookup_name.clicked.connect(self._start_title_lookup)
        fields_grid.addWidget(lbl_steam_name, 1, 0)
        fields_grid.addWidget(self.edit_steam_name, 1, 1)
        fields_grid.addWidget(self.btn_lookup_name, 1, 2)

        lbl_uid = QLabel(tr("picker_steam_uid"))
        lbl_uid.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.combo_uid = CleanComboBox()
        self.combo_uid.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        for uid in steam_users:
            self.combo_uid.addItem(uid)
        if not steam_users:
            self.combo_uid.addItem(tr("picker_no_uid"))
            self.combo_uid.setEnabled(False)
        fields_grid.addWidget(lbl_uid, 2, 0)
        fields_grid.addWidget(self.combo_uid, 2, 1)
        layout.addLayout(fields_grid)

        self.lbl_lookup_status = QLabel("")
        self.lbl_lookup_status.setWordWrap(True)
        self.lbl_lookup_status.setObjectName("mutedHint")
        self.lbl_lookup_status.setVisible(False)
        layout.addWidget(self.lbl_lookup_status)

        if steam_running and steam_users:
            warn = QLabel(tr("picker_steam_running_note"))
            warn.setWordWrap(True)
            warn.setObjectName("warnHint")
            layout.addWidget(warn)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok_btn.setText(tr("picker_ok"))
        ok_btn.setObjectName("primaryButton")
        ok_btn.setFixedHeight(36)
        cancel_btn = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        cancel_btn.setText(tr("picker_cancel"))
        cancel_btn.setFixedHeight(36)
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _current_queries(self) -> list[str]:
        shortcut_name = ""
        exe_path: Path | None = None
        install_dir_name = ""

        row = self.list_widget.currentRow()
        if 0 <= row < len(self._candidates):
            cand = self._candidates[row]
            exe_path = cand.exe_path
            if cand.source == "shortcut":
                shortcut_name = cand.display_name
            install_dir_name = cand.exe_path.parent.name
        manual = self.manual_edit.text().strip()
        if manual:
            manual_p = Path(manual).expanduser()
            if manual_p.is_file():
                exe_path = manual_p
                install_dir_name = exe_path.parent.name

        queries = build_title_query_candidates(
            shortcut_name=shortcut_name,
            exe_path=exe_path,
            install_dir_name=install_dir_name,
            game_name=self._initial_game_name,
            volume_label=self._volume_label,
        )
        typed = self.edit_steam_name.text().strip()
        if typed and typed not in queries:
            queries.insert(0, typed)
        return queries

    def _detach_lookup_worker(self) -> None:
        w = self._lookup_worker
        self._lookup_worker = None
        _detach_title_lookup_worker(w, self._on_detach_worker)

    def _start_title_lookup(self) -> None:
        queries = self._current_queries()
        if not queries:
            self.lbl_lookup_status.setText(tr("lookup_empty"))
            self.lbl_lookup_status.setVisible(True)
            return
        self._detach_lookup_worker()
        self.btn_lookup_name.setEnabled(False)
        self.lbl_lookup_status.setText(tr("lookup_searching", query=queries[0]))
        self.lbl_lookup_status.setVisible(True)
        w = _TitleLookupWorker(queries)
        w.found.connect(self._on_lookup_found)
        w.failed.connect(self._on_lookup_failed)
        self._lookup_worker = w
        w.start()

    def _on_lookup_found(self, matches: list[TitleMatch], _used_query: str) -> None:
        self.btn_lookup_name.setEnabled(True)
        if not matches:
            self.lbl_lookup_status.setText(tr("lookup_not_found"))
            self.lbl_lookup_status.setVisible(True)
            return
        chosen = matches[0]
        if len(matches) > 1 and (matches[0].score < 0.96 or matches[1].score >= matches[0].score - 0.12):
            labels = [_format_title_match_label(m) for m in matches]
            picked, ok = QInputDialog.getItem(
                self, tr("lookup_pick_title"), tr("lookup_pick_msg"), labels, 0, False
            )
            if not ok:
                self.lbl_lookup_status.setVisible(False)
                return
            chosen = matches[labels.index(picked)]
        self.chosen_match = chosen
        self.edit_steam_name.setText(chosen.official_title)
        self.lbl_lookup_status.setText(
            tr("lookup_found", title=chosen.official_title, source=format_match_sources(chosen.source))
        )
        self.lbl_lookup_status.setVisible(True)

    def _on_lookup_failed(self, err: str) -> None:
        self.btn_lookup_name.setEnabled(True)
        self.lbl_lookup_status.setText(tr("lookup_failed", err=err[:120]))
        self.lbl_lookup_status.setVisible(True)

    def _browse_exe(self) -> None:
        start = str(self.drive_c) if self.drive_c.is_dir() else str(default_downloads_dir())
        path = open_file_dialog(
            self, tr("picker_browse_title"), start, tr("picker_browse_filter")
        )
        if path:
            self.manual_edit.setText(path)

    def _on_accept(self) -> None:
        self.steam_app_name = self.edit_steam_name.text().strip() or self._initial_game_name
        if (
            self.chosen_match is not None
            and self.chosen_match.official_title.strip().lower() != self.steam_app_name.lower()
        ):
            self.chosen_match = None
        manual = self.manual_edit.text().strip()
        if manual:
            p = Path(manual).expanduser()
            if not p.is_file():
                QMessageBox.warning(self, tr("dlg_invalid_path_title"), tr("dlg_invalid_exe_path"))
                return
            self.selected_exe = p
            self.accept()
            return
        item = self.list_widget.currentItem()
        if item is None:
            QMessageBox.warning(self, tr("picker_none_title"), tr("picker_none_msg"))
            return
        self.selected_exe = item.data(Qt.ItemDataRole.UserRole)
        self.accept()

    def done(self, result: int) -> None:
        self._detach_lookup_worker()
        super().done(result)


def _game_needs_metadata_refresh(game: ManagedGame, cur_lang: str) -> bool:
    needs_cover = (not _has_preserved_steam_cover(game)) and (
        not bool(game.cover_for(cur_lang, strict=True))
    )
    return (
        game.meta_version < CURRENT_META_VERSION
        or needs_cover
        or not bool(game.valid_preview_images())
        or not bool((game.titles.get(cur_lang) or "").strip())
        or not (game.released or game.description or game.developer)
        or not bool(game.description_for(cur_lang, strict=True))
    )


class _TestLaunchWorker(QThread):
    """Background worker that self-heals compatdata and launches a managed game with Proton/CuNNy."""

    status_line = Signal(str)
    launch_error = Signal(str)
    playtime_recorded = Signal(str, int, int)  # (game_id, elapsed_seconds, finished_unix_ts)

    def __init__(
        self,
        game: ManagedGame,
        proton: ProtonTool,
        *,
        effective_cunny: EffectiveCunnyConfig | None = None,
        launch_locale: str = "",
    ) -> None:
        super().__init__()
        self.game = game
        self.proton = proton
        self.effective_cunny = effective_cunny or resolve_effective_cunny_settings(
            load_game_settings(), game
        )
        self.launch_locale = (launch_locale or game.launch_locale or "").strip()
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._stop_requested = False

    def stop(self) -> None:
        with self._lock:
            self._stop_requested = True
            proc = self._proc
        if proc is None:
            return
        terminate_process_group(proc, term_timeout=1.5, kill_timeout=1.0)
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass

    def run(self) -> None:
        game = self.game
        exe = Path(game.exe_path).expanduser().resolve()
        compat = Path(game.compat_dir)
        runner = ProtonRunner(extra_bin_dirs=[data_dir() / "bin"], log=self.status_line.emit)
        pfx = resolve_wineprefix(compat)
        try:
            reg_backup, _ = find_game_reg_backups(game)
            if (game.uses_steam_compat or bool(game.game_dir)) and reg_backup is not None:
                m, t = verify_reg_imported(pfx, reg_backup)
                if not (pfx / "system.reg").is_file() or (t > 0 and m < t):
                    m2, t2 = bootstrap_and_import_steam_compat(
                        runner=runner,
                        proton=self.proton,
                        steam_compat=compat,
                        appid=game.steam_appid or 0,
                        exe_path=exe,
                        game_dir=Path(game.game_dir or exe.parent),
                        reg_backup=reg_backup,
                        old_install_rel=game.old_install_rel,
                        japanese_locale=game.japanese_locale,
                        install_jp_fonts=True,
                        log=self.status_line.emit,
                    )
                    self.status_line.emit(
                        tr("log_reg_restored", appid=game.steam_appid or 0, matched=m2, total=t2)
                    )
                    pfx = resolve_wineprefix(compat)

            if self._stop_requested:
                return

            # Self-heal any prefix previously left with non-96 DPI (e.g. from an interrupted launch).
            if (pfx / "system.reg").is_file() and read_prefix_dpi(pfx) != 96:
                with tempfile.TemporaryDirectory(prefix="galgame_manager_testdpi_") as td:
                    rst_p = write_utf16le_reg(
                        build_dpi_reg_text(96), Path(td) / "dpi_reset.reg"
                    )
                    win_rst = unix_path_to_windows_z(rst_p)
                    runner.run_sync(
                        self.proton,
                        compat,
                        ["regedit.exe", "/S", win_rst],
                        mounts=[rst_p.parent],
                        japanese_locale=game.japanese_locale,
                        appid=str(game.steam_appid or 0),
                    )
                    runner.wait_wineserver(self.proton, pfx, compat_dir=compat, timeout=6.0)

            if self._stop_requested:
                return

            cunny_cfg = self.effective_cunny
            if cunny_cfg.wined3d_mode == WINED3D_ON:
                effective_wined3d = True
            elif cunny_cfg.wined3d_mode == WINED3D_OFF:
                effective_wined3d = False
            else:
                effective_wined3d = bool(game.use_wined3d)
                if cunny_cfg.upscaling_enabled and not effective_wined3d:
                    g_dir = Path(game.game_dir) if game.game_dir else exe.parent
                    rec_wined3d, eng_name, dx_name = detect_game_wined3d_recommended(g_dir, exe)
                    if rec_wined3d:
                        effective_wined3d = True
                        self.status_line.emit(
                            f"[CuNNy] Detected {eng_name or 'legacy'} ({dx_name or 'DDraw/D3D8'}) -> PROTON_USE_WINED3D=1"
                        )

            extra_env: dict[str, str] = {}
            use_jp_locale = bool(game.japanese_locale)
            if self.launch_locale in ("zh_CN.UTF-8", "en_US.UTF-8"):
                use_jp_locale = False
                extra_env["HOST_LC_ALL"] = self.launch_locale
                extra_env["LANG"] = self.launch_locale
                extra_env["LC_ALL"] = self.launch_locale
            elif self.launch_locale == "ja_JP.UTF-8":
                use_jp_locale = True

            custom_env_toks, custom_args = parse_custom_launch_options(game.custom_launch_options)
            for tok in custom_env_toks:
                if "=" in tok:
                    k, v = tok.split("=", 1)
                    if k:
                        extra_env[k] = v

            self.status_line.emit(tr("log_test_launch", exe=exe, compat=compat))
            cmd, env = runner.build_command(
                self.proton,
                compat,
                [str(exe), *custom_args],
                japanese_locale=use_jp_locale,
                use_wined3d=effective_wined3d,
                extra_env=extra_env or None,
                appid=str(game.steam_appid or 0),
            )
            if cunny_cfg.upscaling_enabled:
                rt = ensure_cunny_runtime()
                if not rt.ready:
                    err = tr("gs_launch_missing_runtime")
                    self.status_line.emit(err)
                    self.launch_error.emit(err)
                    return
                cmd, env = wrap_command_with_cunny(cmd, env, cunny_cfg, runtime=rt)
                dims_str = (
                    f"{cunny_cfg.resolved_nested_dims[0]}x{cunny_cfg.resolved_nested_dims[1]}"
                    if cunny_cfg.resolved_nested_dims
                    else cunny_cfg.nested_res
                )
                self.status_line.emit(
                    f"[CuNNy] Fullscreen desktop upscaling ({cunny_cfg.source}): shader={cunny_cfg.shader} "
                    f"res={dims_str} fps={cunny_cfg.fps_limit or 'unlimited'}"
                )
            if game.wrapper_script and Path(game.wrapper_script).is_file():
                cmd = ["bash", game.wrapper_script, *cmd]
            started_mono = time.monotonic()
            proc = subprocess.Popen(
                cmd,
                env=env,
                cwd=str(exe.parent),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                start_new_session=True,
            )
            with self._lock:
                self._proc = proc
                should_stop = self._stop_requested
            if should_stop:
                self.stop()
                return
            if proc.stdout is not None:
                try:
                    for line in proc.stdout:
                        if self._stop_requested:
                            break
                        text = line.rstrip("\r\n")
                        if text:
                            self.status_line.emit(text)
                except (ValueError, OSError, RuntimeError):
                    if not self._stop_requested:
                        raise
                finally:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass
            rc = proc.wait()
            elapsed_secs = max(0, int(round(time.monotonic() - started_mono)))
            if elapsed_secs > 0:
                self.playtime_recorded.emit(game.game_id, elapsed_secs, int(time.time()))
            try:
                sync_proton_dir_changes_to_game_dir(game, log=self.status_line.emit)
            except Exception:
                pass
            if not self._stop_requested:
                self.status_line.emit(tr("log_test_exited", code=rc))
        except Exception as exc:
            if not self._stop_requested:
                self.status_line.emit(str(exc))
                self.launch_error.emit(str(exc))
        finally:
            with self._lock:
                self._proc = None


class _SteamPickCard(QWidget):
    """Selectable full-bleed Steam cover card with smooth hover zoom and animated sheen."""

    PAD_X = 5
    PAD_Y = 7

    class _SelectionBorder(QWidget):
        def __init__(self, parent=None) -> None:
            super().__init__(parent)
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
            self.hide()

        def paintEvent(self, _event) -> None:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            radius = _PortraitCoverArt.CORNER_RADIUS - 1.0
            sel_rect = QRectF(1.5, 1.5, max(1.0, self.width() - 3.0), max(1.0, self.height() - 3.0))
            path = QPainterPath()
            path.addRoundedRect(sel_rect, radius, radius)
            painter.setPen(QPen(QColor("#0969da"), 3.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(path)
            painter.end()

    def __init__(
        self,
        steam_game: SteamInstalledGame,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.steam_game = steam_game
        self._selected = False
        self._hover_progress = 0.0
        self._base_rect = QRect(self.PAD_X, self.PAD_Y, 160, 240)
        self._hover_rect = QRect(0, 0, 170, 254)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setStyleSheet("background: transparent; border: none;")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(f"{steam_game.name}\nAppID: {steam_game.appid}\n{steam_game.install_dir}")

        self.art = _PortraitCoverArt(steam_game.name, self)
        self.art.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        cover_path = steam_game.cover_portrait or steam_game.header_image
        if cover_path is not None and cover_path.is_file():
            self.art.set_image_path(str(cover_path))

        self._sel_border = self._SelectionBorder(self)

        self._zoom_anim = QVariantAnimation(self)
        self._zoom_anim.setDuration(180)
        self._zoom_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._zoom_anim.valueChanged.connect(self._apply_hover_progress)

    def set_card_size(self, width: int, height: int) -> None:
        self.setFixedSize(width, height)
        self._hover_rect = QRect(0, 0, width, height)
        self._base_rect = QRect(
            self.PAD_X,
            self.PAD_Y,
            max(40, width - self.PAD_X * 2),
            max(60, height - self.PAD_Y * 2),
        )
        self._apply_hover_progress(self._hover_progress)

    def _apply_hover_progress(self, value: object) -> None:
        t = max(0.0, min(1.0, float(value)))
        self._hover_progress = t
        self.art.set_hover_progress(t)
        b = self._base_rect
        h = self._hover_rect
        x = int(round(b.x() + (h.x() - b.x()) * t))
        y = int(round(b.y() + (h.y() - b.y()) * t))
        w = int(round(b.width() + (h.width() - b.width()) * t))
        hh = int(round(b.height() + (h.height() - b.height()) * t))
        self.art.setGeometry(x, y, w, hh)
        self._sel_border.setGeometry(x, y, w, hh)
        self._sel_border.raise_()

    def _animate_zoom(self, target: float) -> None:
        self._zoom_anim.stop()
        self._zoom_anim.setStartValue(self._hover_progress)
        self._zoom_anim.setEndValue(target)
        self._zoom_anim.start()

    def is_selected(self) -> bool:
        return self._selected

    def enterEvent(self, event) -> None:
        self.raise_()
        self._animate_zoom(1.0)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._animate_zoom(0.0)
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._selected = not self._selected
            self._sel_border.setVisible(self._selected)
            self._sel_border.raise_()
            event.accept()
            return
        super().mousePressEvent(event)


class AddGameDialog(QDialog):
    """Dialog scanning unimported Steam games as a full-bleed cover grid, plus local folder import."""

    def __init__(
        self,
        existing_steam_appids: set[int],
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("add_game_dlg_title"))
        self.setMinimumSize(860, 600)
        self.resize(1040, 720)
        self.browse_local: bool = False
        self.selected_steam_games: list[SteamInstalledGame] = []
        self._existing_appids = set(existing_steam_appids)
        self._steam_games: list[SteamInstalledGame] = [
            sg
            for sg in discover_installed_steam_games()
            if sg.appid not in self._existing_appids
        ]
        self._cards: list[_SteamPickCard] = []
        self._last_layout_sig: tuple[int, int] = (0, 0)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        lbl_hdr = QLabel(tr("add_game_steam_section"))
        lbl_hdr.setStyleSheet("font-size: 16px; font-weight: 700; color: #1f2328;")
        layout.addWidget(lbl_hdr)

        lbl_hint = QLabel(tr("add_game_steam_hint"))
        lbl_hint.setWordWrap(True)
        lbl_hint.setObjectName("mutedHint")
        layout.addWidget(lbl_hint)

        self.edit_search = QLineEdit()
        self.edit_search.setPlaceholderText(tr("add_game_search_ph"))
        self.edit_search.textChanged.connect(self._filter_list)
        layout.addWidget(self.edit_search)

        self._scroll_box = QFrame(self)
        self._scroll_box.setObjectName("steamPickerBox")
        self._scroll_box.setStyleSheet(
            "QFrame#steamPickerBox { background-color: #f9fafb; border: 1px solid #cbd2d9; border-radius: 8px; }"
        )
        box_layout = QVBoxLayout(self._scroll_box)
        box_layout.setContentsMargins(2, 2, 2, 2)
        box_layout.setSpacing(0)

        self._scroll = QScrollArea(self._scroll_box)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self._scroll.viewport().setStyleSheet("background: transparent;")

        self._grid_host = QWidget()
        self._grid_host.setStyleSheet("background: transparent;")
        self._grid = QGridLayout(self._grid_host)
        self._grid.setContentsMargins(12, 12, 12, 12)
        self._grid.setHorizontalSpacing(12)
        self._grid.setVerticalSpacing(12)
        self._grid.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self._scroll.setWidget(self._grid_host)
        box_layout.addWidget(self._scroll, 1)
        layout.addWidget(self._scroll_box, 1)

        self._lbl_empty = QLabel(tr("add_game_steam_empty"))
        self._lbl_empty.setObjectName("mutedHint")
        self._lbl_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._lbl_empty.setWordWrap(True)
        self._lbl_empty.setVisible(not self._steam_games)
        layout.addWidget(self._lbl_empty)
        if not self._steam_games:
            self._scroll_box.setVisible(False)

        self._populate_items()

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(10)

        self.btn_local = QPushButton(tr("add_game_btn_local"))
        self.btn_local.setFixedHeight(36)
        self.btn_local.clicked.connect(self._on_browse_local)

        self.btn_add = QPushButton(tr("add_game_btn_add_selected"))
        self.btn_add.setObjectName("primaryButton")
        self.btn_add.setFixedHeight(36)
        self.btn_add.setEnabled(bool(self._steam_games))
        self.btn_add.clicked.connect(self._on_add_selected)

        self.btn_cancel = QPushButton(tr("btn_cancel"))
        self.btn_cancel.setFixedHeight(36)
        self.btn_cancel.clicked.connect(self.reject)

        btn_row.addWidget(self.btn_local)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_add)
        btn_row.addWidget(self.btn_cancel)
        layout.addLayout(btn_row)

    def _populate_items(self) -> None:
        self._cards.clear()
        for sg in self._steam_games:
            self._cards.append(_SteamPickCard(sg, parent=self._grid_host))
        self._reflow_grid(force=True)

    def _reflow_grid(self, *, force: bool = False) -> None:
        spacing = self._grid.horizontalSpacing()
        margin = 12
        vp_w = self._scroll.viewport().width()
        if vp_w <= 100:
            vp_w = max(240, self.width() - 48)
        avail_w = max(240, vp_w - margin * 2)
        cols = 5 if avail_w >= 860 else (4 if avail_w >= 640 else 3)
        card_w = max(140, (avail_w - (cols - 1) * spacing) // cols)
        card_h = int(round(card_w * 1.5))
        sig = (cols, card_w)
        if not force and sig == self._last_layout_sig:
            return
        self._last_layout_sig = sig
        while self._grid.count():
            self._grid.takeAt(0)
        needle = self.edit_search.text().strip().lower()
        vis_idx = 0
        for card in self._cards:
            sg = card.steam_game
            matched = (not needle) or (needle in sg.name.lower()) or (needle in str(sg.appid))
            card.setVisible(matched)
            if matched:
                card.set_card_size(card_w, card_h)
                self._grid.addWidget(card, vis_idx // cols, vis_idx % cols)
                vis_idx += 1

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._reflow_grid()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self, lambda: self._reflow_grid(force=True))

    def _filter_list(self, _text: str) -> None:
        self._reflow_grid(force=True)

    def _on_browse_local(self) -> None:
        self.browse_local = True
        self.accept()

    def _on_add_selected(self) -> None:
        chosen = [c.steam_game for c in self._cards if c.is_selected()]
        if not chosen:
            QMessageBox.information(self, tr("add_game_dlg_title"), tr("add_game_none_selected"))
            return
        self.selected_steam_games = chosen
        self.accept()


class _SteamLaunchWorker(QThread):
    """Ensure LaunchOptions and Proton compat tool are wired live in Steam and launch without restarting Steam."""

    status_line = Signal(str)
    launch_error = Signal(str)
    appid_updated = Signal(str, int)  # (game_id, new_steam_appid)
    launched_steam = Signal(str, int, str)  # (game_id, steam_appid, exe_name)
    launch_failed = Signal(str)  # (game_id,)

    def __init__(
        self,
        game: ManagedGame,
        *,
        proton: ProtonTool | None = None,
        effective_cunny: EffectiveCunnyConfig | None = None,
    ) -> None:
        super().__init__()
        self.game = game
        self.proton = proton
        self.effective_cunny = effective_cunny or resolve_effective_cunny_settings(
            load_game_settings(), game
        )

    def run(self) -> None:
        game = self.game
        try:
            self.status_line.emit(tr("steam_launch_preparing", name=game.name))
            if self.effective_cunny.upscaling_enabled:
                rt = ensure_cunny_runtime()
                if not rt.ready:
                    err = tr("gs_launch_missing_runtime")
                    self.status_line.emit(err)
                    self.launch_error.emit(err)
                    self.launch_failed.emit(game.game_id)
                    return

            launcher = ensure_cunny_steam_launcher()
            appid = game.steam_appid
            wrote_vdf = False
            live_ready = False
            desired_compat = (game.proton_compat_name or "").strip()

            if game.is_native_steam_game:
                if appid is None:
                    self.launch_error.emit(tr("steam_launch_no_appid", name=game.name))
                    self.launch_failed.emit(game.game_id)
                    return
                live_ready, wrote_vdf, _lo = ensure_live_steam_game_launch_options(
                    appid,
                    is_native_steam=True,
                    launcher_path=launcher,
                    game_id=game.game_id,
                    launch_locale=game.launch_locale,
                    wined3d_mode=game.cunny_wined3d,
                    custom_launch_options=game.custom_launch_options,
                )
            else:
                shortcuts = read_steam_shortcuts()
                matched_sc = (
                    next((sc for sc in shortcuts if sc.appid == (appid & 0xFFFFFFFF)), None)
                    if appid is not None
                    else None
                )
                live_exists = (
                    steam_cef_get_launch_options(appid) is not None
                    if appid is not None
                    else False
                )
                if (matched_sc is not None or live_exists) and appid is not None:
                    live_ready, wrote_vdf, _lo = ensure_live_steam_game_launch_options(
                        appid,
                        is_native_steam=False,
                        launcher_path=launcher,
                        game_id=game.game_id,
                        launch_locale=game.launch_locale,
                        wined3d_mode=game.cunny_wined3d,
                        custom_launch_options=game.custom_launch_options,
                    )
                else:
                    exe_p = Path(game.exe_path) if game.exe_path else None
                    if self.proton is None or exe_p is None or not exe_p.is_file():
                        self.launch_error.emit(tr("steam_launch_no_appid", name=game.name))
                        self.launch_failed.emit(game.game_id)
                        return
                    compat_arg = (
                        None
                        if game.uses_steam_compat
                        else (Path(game.compat_dir) if game.compat_dir else None)
                    )
                    wrapper_arg = (
                        Path(game.wrapper_script)
                        if game.wrapper_script and Path(game.wrapper_script).is_file()
                        else None
                    )
                    base_lo = build_launch_options(
                        compat_dir=compat_arg,
                        japanese_locale=game.japanese_locale,
                        use_wined3d=game.use_wined3d,
                        wrapper_script=wrapper_arg,
                        cunny_launcher=launcher,
                        game_id=game.game_id,
                    )
                    desired_lo = compose_game_launch_options(
                        base_lo,
                        launcher_path=launcher,
                        game_id=game.game_id,
                        launch_locale=game.launch_locale,
                        wined3d_mode=game.cunny_wined3d,
                        custom_launch_options=game.custom_launch_options,
                    )
                    eff_compat = desired_compat or self.proton.compat_name
                    live_appid = steam_cef_add_shortcut(
                        game.name,
                        exe_p,
                        exe_p.parent,
                        desired_lo,
                        compat_tool=eff_compat,
                    )
                    if live_appid is not None:
                        appid = live_appid
                        live_ready = True
                        self.appid_updated.emit(game.game_id, live_appid)
                    else:
                        new_appid, _sc_p, _cfg_p = register_non_steam_shortcut(
                            app_name=game.name,
                            exe_path=exe_p,
                            proton_compat_name=eff_compat,
                            compat_dir=compat_arg,
                            japanese_locale=game.japanese_locale,
                            use_wined3d=game.use_wined3d,
                            wrapper_script=wrapper_arg,
                            cunny_launcher=launcher,
                            game_id=game.game_id,
                        )
                        appid = new_appid
                        wrote_vdf = True
                        self.appid_updated.emit(game.game_id, new_appid)

            # Always sync the chosen per-game Proton compat tool live to Steam before launching
            # so Steam uses the exact selected version (and fetches SteamLinuxRuntime_sniper if needed).
            if appid is not None and desired_compat:
                compat_live, compat_vdf = ensure_live_steam_compat_tool(appid, desired_compat)
                wrote_vdf = wrote_vdf or compat_vdf
                self.status_line.emit(
                    f"[Steam-Compat] game={game.name} appid={appid} compat={desired_compat} "
                    f"live={compat_live} wrote_vdf={compat_vdf}"
                )

            rungameid = compute_steam_rungameid(
                appid, is_native_steam=game.is_native_steam_game
            )
            self.status_line.emit(
                f"[Steam-Launch] game={game.name} appid={appid} native={game.is_native_steam_game} "
                f"live_ready={live_ready} wrote_vdf={wrote_vdf} rungameid={rungameid}"
            )
            if not launch_via_steam(rungameid):
                self.launch_error.emit(tr("steam_launch_no_appid", name=game.name))
                self.launch_failed.emit(game.game_id)
                return
            exe_name = Path(game.exe_path).name if game.exe_path else ""
            self.launched_steam.emit(game.game_id, int(appid) & 0xFFFFFFFF, exe_name)
            status_key = (
                "steam_launch_vdf_pending"
                if (wrote_vdf and not live_ready and is_steam_running())
                else "steam_launch_launched"
            )
            self.status_line.emit(tr(status_key, name=game.name))
        except Exception as exc:
            self.status_line.emit(str(exc))
            self.launch_error.emit(str(exc))
            self.launch_failed.emit(game.game_id)
            self.launch_failed.emit(game.game_id)


class _ImportGameWorker(QThread):
    log_line = Signal(str)
    completed = Signal(object, bool)  # (ManagedGame, restarted_steam)
    failed = Signal(str)

    def __init__(
        self,
        source_dir: Path,
        exe_path: Path,
        *,
        display_name: str,
        proton: ProtonTool,
        add_to_steam: bool,
        steam_uid: str | None,
        restart_steam: bool = False,
        library: GameLibrary,
        title_match: TitleMatch | None = None,
    ) -> None:
        super().__init__()
        self.source_dir = source_dir
        self.exe_path = exe_path
        self.display_name = display_name
        self.proton = proton
        self.add_to_steam = add_to_steam
        self.steam_uid = steam_uid
        self.restart_steam = restart_steam
        self.library = library
        self.title_match = title_match

    def run(self) -> None:
        try:
            record = import_existing_game(
                self.source_dir,
                self.exe_path,
                display_name=self.display_name,
                proton=self.proton,
                add_to_steam=self.add_to_steam,
                steam_user_id=self.steam_uid,
                library=self.library,
                restart_steam=self.restart_steam,
                title_match=self.title_match,
                log=self.log_line.emit,
            )
            self.completed.emit(record, bool(self.restart_steam))
        except Exception as exc:
            self.failed.emit(str(exc))


class MainWindow(QMainWindow):
    _session_log_signal = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._session_log_signal.connect(self.append_log)
        self.setMinimumSize(860, 560)
        self.resize(1260, 720)

        self.library = GameLibrary()
        self._game_settings: GameSettings = load_game_settings()
        self.proton_tools: list[ProtonTool] = []
        self.active_session: InstallSession | None = None
        self.prepare_worker: PrepareWorker | None = None
        self.wait_worker: ProcessWaitWorker | None = None
        self.finalize_worker: FinalizeWorker | None = None
        self._import_worker: _ImportGameWorker | None = None
        self._delete_worker: _DeleteGameWorker | None = None
        self._artwork_worker: _SteamArtworkWorker | None = None
        self._user_terminated_installer: bool = False
        self._closing: bool = False
        self._bg_workers: list[QThread] = []
        self._running_game_ids: set[str] = set()
        self._steam_running_watches: dict[str, dict[str, object]] = {}
        self._steam_probe_worker: _SteamRunningProbeWorker | None = None
        self._steam_watch_timer = QTimer(self)
        self._steam_watch_timer.setInterval(1500)
        self._steam_watch_timer.timeout.connect(self._poll_steam_running_games)
        self._playtime_worker: _PlaytimeRefreshWorker | None = None
        self._discover_worker: _LibraryDiscoverWorker | None = None
        self._proton_dl_manager = ProtonDownloadManager(self, track_worker=self._track_worker)
        self._proton_dl_manager.version_installed.connect(lambda _tag: self._refresh_protons())
        self._proton_dl_manager.log_line.connect(self.append_log)
        self._proton_dl_manager.finished_summary.connect(self._on_proton_download_finished)
        self._installer_tail: list[str] = []
        self._log_lines: list[str] = []
        self._bg_log_path = cache_dir() / "runtime.log"
        self.append_log(
            f"[App] Session started (lang={get_language()}, session={os.environ.get('XDG_SESSION_TYPE', 'unknown')}, "
            f"wayland={os.environ.get('WAYLAND_DISPLAY', 'none')}, display={os.environ.get('DISPLAY', 'none')})"
        )
        self._lib_cover_worker: _LibraryCoverWorker | None = None
        self._proton_sync_worker: _ProtonSyncWorker | None = None
        self._watched_proton_game_ids: set[str] = set()
        self._initial_proton_sync_done: bool = False
        self._proton_sync_timer = QTimer(self)
        self._proton_sync_timer.setInterval(3000)
        self._proton_sync_timer.timeout.connect(self._on_proton_sync_timer)
        self._pending_cover_refresh: bool = False
        self._cover_fetched_keys: set[tuple[str, str]] = set()
        self._cover_token: int = 0
        self._home_desc_token: int = 0
        self._detail_desc_token: int = 0
        self._detail_desc_in_flight: tuple[str, str] | None = None
        self._more_menu_closed_at: float = 0.0
        self._selected_match: TitleMatch | None = None
        self._title_confirmed_for_disc: Path | None = None
        self._prompt_in_progress: bool = False
        self._current_detail_game: ManagedGame | None = None
        self._context_target_game: ManagedGame | None = None
        self._steam_playtime_map: dict[int, SteamPlaytimeInfo] = {}
        self._steam_playtime_loaded_at: float = 0.0
        self._hover_popup = _GameHoverPreviewPopup(self)
        self._hover_card: _GameCoverCard | None = None
        self._hover_show_timer = QTimer(self)
        self._hover_show_timer.setSingleShot(True)
        self._hover_show_timer.setInterval(300)
        self._hover_show_timer.timeout.connect(self._show_hover_preview)
        self._hover_hide_timer = QTimer(self)
        self._hover_hide_timer.setSingleShot(True)
        self._hover_hide_timer.setInterval(90)
        self._hover_hide_timer.timeout.connect(self._hide_hover_preview)
        self._status_hide_timer = QTimer(self)
        self._status_hide_timer.setSingleShot(True)
        self._status_hide_timer.setInterval(4500)
        self._status_hide_timer.timeout.connect(self._clear_lib_status)
        self._lib_cards_by_id: dict[str, _GameCoverCard] = {}
        self._cover_upscaler = CoverUpscaleQueue(
            self, self._on_cover_upscaled, log=self.append_log
        )
        self._prefix_manually_edited = False
        self._name_manually_edited = False
        self._last_primary_disc: Path | None = None
        self._status_key: str | None = "status_ready"

        central = QWidget()
        central.setObjectName("centralSurface")
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(12, 12, 12, 12)
        main_layout.setSpacing(12)

        # Clean top header bar (avoids QTabWidget cornerWidget clipping at 300% DPI)
        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(12)

        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self.btn_nav_install = QPushButton()
        self.btn_nav_install.setObjectName("navTab")
        self.btn_nav_install.setCheckable(True)
        self.btn_nav_install.setChecked(True)
        self.btn_nav_library = QPushButton()
        self.btn_nav_library.setObjectName("navTab")
        self.btn_nav_library.setCheckable(True)
        self.nav_group.addButton(self.btn_nav_install, 0)
        self.nav_group.addButton(self.btn_nav_library, 1)
        self.nav_group.idClicked.connect(self._switch_page)

        self.btn_lib_import = QPushButton()
        self.btn_lib_import.setObjectName("headerButton")
        self.btn_lib_import.clicked.connect(self._lib_import_game)
        self.btn_lib_import.setVisible(False)

        self.btn_lib_launch = QPushButton()
        self.btn_lib_launch.setObjectName("headerLaunchButton")
        self.btn_lib_launch.clicked.connect(self._lib_launch_game)
        self.btn_lib_launch.setVisible(False)

        self.btn_lib_more = DropdownActionButton()
        self.btn_lib_more.setObjectName("headerButton")
        self.btn_lib_more.clicked.connect(self._open_lib_more_menu)
        self.btn_lib_more.setVisible(False)
        self._lib_more_menu = QMenu(self)
        self._lib_more_actions: list[tuple[str, QAction]] = []
        for key, slot in [
            ("btn_lib_launch_settings", self._lib_launch_settings),
            ("btn_lib_cunny", self._lib_cunny_settings),
            ("btn_lib_proton", self._lib_proton_settings),
            ("btn_lib_open_proton_dir", self._lib_open_proton_dir),
            ("btn_lib_steam_art", self._lib_update_steam_artwork),
            ("btn_lib_local_cover", self._lib_change_local_cover),
            ("btn_lib_cover_source", self._lib_cover_source),
            ("btn_lib_update", self._lib_update_game),
            ("btn_lib_remove", self._lib_remove),
        ]:
            if key == "btn_lib_remove":
                self._lib_more_menu.addSeparator()
            act = self._lib_more_menu.addAction("")
            act.triggered.connect(slot)
            self._lib_more_actions.append((key, act))

        self.btn_env = QPushButton()
        self.btn_env.setObjectName("headerButton")
        self.btn_env.clicked.connect(self._open_env_dialog)

        self.lbl_header_status = QLabel("")
        self.lbl_header_status.setObjectName("headerStatusHint")
        self.lbl_header_status.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.lbl_header_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        header_row.addWidget(self.btn_nav_install)
        header_row.addWidget(self.btn_nav_library)
        header_row.addWidget(self.lbl_header_status, 1)
        header_row.addWidget(self.btn_lib_import)
        header_row.addWidget(self.btn_lib_launch)
        header_row.addWidget(self.btn_lib_more)
        header_row.addWidget(self.btn_env)
        main_layout.addLayout(header_row)

        self.pages = QStackedWidget()
        self.pages.addWidget(self._build_install_tab())
        self.pages.addWidget(self._build_library_tab())
        self.pages.currentChanged.connect(lambda _idx: self._sync_header_visibility())
        self.library_pages.currentChanged.connect(lambda _idx: self._sync_header_visibility())
        main_layout.addWidget(self.pages, 1)

        self._refresh_protons()
        try:
            ensure_cunny_steam_launcher()
        except OSError:
            pass
        self.retranslate_ui()
        self._refresh_library_table()
        if self.library.list_games():
            self.btn_nav_library.setChecked(True)
            self.pages.setCurrentIndex(1)
            self.library_pages.setCurrentIndex(0)
        self._sync_header_visibility()

    def _sync_header_visibility(self) -> None:
        on_install = self.pages.currentIndex() == 0
        on_library = self.pages.currentIndex() == 1
        on_detail = (
            on_library
            and self.library_pages.currentIndex() == 1
            and self._current_detail_game is not None
        )
        self.btn_env.setVisible(on_install)
        self.btn_lib_import.setVisible(on_library and not on_detail)
        self.btn_lib_launch.setVisible(on_detail)
        self.btn_lib_more.setVisible(on_detail)

    def _open_lib_more_menu(self) -> None:
        if self._current_detail_game is None:
            return
        if time.monotonic() - self._more_menu_closed_at < 0.18:
            return
        self._lib_more_menu.setMinimumWidth(0)
        self._lib_more_menu.setMaximumWidth(16777215)
        if self._lib_more_menu.sizeHint().width() > self.btn_lib_more.width():
            self._sync_header_control_sizes()
        self._lib_more_menu.setFixedWidth(self.btn_lib_more.width())
        pos = self.btn_lib_more.mapToGlobal(QPoint(0, self.btn_lib_more.height() + 4))
        self.btn_lib_more.set_menu_open(True)
        try:
            self._lib_more_menu.exec(pos)
        finally:
            self._more_menu_closed_at = time.monotonic()
            self.btn_lib_more.set_menu_open(False)

    def _switch_page(self, index: int) -> None:
        self._hide_hover_preview(immediate=True)
        self.library_pages.setCurrentIndex(0)
        self._current_detail_game = None
        self.pages.setCurrentIndex(index)
        if index == 1:
            if not self._lib_cards_by_id:
                self._refresh_library_table()
            else:
                self._refresh_steam_playtime_async(force=True)
                self._start_background_library_discovery()
        self._sync_header_visibility()

    def keyPressEvent(self, event) -> None:
        if (
            event.key() == Qt.Key.Key_Escape
            and self.pages.currentIndex() == 1
            and self.library_pages.currentIndex() == 1
        ):
            self._lib_back_to_grid()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:
        if (
            event.button() == Qt.MouseButton.BackButton
            and self.pages.currentIndex() == 1
            and self.library_pages.currentIndex() == 1
        ):
            self._lib_back_to_grid()
            return
        super().mousePressEvent(event)

    def _build_install_tab(self) -> QWidget:
        tab = QWidget()
        outer = QVBoxLayout(tab)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(12)

        top_widget = QWidget()
        top_layout = QHBoxLayout(top_widget)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.setSpacing(12)

        # Left column: Separate cards for (1) disc queue (2 visible slots) and (2) install info
        left_widget = QWidget()
        left_col = QVBoxLayout(left_widget)
        left_col.setContentsMargins(0, 0, 0, 0)
        left_col.setSpacing(12)

        self.left_box = QGroupBox()
        left_layout = QVBoxLayout(self.left_box)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(12)

        self.disc_list = DiscListWidget()
        self.disc_list.discs_changed.connect(self._on_discs_changed)
        self.disc_list.error_occurred.connect(
            lambda msg: QMessageBox.warning(self, tr("dlg_add_failed_title"), msg)
        )
        left_layout.addWidget(self.disc_list)

        disc_btn_row = QHBoxLayout()
        disc_btn_row.setContentsMargins(0, 0, 0, 0)
        disc_btn_row.setSpacing(12)
        self.btn_add_dir = QPushButton()
        self.btn_add_dir.clicked.connect(self._add_disc_dir)
        self.btn_del = QPushButton()
        self.btn_del.clicked.connect(self.disc_list.remove_selected)
        self.btn_clear = QPushButton()
        self.btn_clear.clicked.connect(self.disc_list.clear_discs)
        disc_btn_row.addWidget(self.btn_add_dir, 2)
        disc_btn_row.addWidget(self.btn_del, 1)
        disc_btn_row.addWidget(self.btn_clear, 1)
        left_layout.addLayout(disc_btn_row)
        left_col.addWidget(self.left_box, 0)

        self.cfg_box = QGroupBox()
        cfg_layout = QVBoxLayout(self.cfg_box)
        cfg_layout.setContentsMargins(0, 0, 0, 0)
        cfg_layout.setSpacing(12)

        basic_form = QFormLayout()
        basic_form.setContentsMargins(0, 0, 0, 0)
        basic_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        basic_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        basic_form.setHorizontalSpacing(12)
        basic_form.setVerticalSpacing(12)

        self.lbl_game_name = QLabel()
        self.edit_name = QLineEdit()
        self.edit_name.textEdited.connect(lambda: setattr(self, "_name_manually_edited", True))
        self.edit_name.textChanged.connect(self._on_name_changed)
        basic_form.addRow(self.lbl_game_name, self.edit_name)

        self.lbl_save_dir = QLabel()
        pfx_row = QHBoxLayout()
        pfx_row.setContentsMargins(0, 0, 0, 0)
        pfx_row.setSpacing(12)
        self.edit_prefix = QLineEdit(str(default_prefixes_dir()))
        self.edit_prefix.textEdited.connect(lambda: setattr(self, "_prefix_manually_edited", True))
        self.btn_browse_pfx = QPushButton()
        self.btn_browse_pfx.clicked.connect(self._browse_prefix_dir)
        pfx_row.addWidget(self.edit_prefix, 1)
        pfx_row.addWidget(self.btn_browse_pfx)
        basic_form.addRow(self.lbl_save_dir, pfx_row)

        cfg_layout.addLayout(basic_form)

        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)
        action_row.setSpacing(12)
        self.btn_start = QPushButton()
        self.btn_start.setObjectName("primaryButton")
        self.btn_start.clicked.connect(self._start_install)
        self.btn_cancel_prep = QPushButton()
        self.btn_cancel_prep.setObjectName("primarySecondaryButton")
        self.btn_cancel_prep.setVisible(False)
        self.btn_cancel_prep.clicked.connect(self._cancel_prepare)
        action_row.addWidget(self.btn_start, 1)
        action_row.addWidget(self.btn_cancel_prep)
        cfg_layout.addLayout(action_row)

        # Inline running controls inside card 2 (no floating swap popup):
        # terminate button sits directly below Start Install, followed by disc-switch buttons.
        self.running_bar = QWidget()
        self.running_bar.setObjectName("runningBar")
        self.running_bar.setVisible(False)
        run_col = QVBoxLayout(self.running_bar)
        run_col.setContentsMargins(0, 0, 0, 0)
        run_col.setSpacing(12)
        self.btn_inline_stop = QPushButton()
        self.btn_inline_stop.setObjectName("dangerButton")
        self.btn_inline_stop.clicked.connect(self._on_terminate_installer)
        run_col.addWidget(self.btn_inline_stop)
        self.inline_disc_bar = QWidget()
        self.inline_disc_bar.setObjectName("runningBar")
        self.inline_disc_bar.setVisible(False)
        self._inline_disc_layout = QHBoxLayout(self.inline_disc_bar)
        self._inline_disc_layout.setContentsMargins(0, 0, 0, 0)
        self._inline_disc_layout.setSpacing(12)
        self._inline_disc_buttons: dict[int, QPushButton] = {}
        run_col.addWidget(self.inline_disc_bar)
        cfg_layout.addWidget(self.running_bar)

        self.lbl_auto_hint = QLabel()
        self.lbl_auto_hint.setWordWrap(True)
        self.lbl_auto_hint.setObjectName("mutedHint")
        cfg_layout.addWidget(self.lbl_auto_hint)
        cfg_layout.addStretch(1)

        left_col.addWidget(self.cfg_box, 1)
        top_layout.addWidget(left_widget, 1)

        # Right column: Full-height portrait cover card sized to cover aspect ratio
        right_widget = QWidget()
        right_layout = QVBoxLayout(right_widget)
        right_layout.setContentsMargins(0, 26, 0, 0)
        right_layout.setSpacing(0)

        self.cover_card = _CoverPreviewWidget()
        self.cover_card.clicked.connect(self._reopen_title_picker)
        right_layout.addWidget(self.cover_card, 1)

        top_layout.addWidget(right_widget, 0)
        outer.addWidget(top_widget, 1)
        return tab

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "_hover_popup"):
            self._hide_hover_preview()
        if hasattr(self, "cover_card"):
            self.cover_card._sync_cover_width()
        if hasattr(self, "detail_banner"):
            self.detail_banner._sync_width()
        if hasattr(self, "cover_grid"):
            self.cover_grid._position_overlay_scrollbar()

    def _build_library_tab(self) -> QWidget:
        tab = QWidget()
        outer = QVBoxLayout(tab)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.library_pages = QStackedWidget()
        outer.addWidget(self.library_pages, 1)

        # --- Page 0: Portrait cover grid ---
        grid_page = QWidget()
        grid_layout = QVBoxLayout(grid_page)
        grid_layout.setContentsMargins(0, 0, 0, 0)
        grid_layout.setSpacing(12)

        self.cover_grid = _DropCoverScrollArea(overlay_parent=self.centralWidget())
        self.cover_grid.paths_dropped.connect(self._on_library_paths_dropped)
        self.cover_grid.verticalScrollBar().valueChanged.connect(lambda _v: self._hide_hover_preview())
        grid_layout.addWidget(self.cover_grid, 1)

        self.library_pages.addWidget(grid_page)

        # --- Page 1: Full-height enlarged portrait game detail view ---
        detail_page = QWidget()
        detail_layout = QVBoxLayout(detail_page)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        detail_layout.setSpacing(12)

        hero_row = QHBoxLayout()
        hero_row.setContentsMargins(0, 0, 0, 0)
        hero_row.setSpacing(12)

        self.detail_banner = _LargePortraitBanner()
        hero_row.addWidget(self.detail_banner, 0)

        info_card = QFrame()
        info_card.setObjectName("detailInfoCard")
        info_vbox = QVBoxLayout(info_card)
        info_vbox.setContentsMargins(12, 12, 12, 12)
        info_vbox.setSpacing(12)

        self._detail_label_keys: list[tuple[str, QLabel]] = []
        self._detail_value_labels: dict[str, QLabel] = {}

        # Unified tinted header & metadata card enclosing game title + release/brand/AppID/Proton
        meta_panel = QFrame()
        meta_panel.setObjectName("detailMetaPanel")
        meta_panel.setStyleSheet(
            "QFrame#detailMetaPanel { background-color: #f6f8fa; border: 1px solid #e5e8eb; border-radius: 8px; }"
        )
        meta_grid = QGridLayout(meta_panel)
        meta_grid.setContentsMargins(12, 12, 12, 12)
        meta_grid.setHorizontalSpacing(12)
        meta_grid.setVerticalSpacing(12)
        meta_grid.setColumnStretch(0, 0)
        meta_grid.setColumnStretch(1, 1)
        meta_grid.setColumnStretch(2, 0)
        meta_grid.setColumnStretch(3, 1)

        v_name = QLabel("-")
        v_name.setTextFormat(Qt.TextFormat.PlainText)
        v_name.setWordWrap(True)
        v_name.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        v_name.setStyleSheet("font-size: 24px; color: #1f2328; background: transparent; border: none;")
        self._detail_value_labels["name"] = v_name
        meta_grid.addWidget(v_name, 0, 0, 1, 4)

        def _make_meta_pair(field_key: str, i18n_key: str, font_px: int) -> tuple[QLabel, QLabel]:
            k_lbl = QLabel()
            k_lbl.setTextFormat(Qt.TextFormat.PlainText)
            k_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
            k_lbl.setStyleSheet(
                f"font-size: {font_px}px; color: #57606a; background: transparent; border: none;"
            )
            v_lbl = QLabel("-")
            v_lbl.setTextFormat(Qt.TextFormat.PlainText)
            v_lbl.setWordWrap(True)
            v_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            v_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            v_lbl.setStyleSheet(
                f"font-size: {font_px}px; color: #1f2328; background: transparent; border: none;"
            )
            self._detail_label_keys.append((i18n_key, k_lbl))
            self._detail_value_labels[field_key] = v_lbl
            return k_lbl, v_lbl

        short_pairs = [
            (("released", "meta_released"), ("developer", "meta_developer")),
            (("appid", "col_appid"), ("proton", "col_proton")),
        ]
        for r_idx, ((fk1, ik1), (fk2, ik2)) in enumerate(short_pairs, start=1):
            k1, v1 = _make_meta_pair(fk1, ik1, 15)
            k2, v2 = _make_meta_pair(fk2, ik2, 15)
            meta_grid.addWidget(k1, r_idx, 0)
            meta_grid.addWidget(v1, r_idx, 1)
            meta_grid.addWidget(k2, r_idx, 2)
            meta_grid.addWidget(v2, r_idx, 3)

        info_vbox.addWidget(meta_panel)

        self._lbl_detail_desc_hdr = QLabel()
        self._lbl_detail_desc_hdr.setStyleSheet(
            "font-size: 16px; color: #1f2328; background: transparent;"
        )
        self._detail_label_keys.append(("meta_description", self._lbl_detail_desc_hdr))
        info_vbox.addWidget(self._lbl_detail_desc_hdr)

        self._txt_detail_desc = QPlainTextEdit()
        self._txt_detail_desc.setReadOnly(True)
        self._txt_detail_desc.setFrameShape(QFrame.Shape.NoFrame)
        self._txt_detail_desc.setStyleSheet(
            "QPlainTextEdit { background: transparent; border: none; padding: 0px; "
            "font-size: 16px; color: #24292f; }"
        )
        info_vbox.addWidget(self._txt_detail_desc, 1)

        hero_row.addWidget(info_card, 1)
        detail_layout.addLayout(hero_row, 1)

        self.library_pages.addWidget(detail_page)
        return tab

    # --- i18n ---

    def _on_language_changed(self, code: str) -> None:
        if code:
            set_language(code, persist=True)
            from .app import apply_qt_language

            apply_qt_language(code)
            qapp = QApplication.instance()
            if qapp is not None:
                qapp.setApplicationName(tr("app_title"))
            self.retranslate_ui()
            self._refresh_library_table()

    def _sync_header_control_sizes(self) -> None:
        header_buttons = (self.btn_lib_import, self.btn_lib_launch, self.btn_lib_more, self.btn_env)
        for btn in header_buttons:
            btn.setMinimumSize(0, 0)
            btn.setMaximumSize(16777215, 16777215)
            btn.ensurePolished()
        self.btn_nav_install.ensurePolished()
        self._lib_more_menu.setMinimumWidth(0)
        self._lib_more_menu.setMaximumWidth(16777215)
        self._lib_more_menu.ensurePolished()
        menu_fm = self._lib_more_menu.fontMetrics()
        menu_text_w = max(
            (menu_fm.horizontalAdvance(act.text()) for _, act in self._lib_more_actions),
            default=0,
        )
        menu_w = max(self._lib_more_menu.sizeHint().width(), menu_text_w + 50)
        header_w = max(
            124,
            menu_w,
            *(btn.sizeHint().width() for btn in header_buttons),
        )
        header_h = max(
            self.btn_nav_install.sizeHint().height(),
            *(btn.sizeHint().height() for btn in header_buttons),
            40,
        )
        for btn in header_buttons:
            btn.setFixedSize(header_w, header_h)

    def _set_status_key(self, key: str) -> None:
        self._status_key = key
        if key in ("status_ready", "status_failed", "status_cancelled"):
            self.btn_start.setText(tr("btn_start_install"))
        else:
            self.btn_start.setText(tr(key))

    def retranslate_ui(self) -> None:
        self.setWindowTitle(tr("app_title"))
        self.btn_nav_install.setText(tr("tab_install"))
        self.btn_nav_library.setText(tr("tab_library"))
        self.btn_lib_import.setText(tr("btn_lib_import"))
        self._sync_launch_button_state()
        self.btn_lib_more.setText(tr("btn_lib_more"))
        self.btn_env.setText(tr("btn_env_check"))
        for key, act in self._lib_more_actions:
            act.setText(tr(key))
        self._sync_header_control_sizes()

        self.left_box.setTitle(tr("group_discs"))
        self.btn_add_dir.setText(tr("btn_add_dir"))
        self.btn_del.setText(tr("btn_remove"))
        self.btn_clear.setText(tr("btn_clear"))
        self.disc_list.refresh_labels()

        self.cfg_box.setTitle(tr("group_info"))
        self.lbl_game_name.setText(tr("lbl_game_name"))
        self.edit_name.setPlaceholderText(tr("ph_game_name"))
        self.lbl_save_dir.setText(tr("lbl_save_dir"))
        self.btn_browse_pfx.setText(tr("btn_browse"))

        self._set_status_key(self._status_key or "status_ready")
        self.btn_cancel_prep.setText(tr("btn_cancel"))
        self.btn_inline_stop.setText(tr("overlay_btn_stop"))
        if self.active_session is not None and self._inline_disc_buttons:
            self._update_inline_disc_buttons(
                self.active_session.mounted_discs, self.active_session.active_disc_index
            )
        self.lbl_auto_hint.setText(tr("install_auto_hint"))
        self.cover_card.retranslate_ui()
        self._ensure_home_description_localized()

        self.cover_grid.set_empty_text(tr("lib_empty_grid"))
        for i18n_key, lbl in self._detail_label_keys:
            txt = tr(i18n_key)
            lbl.setText(txt if txt.endswith(":") else f"{txt}:")
        if self._current_detail_game is not None:
            self._populate_game_detail(self._current_detail_game)

    # --- Logging & helpers ---

    def append_log(self, text: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        entry = f"[{stamp}] {text}"
        self._log_lines.append(entry)
        if len(self._log_lines) > 4000:
            self._log_lines = self._log_lines[-4000:]
        try:
            self._bg_log_path.parent.mkdir(parents=True, exist_ok=True)
            if self._bg_log_path.is_file() and self._bg_log_path.stat().st_size > 2 * 1024 * 1024:
                self._bg_log_path.write_text("", encoding="utf-8")
            with self._bg_log_path.open("a", encoding="utf-8") as fh:
                fh.write(entry + "\n")
        except OSError:
            pass

    def get_log_text(self) -> str:
        sections: list[str] = []

        # 1. System & runtime diagnostics
        env_lines = [
            "=== Galgame_Manager Diagnostic Log ===",
            f"Exported: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"Language: {get_language()}",
            f"Session: XDG_SESSION_TYPE={os.environ.get('XDG_SESSION_TYPE', '')} "
            f"WAYLAND_DISPLAY={os.environ.get('WAYLAND_DISPLAY', '')} "
            f"DISPLAY={os.environ.get('DISPLAY', '')}",
            f"Data dir: {data_dir()}",
            f"Cache dir: {cache_dir()}",
            f"Steam running: {is_steam_running()}",
        ]
        try:
            env_lines.append(f"OS: {platform.platform()} | Python: {sys.version.split()[0]}")
        except Exception:
            pass
        try:
            import PySide6
            env_lines.append(f"PySide6: {PySide6.__version__}")
        except Exception:
            pass
        try:
            gs = load_game_settings()
            env_lines.append(
                f"GameSettings: shader={gs.shader or 'off'} res={gs.nested_res} "
                f"fps={gs.fps_limit or 'unlimited'} launch_mode={gs.launch_mode or 'unset'}"
            )
        except Exception:
            pass
        try:
            rt = ensure_cunny_runtime()
            env_lines.append(
                f"CuNNy runtime: ready={rt.ready} cunny_run={rt.cunny_run} gamescope={rt.gamescope_bin}"
            )
        except Exception:
            pass
        try:
            from .cover_upscaler import find_waifu2x_runtime
            w2x_rt = find_waifu2x_runtime()
            env_lines.append(f"waifu2x cover runtime: {w2x_rt}")
        except Exception:
            pass
        try:
            protons = discover_proton_tools()
            env_lines.append(
                f"Proton tools ({len(protons)}): "
                + ", ".join(p.display_name for p in protons[:12])
            )
        except Exception:
            pass
        sections.append("\n".join(env_lines))

        # 2. Library summary
        try:
            games = self.library.list_games()
            lib_lines = [f"=== Library ({len(games)} games) ==="]
            for g in games:
                lib_lines.append(
                    f"- {g.name} (id={g.game_id}, native_steam={g.is_native_steam_game}, "
                    f"appid={g.steam_appid}, proton={g.proton_compat_name}, "
                    f"steam_pt={g.playtime_minutes}m, local_pt={g.local_playtime_minutes}m, "
                    f"res={g.cunny_res}, fps={g.cunny_fps}, wined3d={g.cunny_wined3d}, "
                    f"locale={g.launch_locale or ('ja' if g.japanese_locale else 'default')}, "
                    f"exe={g.exe_path})"
                )
            sections.append("\n".join(lib_lines))
        except Exception:
            pass

        # 3. External launch logs (gm-cunny-launch.log, cunny-run.log)
        for title, path in (
            ("gm-cunny-launch.log", cache_dir() / "gm-cunny-launch.log"),
            ("cunny-run.log", cache_dir() / "cunny-run.log"),
        ):
            try:
                if path.is_file():
                    content = path.read_text(encoding="utf-8", errors="replace").strip()
                    if content:
                        sections.append(f"=== {title} ===\n{content}")
            except OSError:
                pass

        # 4. Full persisted runtime.log (falls back to in-memory _log_lines)
        runtime_text = ""
        try:
            if self._bg_log_path.is_file():
                runtime_text = self._bg_log_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            runtime_text = ""
        if not runtime_text and self._log_lines:
            runtime_text = "\n".join(self._log_lines)
        if runtime_text:
            sections.append(f"=== Runtime Log ({self._bg_log_path}) ===\n{runtime_text}")

        # 5. Installer log (install.log)
        inst_log = data_dir() / "install.log"
        try:
            if inst_log.is_file():
                inst_txt = inst_log.read_text(encoding="utf-8", errors="replace").strip()
                if inst_txt:
                    sections.append(f"=== install.log ===\n{inst_txt[-65536:]}")
        except OSError:
            pass

        return "\n\n".join(sections) + "\n"

    def _export_log(self, dialog_parent: QWidget | None = None) -> None:
        export_log_text(dialog_parent or self, self.get_log_text())

    def _on_discs_changed(self) -> None:
        discs = self.disc_list.get_discs()
        if not discs:
            self._last_primary_disc = None
            self._title_confirmed_for_disc = None
            self._selected_match = None
            self._cover_token += 1
            self.cover_card.set_status("cover_empty", clickable=False)
            self._name_manually_edited = False
            cur_prefix = self.edit_prefix.text().strip()
            if cur_prefix:
                try:
                    if Path(cur_prefix).expanduser().parent == default_prefixes_dir().expanduser():
                        self._prefix_manually_edited = False
                except OSError:
                    pass
            self.edit_name.clear()
            self._on_name_changed("")
            return
        primary = discs[0].primary_path
        primary_changed = primary != self._last_primary_disc
        self._last_primary_disc = primary
        if primary_changed or not self._name_manually_edited or not self.edit_name.text().strip():
            self._name_manually_edited = False
            self.edit_name.setText(guess_game_name(discs))
        if primary_changed:
            self._title_confirmed_for_disc = None
            self._selected_match = None
            self._cover_token += 1
            self.cover_card.set_status("cover_empty", clickable=True)
            QTimer.singleShot(0, self, lambda p=primary: self._prompt_title_for_disc(p, for_install=False))

    def _reopen_title_picker(self) -> None:
        discs = self.disc_list.get_discs()
        if not discs:
            return
        self._prompt_title_for_disc(discs[0].primary_path, for_install=False)

    def _prompt_title_for_disc(self, expected_primary: Path, *, for_install: bool = False) -> bool:
        if self._prompt_in_progress:
            return False
        discs = self.disc_list.get_discs()
        if not discs or discs[0].primary_path != expected_primary:
            return False
        self._prompt_in_progress = True
        try:
            name = self.edit_name.text().strip() or guess_game_name(discs)
            parent_dir = resolve_save_parent_dir(
                self.edit_prefix.text(), name, self._prefix_manually_edited
            )
            dlg = TitleSelectDialog(
                name,
                parent_dir,
                confirm_label=tr("prelookup_ok") if for_install else tr("btn_confirm"),
                on_detach_worker=self._track_worker,
                parent=self,
            )
            try:
                if dlg.exec() != QDialog.DialogCode.Accepted:
                    return False

                chosen_name = dlg.chosen_name.strip() or name
                new_save_dir = parent_dir / safe_folder_name(chosen_name)
                self._name_manually_edited = True
                self._title_confirmed_for_disc = expected_primary
                self._selected_match = dlg.chosen_match
                self.edit_name.setText(chosen_name)
                self.edit_prefix.setText(str(new_save_dir))
                self._load_cover_for_match(dlg.chosen_match)
                return True
            finally:
                dlg.deleteLater()
        finally:
            self._prompt_in_progress = False

    def _load_cover_for_match(self, match: TitleMatch | None) -> None:
        if self._closing:
            return
        self._cover_token += 1
        token = self._cover_token
        if match is None:
            self._home_desc_token += 1
            self.cover_card.set_status("cover_no_image", clickable=bool(self.disc_list.get_discs()))
            return
        self.cover_card.set_match_loading(match, clickable=True)
        self._ensure_home_description_localized()
        urls = match.ordered_cover_urls()
        if not urls:
            self.cover_card.set_cover_bytes(
                b"", match=match, tooltip=_format_title_match_label(match), clickable=True
            )
            return
        worker = _CoverDownloadWorker(urls, token)
        worker.loaded.connect(self._on_cover_loaded)
        self._track_worker(worker)
        worker.start()

    def _ensure_home_description_localized(self) -> None:
        """Pre-warm the localized synopsis for the selected VNDB match before installation finishes."""
        if self._closing:
            return
        match = self._selected_match
        if match is None or not match.description:
            return
        cur_lang = get_language()
        if cur_lang == "en":
            match.descriptions.setdefault("en", match.description)
            return
        if match.description_for(cur_lang, strict=True):
            return
        cached = get_cached_description(match.description, cur_lang)
        if cached:
            match.descriptions[cur_lang] = cached
            return
        self._home_desc_token += 1
        token = self._home_desc_token
        worker = _DescriptionLocalizeWorker(
            match.description,
            cur_lang,
            title=match.official_title,
            token=token,
            target_id="home",
        )
        worker.localized.connect(self._on_home_description_localized)
        self._track_worker(worker)
        worker.start()

    def _on_home_description_localized(self, token: int, _target_id: str, lang: str, text: str) -> None:
        if token != self._home_desc_token or self._selected_match is None:
            return
        if text and (lang == "en" or text_matches_language(text, lang)):
            self._selected_match.descriptions[lang] = text

    def _on_cover_loaded(self, token: int, data: bytes) -> None:
        if token != self._cover_token:
            return
        tip = _format_title_match_label(self._selected_match) if self._selected_match else ""
        self.cover_card.set_cover_bytes(
            data,
            match=self._selected_match,
            tooltip=tip,
            clickable=bool(self.disc_list.get_discs()),
        )

    def _on_name_changed(self, text: str) -> None:
        if not self._prefix_manually_edited:
            folder = safe_folder_name(text) if text.strip() else ""
            target = default_prefixes_dir() / folder if folder else default_prefixes_dir()
            self.edit_prefix.setText(str(target))

    def _add_disc_dir(self) -> None:
        folder = open_dir_dialog(
            self, tr("dlg_add_dir_title"), str(default_downloads_dir())
        )
        if folder:
            self.disc_list.add_paths([Path(folder)], auto_sort=True)

    def _browse_prefix_dir(self) -> None:
        folder = open_dir_dialog(
            self, tr("dlg_save_dir_title"), self.edit_prefix.text() or str(default_downloads_dir())
        )
        if folder:
            self._prefix_manually_edited = True
            self.edit_prefix.setText(folder)

    def _refresh_protons(self) -> None:
        self.proton_tools = discover_proton_tools()

    def _default_proton(self) -> ProtonTool | None:
        """Return the highest-priority Proton for installing, importing, and auto-discovery."""
        return self.proton_tools[0] if self.proton_tools else None

    def _set_busy(self, busy: bool, cancellable: bool = False, running: bool = False) -> None:
        self.btn_start.setEnabled(not busy)
        self.disc_list.setEnabled(not busy)
        self.btn_add_dir.setEnabled(not busy)
        self.btn_del.setEnabled(not busy)
        self.btn_clear.setEnabled(not busy)
        self.edit_name.setEnabled(not busy)
        self.edit_prefix.setEnabled(not busy)
        self.btn_browse_pfx.setEnabled(not busy)
        self.btn_env.setEnabled(not busy)
        self.btn_cancel_prep.setVisible(busy and cancellable)
        self.btn_inline_stop.setEnabled(running)
        self.running_bar.setVisible(running)
        if not running:
            self._clear_inline_disc_buttons()

    def _resolve_installer_dpi(self) -> int:
        dpr = max(1.0, float(self.devicePixelRatioF()))
        target_dpi = max(96, min(int(round(96 * dpr)), 288))
        # Clamp against actual physical screen size so a typical ~640x500 Win32
        # installer never overflows off-screen on Steam Deck (800p) or 1080p displays
        # even if the user enabled aggressive desktop scaling.
        screen = self.screen()
        if screen is not None:
            avail = screen.availableGeometry()
            if avail.width() > 0 and avail.height() > 0:
                phys_w = avail.width() * dpr
                phys_h = avail.height() * dpr
                max_safe_scale = min((phys_w * 0.90) / 640.0, (phys_h * 0.90) / 500.0)
                max_safe_dpi = max(96, int(96 * max_safe_scale))
                target_dpi = min(target_dpi, max_safe_dpi)
        return target_dpi

    # --- Install workflow ---

    def _start_install(self) -> None:
        discs = self.disc_list.get_discs()
        if not discs:
            QMessageBox.information(self, tr("dlg_no_discs_title"), tr("dlg_no_discs_msg"))
            return
        name = self.edit_name.text().strip()
        if not name:
            QMessageBox.information(self, tr("dlg_no_name_title"), tr("dlg_no_name_msg"))
            return
        self._refresh_protons()
        proton = self._default_proton()
        if proton is None:
            QMessageBox.warning(self, tr("dlg_no_proton_title"), tr("dlg_no_proton_msg"))
            return

        primary = discs[0].primary_path
        prompted = False
        if self._title_confirmed_for_disc != primary:
            if not self._prompt_title_for_disc(primary, for_install=True):
                return
            prompted = True

        chosen_name = self.edit_name.text().strip() or name
        raw_prefix = self.edit_prefix.text().strip()
        if not prompted and self._prefix_manually_edited and raw_prefix:
            cand_dir = Path(raw_prefix).expanduser()
            new_save_dir = (
                cand_dir / safe_folder_name(chosen_name)
                if cand_dir == default_prefixes_dir()
                else cand_dir
            )
        else:
            parent_dir = resolve_save_parent_dir(
                raw_prefix, chosen_name, self._prefix_manually_edited
            )
            new_save_dir = parent_dir / safe_folder_name(chosen_name)
        self._installer_tail.clear()
        self._begin_install_session(chosen_name, new_save_dir, proton, discs)

    def _begin_install_session(
        self,
        name: str,
        save_dir: Path,
        proton: ProtonTool,
        discs: list[DiscImage],
    ) -> None:
        slug = slugify_game_name(name)
        if save_dir == default_prefixes_dir():
            save_dir = save_dir / safe_folder_name(name)

        cfg = InstallConfig(
            game_name=name,
            slug=slug,
            discs=discs,
            save_dir=save_dir,
            proton=proton,
            mount_mode=MountMode.AUTO,
            mount_backend=MountBackend.AUTO,
            runner_backend=RunnerBackend.AUTO,
            installer_dpi=self._resolve_installer_dpi(),
            japanese_locale=True,
            steam_japanese_locale=False,
            install_jp_fonts=True,
        )

        self._set_status_key("status_preparing")
        self._set_busy(True, cancellable=True)

        self.active_session = InstallSession(
            cfg, library=self.library, log=self._session_log_signal.emit
        )
        self.prepare_worker = PrepareWorker(self.active_session)
        self.prepare_worker.progress_changed.connect(self._on_progress)
        self.prepare_worker.prepared.connect(self._on_prepared)
        self.prepare_worker.failed.connect(self._on_prepare_failed)
        self._track_worker(self.prepare_worker)
        self.prepare_worker.start()

    def _cancel_prepare(self) -> None:
        if self.prepare_worker is not None:
            self.prepare_worker.cancel()
            self._set_status_key("status_cancelling")
            self.btn_cancel_prep.setEnabled(False)

    def _on_progress(self, done: object, total: object, msg: str) -> None:
        self._status_key = None
        if msg:
            done_i = int(done) if isinstance(done, (int, float)) else 0
            total_i = int(total) if isinstance(total, (int, float)) else 0
            if total_i > 0:
                pct = int(min(done_i, total_i) * 100 / total_i)
                self.btn_start.setText(f"{msg} ({pct}%)")
            else:
                self.btn_start.setText(msg)

    def _on_prepare_failed(self, err: str) -> None:
        self.append_log(tr("log_prepare_failed", err=err))
        try:
            if self.active_session is not None:
                self.active_session.cleanup()
        finally:
            self.active_session = None
            is_cancel = err.strip() == tr("err_cancelled").strip()
            self._set_status_key("status_cancelled" if is_cancel else "status_failed")
            self.btn_cancel_prep.setEnabled(True)
            self._set_busy(False)
        if not is_cancel:
            QMessageBox.critical(self, tr("dlg_prepare_failed_title"), err)

    def _on_prepared(self, candidates: list[InstallerCandidate]) -> None:
        session = self.active_session
        if session is None:
            return
        self.btn_cancel_prep.setEnabled(True)
        self._set_busy(True, cancellable=False, running=False)

        chosen_rel: str | None = None
        if (
            len(candidates) == 1
            or (candidates and candidates[0].source == "selected_exe")
            or (
                candidates
                and candidates[0].source == "autorun.inf"
                and all(c.source == "subdir_scan" for c in candidates[1:])
            )
        ):
            chosen_rel = candidates[0].relative_path
        elif len(candidates) > 1:
            labels = [f"{c.windows_path}  ({c.source})" for c in candidates]
            picked, ok = QInputDialog.getItem(
                self, tr("dlg_pick_installer_title"), tr("dlg_pick_installer_msg"), labels, 0, False
            )
            if not ok:
                self._abort_session()
                return
            chosen_rel = candidates[labels.index(picked)].relative_path
        else:
            slot = session.mounted_discs[0].slot_dir
            picked_file = open_file_dialog(
                self,
                tr("dlg_pick_installer_manual_title"),
                str(slot),
                tr("dlg_pick_installer_manual_filter"),
            )
            if not picked_file:
                self._abort_session()
                return
            try:
                chosen_rel = str(Path(picked_file).relative_to(slot))
            except ValueError:
                QMessageBox.warning(
                    self, tr("dlg_invalid_path_title"), tr("dlg_invalid_installer_path")
                )
                self._abort_session()
                return

        self._user_terminated_installer = False
        try:
            proc = session.launch_installer(chosen_rel)
        except Exception as exc:
            self._on_prepare_failed(str(exc))
            return

        self._set_busy(True, cancellable=False, running=True)
        self._set_status_key("status_running")

        # Populate compact inline disc-switch buttons inside the main window for multi-disc
        # installs (no floating swap popup covering the installer).
        self._populate_inline_disc_buttons(session.mounted_discs, session.active_disc_index)

        self._installer_tail.clear()
        self.wait_worker = ProcessWaitWorker(proc)
        self.wait_worker.log_line.connect(self._on_installer_log)
        self.wait_worker.finished_code.connect(self._on_installer_finished)
        self._track_worker(self.wait_worker)
        self.wait_worker.start()

    def _on_installer_log(self, line: str) -> None:
        self.append_log(line)
        self._installer_tail.append(line)
        if len(self._installer_tail) > 15:
            del self._installer_tail[:-15]

    def _bring_to_front(self) -> None:
        if self.isMinimized():
            self.showMaximized()
        self.raise_()
        self.activateWindow()

    def _clear_inline_disc_buttons(self) -> None:
        while self._inline_disc_layout.count():
            item = self._inline_disc_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        self._inline_disc_buttons.clear()
        self.inline_disc_bar.setVisible(False)

    def _populate_inline_disc_buttons(self, discs: list[MountedDisc], active_idx: int = 1) -> None:
        self._clear_inline_disc_buttons()
        if len(discs) < 2:
            return
        for md in discs:
            btn = QPushButton()
            btn.setToolTip(f"{md.image.display_name}")
            btn.clicked.connect(lambda _checked=False, idx=md.index: self._on_swap_disc(idx))
            self._inline_disc_layout.addWidget(btn, 1)
            self._inline_disc_buttons[md.index] = btn
        self._update_inline_disc_buttons(discs, active_idx)
        self.inline_disc_bar.setVisible(True)

    def _update_inline_disc_buttons(self, discs: list[MountedDisc], active_idx: int) -> None:
        for md in discs:
            btn = self._inline_disc_buttons.get(md.index)
            if btn is None:
                continue
            is_active = md.index == active_idx
            btn.setProperty("activeDisc", is_active)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
            base = tr("overlay_disc_btn", idx=md.index, label=md.volume_label)
            btn.setText((tr("overlay_disc_active") + base) if is_active else base)

    def _on_swap_disc(self, disc_index: int) -> None:
        if self.active_session is None:
            return
        try:
            self.active_session.swap_disc(disc_index)
            self._update_inline_disc_buttons(self.active_session.mounted_discs, disc_index)
        except Exception as exc:
            QMessageBox.warning(self, tr("dlg_swap_failed_title"), str(exc))

    def _on_terminate_installer(self) -> None:
        if self.active_session is None:
            return
        reply = QMessageBox.question(
            self, tr("dlg_confirm_stop_title"), tr("dlg_confirm_stop_msg")
        )
        if reply == QMessageBox.StandardButton.Yes and self.active_session is not None:
            self._user_terminated_installer = True
            self.btn_inline_stop.setEnabled(False)
            for disc_btn in self._inline_disc_buttons.values():
                disc_btn.setEnabled(False)
            self.active_session.terminate_installer()

    def _abort_session(self) -> None:
        try:
            if self.active_session is not None:
                self.active_session.cleanup()
        finally:
            self.active_session = None
            self._set_status_key("status_cancelled")
            self._set_busy(False)

    def _on_installer_finished(self, return_code: int) -> None:
        self.running_bar.setVisible(False)
        self._clear_inline_disc_buttons()
        self.append_log(tr("log_installer_exited", code=return_code))
        self._set_status_key("status_scanning")
        self._bring_to_front()

        session = self.active_session
        if session is None or session.pfx is None:
            self._set_status_key("status_ready")
            self._set_busy(False)
            return

        candidates, reg_count = session.scan_installed_executables()
        if self._user_terminated_installer and not candidates:
            self._user_terminated_installer = False
            session.cleanup()
            self.active_session = None
            self._set_status_key("status_cancelled")
            self._set_busy(False)
            return
        self._user_terminated_installer = False
        if return_code != 0 and not candidates:
            tail = "\n".join(self._installer_tail[-12:]) or "-"
            session.cleanup()
            self.active_session = None
            self._set_status_key("status_failed")
            self._set_busy(False)
            QMessageBox.critical(
                self,
                tr("dlg_installer_failed_title"),
                tr("dlg_installer_failed_msg", code=return_code, tail=tail),
            )
            return
        steam_users = discover_steam_user_ids(session.config.steam_root)
        steam_running = is_steam_running()
        volume_label = session.mounted_discs[0].volume_label if session.mounted_discs else ""
        picker = ExecutablePickerDialog(
            session.config.game_name,
            session.config.save_dir,
            candidates,
            session.pfx / "drive_c",
            reg_count,
            steam_users,
            steam_running,
            volume_label=volume_label,
            on_detach_worker=self._track_worker,
            parent=self,
        )
        try:
            accepted = picker.exec() == QDialog.DialogCode.Accepted and picker.selected_exe is not None
            selected_exe = picker.selected_exe
            picked_uid = picker.combo_uid.currentText() if accepted else None
            picked_match = picker.chosen_match
            picked_steam_name = picker.steam_app_name
        finally:
            picker.deleteLater()

        if accepted and selected_exe is not None:
            add_steam = bool(steam_users)
            uid = picked_uid if add_steam else None
            restart_steam = self._confirm_steam_restart() if add_steam else False
            effective_match = picked_match
            if (
                effective_match is None
                and self._selected_match is not None
                and self._selected_match.official_title.strip().lower()
                == picked_steam_name.strip().lower()
            ):
                effective_match = self._selected_match
            if picked_match is not None:
                self._selected_match = picked_match
            cached_cover: Path | None = None
            if effective_match is not None:
                for cand_url in effective_match.ordered_cover_urls():
                    for key_u in (cand_url, f"portrait_crop:{cand_url}"):
                        cand_cover = cover_cache_path(key_u)
                        if cand_cover.is_file() and cand_cover.stat().st_size > 0:
                            cached_cover = cand_cover
                            break
                    if cached_cover is not None:
                        break
            match_snapshot = copy.deepcopy(effective_match) if effective_match is not None else None
            self._set_status_key("status_moving")
            self.finalize_worker = FinalizeWorker(
                session,
                selected_exe,
                add_steam,
                uid,
                restart_steam=restart_steam,
                steam_app_name=picked_steam_name,
                title_match=match_snapshot,
                cover_portrait_path=cached_cover,
            )
            self.finalize_worker.completed.connect(self._on_finalized)
            self.finalize_worker.failed.connect(self._on_finalize_failed)
            self._track_worker(self.finalize_worker)
            self.finalize_worker.start()
            return

        try:
            session.cleanup()
        finally:
            self.active_session = None
            self._set_status_key("status_ready")
            self._set_busy(False)

    def _confirm_steam_restart(self) -> bool:
        """Ask whether to restart Steam when Steam is currently running."""
        if not is_steam_running():
            return False
        reply = QMessageBox.question(
            self,
            tr("dlg_steam_restart_title"),
            tr("dlg_steam_restart_msg"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        return reply == QMessageBox.StandardButton.Yes

    @staticmethod
    def _format_steam_done_suffix(restarted_steam: bool) -> str:
        if restarted_steam:
            return tr("finish_steam_restarted_note")
        if is_steam_running():
            return tr("finish_steam_running_warn")
        return tr("finish_steam_stopped_hint")

    def _on_finalized(self, record: ManagedGame, restarted_steam: bool) -> None:
        if self.active_session is not None:
            self.active_session.cleanup()
            self.active_session = None
        if apply_title_match_metadata(record, self._selected_match):
            self.library.upsert(record)
        self._refresh_library_table()
        self._set_status_key("status_ready")
        self._set_busy(False)

        msg = tr(
            "finish_summary",
            name=record.name,
            game_dir=record.game_dir or record.compat_dir,
            exe=record.exe_path,
        )
        if record.steam_appid is not None:
            msg += tr("finish_steam_added", appid=record.steam_appid)
            msg += self._format_steam_done_suffix(restarted_steam)
        QMessageBox.information(self, tr("dlg_done_title"), msg)

    def _on_finalize_failed(self, err: str) -> None:
        if self.active_session is not None:
            self.active_session.cleanup()
            self.active_session = None
        self._set_status_key("status_failed")
        self._set_busy(False)
        QMessageBox.critical(self, tr("dlg_save_failed_title"), err)

    # --- Library tab ---

    def _open_game_settings_dialog(self, dialog_parent: QWidget | None = None) -> None:
        dlg = GameSettingsDialog(dialog_parent or self)
        try:
            if dlg.exec() == QDialog.DialogCode.Accepted:
                self._game_settings = dlg.saved_settings
        finally:
            dlg.deleteLater()

    def _on_proton_download_finished(
        self, installed: int, skipped: int, failed: int, cancelled: bool
    ) -> None:
        self._refresh_protons()
        if cancelled:
            return
        if installed == 0 and failed == 0 and skipped > 0:
            self._on_lib_status(tr("pdl_all_skipped_status"))
        else:
            self._on_lib_status(
                tr(
                    "pdl_all_done_status",
                    installed=installed,
                    skipped=skipped,
                    failed=failed,
                )
            )

    def _lib_proton_settings(self) -> None:
        game = self._selected_game()
        if game is None:
            return
        self._refresh_protons()
        dlg = ProtonSettingsDialog(
            game,
            self.proton_tools,
            self,
            download_manager=self._proton_dl_manager,
        )
        try:
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            chosen_proton = dlg.chosen_proton
        finally:
            dlg.deleteLater()

        def _apply_proton(g: ManagedGame) -> bool:
            g.proton_compat_name = chosen_proton
            return True

        try:
            updated_game = self.library.update_game(game.game_id, _apply_proton) or game
        except OSError as exc:
            QMessageBox.critical(self, tr("dlg_save_failed_title"), str(exc))
            return
        card = self._lib_cards_by_id.get(updated_game.game_id)
        if card is not None:
            card.update_game(updated_game)
        if (
            self._current_detail_game is not None
            and self._current_detail_game.game_id == updated_game.game_id
        ):
            self._current_detail_game = updated_game
            self._populate_game_detail(updated_game)

        if updated_game.steam_appid is not None:
            aid = updated_game.steam_appid
            g_name = updated_game.title_for(get_language())
            proton_label = chosen_proton or tr("ps_proton_auto")

            def _sync_compat() -> tuple[bool, bool, str]:
                live_ok, wrote_vdf = ensure_live_steam_compat_tool(aid, chosen_proton)
                return live_ok, wrote_vdf, ""

            worker = _SteamLiveSyncWorker(_sync_compat)
            worker.synced.connect(
                lambda live_ok, _wrote, _det, nm=g_name, pl=proton_label: self._on_lib_status(
                    tr("ps_synced_live" if live_ok else "ps_synced_vdf", name=nm, proton=pl)
                )
            )
            self._track_worker(worker)
            worker.start()

    def _open_env_dialog(self) -> None:
        dlg = EnvironmentDialog(
            self,
            on_export_log=self._export_log,
            on_language_changed=self._on_language_changed,
            on_metadata_source_changed=self._on_metadata_source_changed,
        )
        try:
            dlg.exec()
        finally:
            dlg.deleteLater()
        self._refresh_protons()

    def _on_metadata_source_changed(self, _source: str) -> None:
        self._cover_fetched_keys.clear()
        self._refresh_library_table()

    def _on_card_hovered(self, card: _GameCoverCard) -> None:
        self._hover_hide_timer.stop()
        self._hover_show_timer.stop()
        if self._hover_card is not card or self._hover_popup.isVisible():
            self._hover_popup.hide_preview()
        self._hover_card = card
        self._hover_show_timer.start()

    def _on_card_unhovered(self, card: _GameCoverCard) -> None:
        if self._hover_card is card or self._hover_popup.isVisible():
            self._hide_hover_preview()

    def _refresh_steam_playtime_async(self, *, force: bool = False) -> None:
        if self._closing or _is_worker_running(self._playtime_worker):
            return
        now = time.monotonic()
        if not force and self._steam_playtime_map and (now - self._steam_playtime_loaded_at) < 15.0:
            return
        appids = [g.steam_appid for g in self.library.list_games() if g.steam_appid is not None]
        if not appids:
            return
        worker = _PlaytimeRefreshWorker(appids)
        worker.loaded.connect(self._on_steam_playtime_loaded)
        self._playtime_worker = worker
        self._track_worker(worker)
        worker.start()

    def _on_steam_playtime_loaded(self, data: object) -> None:
        self._playtime_worker = None
        if isinstance(data, dict):
            self._steam_playtime_map = data
            self._steam_playtime_loaded_at = time.monotonic()

    def _start_background_library_discovery(self) -> None:
        if self._closing or _is_worker_running(self._discover_worker):
            return
        default_tool = self._default_proton()
        default_proton = default_tool.compat_name if default_tool is not None else ""
        worker = _LibraryDiscoverWorker(self.library, default_proton)
        worker.discovered.connect(self._on_background_library_discovered)
        self._discover_worker = worker
        self._track_worker(worker)
        worker.start()

    def _on_background_library_discovered(self, discovered: object) -> None:
        self._discover_worker = None
        if self._closing or not isinstance(discovered, list) or not discovered:
            return
        self.append_log(
            tr("log_lib_auto_discovered", count=len(discovered), path=default_prefixes_dir())
        )
        self._refresh_library_table(run_discovery=False)

    def _get_steam_playtime_map(self, *, force: bool = False) -> dict[int, SteamPlaytimeInfo]:
        now = time.monotonic()
        if not self._steam_playtime_map:
            try:
                self._steam_playtime_map = read_steam_playtime_map()
                self._steam_playtime_loaded_at = now
            except Exception:
                pass
        if force or (now - self._steam_playtime_loaded_at) >= 15.0:
            self._refresh_steam_playtime_async(force=force)
        return self._steam_playtime_map

    def _on_local_playtime_recorded(
        self, game_id: str, elapsed_seconds: int, finished_ts: int
    ) -> None:
        if elapsed_seconds <= 0:
            return

        def _record(g: ManagedGame) -> bool:
            g.record_local_session(elapsed_seconds, finished_ts=finished_ts)
            return True

        record = self.library.update_game(game_id, _record)
        if record is None:
            return
        self.append_log(
            f"[Playtime] Local session recorded for {record.name}: +{elapsed_seconds}s "
            f"(local_total={record.local_playtime_minutes}m)"
        )
        card = self._lib_cards_by_id.get(game_id)
        if card is not None:
            card.game = record
        if self._current_detail_game is not None and self._current_detail_game.game_id == game_id:
            self._current_detail_game = record

    def _display_cover_path(self, game_id: str, raw_path: str) -> str:
        return self._cover_upscaler.resolve_or_enqueue(game_id, raw_path)

    def _on_cover_upscaled(self, game_id: str, upscaled_path: str) -> None:
        card = self._lib_cards_by_id.get(game_id)
        if card is not None:
            card.art.set_image_path(upscaled_path)
        if self._current_detail_game is not None and self._current_detail_game.game_id == game_id:
            self.detail_banner.set_image_path(
                upscaled_path, placeholder=self._current_detail_game.title_for(get_language())
            )

    def _show_hover_preview(self) -> None:
        card = self._hover_card
        if (
            card is None
            or not self.isActiveWindow()
            or self.pages.currentIndex() != 1
            or self.library_pages.currentIndex() != 0
            or not card.isVisible()
            or not card.underMouse()
        ):
            self._hide_hover_preview()
            return
        use_local_pt = (
            not card.game.is_native_steam_game
            and self._game_settings.launch_mode == LAUNCH_MODE_LOCAL
        )
        pt: SteamPlaytimeInfo | None = None
        if not use_local_pt:
            pt_map = self._get_steam_playtime_map()
            pt = (
                pt_map.get(card.game.steam_appid & 0xFFFFFFFF)
                if card.game.steam_appid is not None
                else None
            )
        disp_cover = self._display_cover_path(
            card.game.game_id, card.game.cover_for(get_language())
        )
        self._hover_popup.show_for_card(
            card,
            card.game,
            pt,
            cover_path_override=disp_cover,
            use_local_playtime=use_local_pt,
        )

    def _hide_hover_preview(self, *, immediate: bool = False) -> None:
        self._hover_show_timer.stop()
        self._hover_hide_timer.stop()
        self._hover_card = None
        self._hover_popup.hide_preview(immediate=immediate)

    def _on_card_context_menu(self, game: ManagedGame, global_pos: QPoint) -> None:
        self._hide_hover_preview(immediate=True)
        self._context_target_game = game
        self._lib_more_menu.setMinimumWidth(0)
        self._lib_more_menu.setMaximumWidth(16777215)
        try:
            self._lib_more_menu.exec(global_pos)
        finally:
            self._context_target_game = None

    def _refresh_library_table(self, *, run_discovery: bool = True) -> None:
        self._hide_hover_preview(immediate=True)
        self._refresh_steam_playtime_async(force=True)
        if run_discovery:
            default_tool = self._default_proton()
            default_proton = default_tool.compat_name if default_tool is not None else ""
            discovered = self.library.discover_installed_games(default_proton=default_proton)
            if discovered:
                self.append_log(
                    tr("log_lib_auto_discovered", count=len(discovered), path=default_prefixes_dir())
                )
        games = self.library.list_games()
        cards: list[_GameCoverCard] = []
        self._lib_cards_by_id = {}
        for g in games:
            card = _GameCoverCard(g, cover_resolver=self._display_cover_path)
            card.clicked.connect(self._open_game_detail)
            card.hovered.connect(self._on_card_hovered)
            card.unhovered.connect(self._on_card_unhovered)
            card.context_menu_requested.connect(self._on_card_context_menu)
            cards.append(card)
            self._lib_cards_by_id[g.game_id] = card
        self.cover_grid.set_cards(cards)

        cur_lang = get_language()
        for g in games:
            if g.description and cur_lang != "en" and not g.description_for(cur_lang, strict=True):
                cached = get_cached_description(g.description, cur_lang)
                if cached:
                    g.descriptions.setdefault("en", g.description)
                    g.descriptions[cur_lang] = cached

                    def _hydrate(rec: ManagedGame, c_desc: str = cached, lang_code: str = cur_lang) -> bool:
                        if rec.description:
                            rec.descriptions.setdefault("en", rec.description)
                        rec.descriptions[lang_code] = c_desc
                        return True

                    self.library.update_game(g.game_id, _hydrate)

        missing_covers = [
            g
            for g in games
            if _game_needs_metadata_refresh(g, cur_lang)
            and (g.game_id, cur_lang) not in self._cover_fetched_keys
        ]
        if missing_covers:
            self._start_library_cover_fetch(missing_covers)

        if self._current_detail_game is not None:
            updated = next((g for g in games if g.game_id == self._current_detail_game.game_id), None)
            if updated is not None:
                self._populate_game_detail(updated)
            else:
                self._lib_back_to_grid()

        if games and not self._initial_proton_sync_done:
            self._initial_proton_sync_done = True
            self._trigger_proton_dir_sync(games, min_age_seconds=0.0)
        self._sync_header_visibility()

    def _start_library_cover_fetch(
        self,
        games: list[ManagedGame],
        *,
        priority_game_id: str | None = None,
    ) -> None:
        if self._closing:
            return
        if _is_worker_running(self._lib_cover_worker):
            if priority_game_id and self._lib_cover_worker is not None:
                target_g = next((g for g in games if g.game_id == priority_game_id), None)
                if target_g is not None:
                    self._lib_cover_worker.prioritize_game(target_g)
            self._pending_cover_refresh = True
            return
        self._pending_cover_refresh = False
        cur_lang = get_language()
        for g in games:
            self._cover_fetched_keys.add((g.game_id, cur_lang))
        eff_prio = priority_game_id or (
            self._current_detail_game.game_id if self._current_detail_game is not None else None
        )
        worker = _LibraryCoverWorker(games, lang=cur_lang, priority_game_id=eff_prio)
        worker.metadata_ready.connect(self._on_library_metadata_ready)
        worker.finished.connect(self._on_library_cover_worker_finished)
        self._lib_cover_worker = worker
        self._track_worker(worker)
        worker.start()

    def _prioritize_game_metadata(self, game: ManagedGame) -> None:
        """Immediately prioritize metadata, synopsis, and cover upscaling for the opened detail game."""
        self._cover_upscaler.prioritize(game.game_id)
        cur_lang = get_language()
        if _is_worker_running(self._lib_cover_worker) and self._lib_cover_worker is not None:
            self._cover_fetched_keys.add((game.game_id, cur_lang))
            self._lib_cover_worker.prioritize_game(game)
        elif _game_needs_metadata_refresh(game, cur_lang):
            self._start_library_cover_fetch([game], priority_game_id=game.game_id)

    def _on_library_cover_worker_finished(self) -> None:
        self._lib_cover_worker = None
        if self._closing:
            return
        if self._pending_cover_refresh:
            self._pending_cover_refresh = False
            cur_lang = get_language()
            missing = [
                g
                for g in self.library.list_games()
                if _game_needs_metadata_refresh(g, cur_lang)
                and (g.game_id, cur_lang) not in self._cover_fetched_keys
            ]
            if missing:
                self._start_library_cover_fetch(missing)
                return
        if (
            self._current_detail_game is not None
            and self._txt_detail_desc.toPlainText() == tr("meta_desc_loading")
        ):
            self._populate_game_detail(self._current_detail_game)

    def _on_library_metadata_ready(
        self,
        game_id: str,
        portrait_path: str,
        released: str,
        developer: str,
        description: str,
        lang: str,
        localized_desc: str,
        titles_map: object,
        developers_map: object,
        preview_images: object = None,
    ) -> None:
        def _apply_meta(g: ManagedGame) -> bool:
            upgrading = g.meta_version < CURRENT_META_VERSION
            if portrait_path and not _has_preserved_steam_cover(g):
                if upgrading or not (g.cover_portrait and Path(g.cover_portrait).is_file()):
                    g.cover_portrait = portrait_path
                if upgrading:
                    g.covers_by_lang = {lang: portrait_path} if lang else {}
                elif lang:
                    g.covers_by_lang[lang] = portrait_path
            if released:
                g.released = released
            if developer:
                g.developer = developer
            if isinstance(titles_map, dict):
                for lk, tv in titles_map.items():
                    if isinstance(lk, str) and isinstance(tv, str) and tv.strip():
                        g.titles[lk] = tv.strip()
            if isinstance(developers_map, dict):
                for lk, dv in developers_map.items():
                    if isinstance(lk, str) and isinstance(dv, str) and dv.strip():
                        g.developers[lk] = dv.strip()
            if isinstance(preview_images, list):
                valid_previews = [
                    p.strip()
                    for p in preview_images
                    if isinstance(p, str) and p.strip() and Path(p.strip()).is_file()
                ]
                if valid_previews:
                    g.preview_images = valid_previews
            if description and text_matches_language(description, "en"):
                g.description = description
                g.descriptions["en"] = description
            if lang and localized_desc:
                if text_matches_language(localized_desc, lang):
                    g.descriptions[lang] = localized_desc
                else:
                    det_lang = detect_synopsis_language(localized_desc)
                    g.descriptions.setdefault(det_lang, localized_desc)
                    if det_lang == "en" and not g.description:
                        g.description = localized_desc
            if g.meta_version < CURRENT_META_VERSION:
                g.meta_version = CURRENT_META_VERSION
            return True

        target = self.library.update_game(game_id, _apply_meta)
        if target is None:
            return
        card = self._lib_cards_by_id.get(game_id)
        if card is not None:
            card.update_game(target)
            if self._hover_card is card and self._hover_popup.isVisible():
                if self._hover_popup._canvas.isVisible():
                    self._hover_popup.refresh_preview_images(target)
                elif target.valid_preview_images():
                    self._show_hover_preview()
        if self._current_detail_game is not None and self._current_detail_game.game_id == game_id:
            self._populate_game_detail(target)

    def _open_game_detail(self, game: ManagedGame) -> None:
        self._hide_hover_preview(immediate=True)
        target = next((g for g in self.library.list_games() if g.game_id == game.game_id), game)
        self._prioritize_game_metadata(target)
        self.pages.setCurrentIndex(1)
        self._populate_game_detail(target)
        self.library_pages.setCurrentIndex(1)
        self._sync_header_visibility()
        if not target.is_native_steam_game:
            self._trigger_proton_dir_sync([target], min_age_seconds=0.0)

    def _effective_proton_display(self, game: ManagedGame) -> str:
        tool = self._find_proton_for_game(game)
        if tool is not None:
            return tool.display_name
        return game.proton_compat_name or "-"

    def _populate_game_detail(self, game: ManagedGame) -> None:
        self._current_detail_game = game
        self._sync_launch_button_state()
        cur_lang = get_language()
        disp_title = game.title_for(cur_lang)
        portrait = self._display_cover_path(game.game_id, game.cover_for(cur_lang))
        self.detail_banner.set_image_path(portrait, placeholder=disp_title)
        self._detail_value_labels["name"].setText(disp_title or "-")
        self._detail_value_labels["released"].setText(game.released or tr("meta_unknown"))
        self._detail_value_labels["developer"].setText(
            game.developer_for(cur_lang) or tr("meta_unknown")
        )
        self._detail_value_labels["appid"].setText(str(game.steam_appid or "-"))
        self._detail_value_labels["proton"].setText(self._effective_proton_display(game))
        desc_text = game.description_for(cur_lang, strict=True)
        if not desc_text and game.description:
            cached = get_cached_description(game.description, cur_lang)
            if cached:
                game.descriptions[cur_lang] = cached
                desc_text = cached
        if (
            not desc_text
            and (game.game_id, cur_lang) in self._cover_fetched_keys
            and not _is_worker_running(self._lib_cover_worker)
        ):
            desc_text = game.description_for(cur_lang, strict=False)
        if desc_text:
            self._lbl_detail_desc_hdr.setVisible(True)
            self._txt_detail_desc.setVisible(True)
            _set_readable_desc_text(self._txt_detail_desc, desc_text, line_height_pct=158.0, para_gap=10.0)
        elif game.description or _is_worker_running(self._lib_cover_worker):
            self._lbl_detail_desc_hdr.setVisible(True)
            self._txt_detail_desc.setVisible(True)
            _set_readable_desc_text(
                self._txt_detail_desc, tr("meta_desc_loading"), line_height_pct=158.0, para_gap=10.0
            )
            if game.description and self._detail_desc_in_flight != (game.game_id, cur_lang):
                self._ensure_detail_description_localized(game, cur_lang)
        elif (game.game_id, cur_lang) not in self._cover_fetched_keys:
            self._lbl_detail_desc_hdr.setVisible(True)
            self._txt_detail_desc.setVisible(True)
            _set_readable_desc_text(
                self._txt_detail_desc, tr("meta_desc_loading"), line_height_pct=158.0, para_gap=10.0
            )
            self._start_library_cover_fetch([game], priority_game_id=game.game_id)
        else:
            self._lbl_detail_desc_hdr.setVisible(False)
            self._txt_detail_desc.setVisible(False)
            self._txt_detail_desc.setPlainText("")

    def _ensure_detail_description_localized(self, game: ManagedGame, lang: str) -> None:
        if self._closing:
            return
        self._detail_desc_in_flight = (game.game_id, lang)
        self._detail_desc_token += 1
        token = self._detail_desc_token
        worker = _DescriptionLocalizeWorker(
            game.description,
            lang,
            title=game.title_for(lang) or game.name,
            token=token,
            target_id=game.game_id,
        )
        worker.localized.connect(self._on_detail_description_localized)
        self._track_worker(worker)
        worker.start()

    def _on_detail_description_localized(self, token: int, game_id: str, lang: str, text: str) -> None:
        if self._detail_desc_in_flight == (game_id, lang):
            self._detail_desc_in_flight = None
        valid = bool(text and (lang == "en" or text_matches_language(text, lang)))
        updated: ManagedGame | None = None
        if valid:
            def _save_desc(g: ManagedGame) -> bool:
                if g.description:
                    g.descriptions.setdefault("en", g.description)
                g.descriptions[lang] = text
                return True

            updated = self.library.update_game(game_id, _save_desc)
            if updated is not None:
                card = self._lib_cards_by_id.get(game_id)
                if card is not None:
                    card.update_game(updated)
        if (
            token == self._detail_desc_token
            and self._current_detail_game is not None
            and self._current_detail_game.game_id == game_id
        ):
            if valid:
                if updated is not None:
                    self._current_detail_game = updated
                else:
                    self._current_detail_game.descriptions[lang] = text
                if get_language() == lang:
                    self._lbl_detail_desc_hdr.setVisible(True)
                    self._txt_detail_desc.setVisible(True)
                    _set_readable_desc_text(
                        self._txt_detail_desc, text, line_height_pct=158.0, para_gap=10.0
                    )
            elif get_language() == lang:
                self._lbl_detail_desc_hdr.setVisible(True)
                self._txt_detail_desc.setVisible(True)
                _set_readable_desc_text(
                    self._txt_detail_desc, tr("meta_desc_unavailable"), line_height_pct=158.0, para_gap=10.0
                )

    def _lib_back_to_grid(self) -> None:
        self._current_detail_game = None
        self.library_pages.setCurrentIndex(0)
        self._sync_header_visibility()

    def _selected_game(self) -> ManagedGame | None:
        return self._context_target_game or self._current_detail_game

    def _find_proton_for_game(self, game: ManagedGame) -> ProtonTool | None:
        wanted = (game.proton_compat_name or "").strip()
        if wanted:
            for t in self.proton_tools:
                if t.compat_name == wanted:
                    return t
        return self.proton_tools[0] if self.proton_tools else None

    def _sync_game_from_steam_shortcut(self, game: ManagedGame) -> tuple[ManagedGame, str]:
        """Sync `exe_path` (e.g. `cn.exe`) and launch locale from Steam's shortcuts.vdf before launch."""
        sc_exe, sc_locale = read_game_steam_shortcut_state(game)
        changed = False
        if sc_exe is not None and sc_exe.is_file():
            cur_exe = safe_resolve(Path(game.exe_path)) if game.exe_path else None
            if cur_exe != sc_exe:
                game.exe_path = str(sc_exe)
                changed = True
        if sc_exe is not None and not game.launch_locale and sc_locale:
            live_lo = (
                steam_cef_get_launch_options(game.steam_appid)
                if game.steam_appid is not None
                else None
            )
            if live_lo is None:
                eff_locale = sc_locale
                game.launch_locale = sc_locale
                game.japanese_locale = sc_locale == "ja_JP.UTF-8"
                changed = True
            else:
                eff_locale = game.launch_locale
        else:
            eff_locale = game.launch_locale
        if changed:
            def _sync_rec(g: ManagedGame) -> bool:
                g.exe_path = game.exe_path
                g.launch_locale = game.launch_locale
                g.japanese_locale = game.japanese_locale
                return True

            updated = self.library.update_game(game.game_id, _sync_rec)
            if updated is not None:
                game = updated
            if self._current_detail_game is not None and self._current_detail_game.game_id == game.game_id:
                self._current_detail_game = game
        return game, eff_locale

    def _track_worker(self, worker: QThread) -> None:
        if worker not in self._bg_workers:
            self._bg_workers.append(worker)

        def _cleanup(w: QThread = worker) -> None:
            if w in self._bg_workers:
                self._bg_workers.remove(w)
            for attr in (
                "_lib_cover_worker",
                "_proton_sync_worker",
                "_playtime_worker",
                "_discover_worker",
                "_steam_probe_worker",
                "prepare_worker",
                "wait_worker",
                "finalize_worker",
                "_import_worker",
                "_delete_worker",
                "_artwork_worker",
            ):
                if getattr(self, attr, None) is w:
                    setattr(self, attr, None)
            try:
                w.deleteLater()
            except RuntimeError:
                pass

        worker.finished.connect(_cleanup)
        try:
            if worker.isFinished():
                _cleanup()
        except RuntimeError:
            _cleanup()

    def _on_lib_status(self, text: str) -> None:
        self.append_log(text)
        short = text if len(text) <= 96 else text[:93] + "..."
        self.lbl_header_status.setText(short)
        self._status_hide_timer.start()

    def _clear_lib_status(self) -> None:
        self._status_hide_timer.stop()
        self.lbl_header_status.setText("")

    def _set_lib_import_enabled(self, enabled: bool) -> None:
        self.btn_lib_import.setEnabled(enabled)

    def _lib_import_game(self) -> None:
        self._hide_hover_preview()
        existing_steam_appids = {
            g.steam_appid
            for g in self.library.list_games()
            if g.is_native_steam_game and g.steam_appid is not None
        }
        dlg = AddGameDialog(existing_steam_appids, parent=self)
        try:
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            browse_local = dlg.browse_local
            selected_steam = list(dlg.selected_steam_games)
        finally:
            dlg.deleteLater()

        if browse_local:
            folder = open_dir_dialog(
                self, tr("import_pick_dir_title"), str(default_downloads_dir())
            )
            if folder:
                self._import_game_from_path(Path(folder))
            return

        if not selected_steam:
            return
        self._refresh_protons()
        default_tool = self._default_proton()
        default_proton = default_tool.compat_name if default_tool is not None else ""
        added_count = 0
        for sg in selected_steam:
            import_steam_game(self.library, sg, default_proton=default_proton)
            added_count += 1
        if added_count > 0:
            self._refresh_library_table()
            QMessageBox.information(
                self,
                tr("add_game_steam_done_title"),
                tr("add_game_steam_done_msg", count=added_count),
            )
            self.activateWindow()

    def _on_library_paths_dropped(self, paths: list[Path]) -> None:
        if not paths:
            return
        self._import_game_from_path(paths[0])

    def _import_game_from_path(self, path: Path) -> None:
        if _is_worker_running(self._import_worker):
            QMessageBox.information(self, tr("import_invalid_title"), tr("import_busy_msg"))
            return

        resolved = path.expanduser().resolve()
        preselected_exe: Path | None = None
        if resolved.is_file() and resolved.suffix.lower() == ".exe":
            source_dir = resolved.parent
            preselected_exe = resolved
        elif resolved.is_dir():
            source_dir = resolved
        else:
            QMessageBox.warning(self, tr("import_invalid_title"), tr("import_invalid_msg"))
            return

        dest_root = default_prefixes_dir().expanduser().resolve()
        if source_dir == dest_root or source_dir in dest_root.parents:
            QMessageBox.warning(self, tr("import_invalid_title"), tr("import_invalid_root"))
            return

        self._refresh_protons()
        proton = self._default_proton()
        if proton is None:
            QMessageBox.warning(self, tr("dlg_no_proton_title"), tr("dlg_no_proton_simple"))
            return

        candidates = scan_game_folder_executables(source_dir)
        if preselected_exe is not None:
            candidates = [c for c in candidates if c.exe_path != preselected_exe]
            candidates.insert(
                0,
                ExecutableCandidate(
                    exe_path=preselected_exe,
                    display_name=preselected_exe.stem,
                    source="new_exe",
                    score=200,
                ),
            )

        default_name = source_dir.name
        preview_dest = (
            source_dir
            if source_dir.parent == dest_root
            else dest_root / safe_folder_name(default_name)
        )
        steam_users = discover_steam_user_ids()
        steam_running = is_steam_running()
        picker = ExecutablePickerDialog(
            default_name,
            preview_dest,
            candidates,
            source_dir,
            0,
            steam_users,
            steam_running,
            on_detach_worker=self._track_worker,
            parent=self,
        )
        try:
            if picker.exec() != QDialog.DialogCode.Accepted or picker.selected_exe is None:
                return
            chosen_exe = picker.selected_exe
            chosen_name = picker.steam_app_name.strip() or default_name
            picked_uid = picker.combo_uid.currentText()
            picked_match = copy.deepcopy(picker.chosen_match) if picker.chosen_match is not None else None
        finally:
            picker.deleteLater()

        add_steam = bool(steam_users)
        uid = picked_uid if add_steam else None
        restart_steam = self._confirm_steam_restart() if add_steam else False
        target_preview = (
            source_dir
            if source_dir.parent == dest_root
            else dest_root / safe_folder_name(chosen_name)
        )
        self._set_lib_import_enabled(False)
        self._on_lib_status(
            tr("import_progress_msg", name=chosen_name, dest=target_preview)
        )
        worker = _ImportGameWorker(
            source_dir,
            chosen_exe,
            display_name=chosen_name,
            proton=proton,
            add_to_steam=add_steam,
            steam_uid=uid,
            restart_steam=restart_steam,
            library=self.library,
            title_match=picked_match,
        )
        worker.log_line.connect(self._on_lib_status)
        worker.completed.connect(self._on_import_completed)
        worker.failed.connect(self._on_import_failed)
        self._import_worker = worker
        self._track_worker(worker)
        worker.start()

    def _on_import_completed(self, record: ManagedGame, restarted_steam: bool) -> None:
        self._import_worker = None
        self._set_lib_import_enabled(True)
        self._clear_lib_status()
        self._refresh_library_table()
        msg = tr(
            "import_done_summary",
            name=record.name,
            game_dir=record.game_dir or record.compat_dir,
            exe=record.exe_path,
        )
        if record.steam_appid is not None:
            msg += tr("import_steam_added", appid=record.steam_appid)
            msg += self._format_steam_done_suffix(restarted_steam)
        QMessageBox.information(self, tr("dlg_done_title"), msg)

    def _on_import_failed(self, err: str) -> None:
        self._import_worker = None
        self._set_lib_import_enabled(True)
        self._clear_lib_status()
        QMessageBox.critical(self, tr("import_fail_title"), err)

    def _on_steam_launch_appid_updated(self, game_id: str, new_appid: int) -> None:
        def _save_appid(g: ManagedGame) -> bool:
            g.steam_appid = new_appid
            return True

        updated = self.library.update_game(game_id, _save_appid)
        if updated is not None:
            card = self._lib_cards_by_id.get(game_id)
            if card is not None:
                card.update_game(updated)
            if (
                self._current_detail_game is not None
                and self._current_detail_game.game_id == game_id
            ):
                self._current_detail_game = updated
                self._populate_game_detail(updated)

    def _prompt_launch_mode(self, *, first_launch: bool) -> str | None:
        self._game_settings = load_game_settings()
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("launch_settings_title"))
        dlg.setMinimumWidth(420)
        vbox = QVBoxLayout(dlg)
        vbox.setContentsMargins(20, 20, 20, 20)
        vbox.setSpacing(12)

        lbl = QLabel(
            tr("launch_settings_prompt") if first_launch else tr("launch_settings_desc")
        )
        lbl.setWordWrap(True)
        vbox.addWidget(lbl)

        mode_row = QHBoxLayout()
        mode_row.setContentsMargins(0, 0, 0, 0)
        mode_row.setSpacing(12)
        mode_row.addWidget(make_form_key_label(tr("lo_row_launch_mode")), 0)
        combo_mode = CleanComboBox()
        combo_mode.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        combo_mode.addItem(tr("launch_mode_steam"), LAUNCH_MODE_STEAM)
        combo_mode.addItem(tr("launch_mode_local"), LAUNCH_MODE_LOCAL)
        combo_mode.setCurrentIndex(1 if self._game_settings.launch_mode == LAUNCH_MODE_LOCAL else 0)
        mode_row.addWidget(combo_mode, 1)
        vbox.addLayout(mode_row)

        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        vbox.addWidget(btns)

        if dlg.exec() != int(QDialog.DialogCode.Accepted):
            return None
        return (
            LAUNCH_MODE_LOCAL
            if str(combo_mode.currentData() or "") == LAUNCH_MODE_LOCAL
            else LAUNCH_MODE_STEAM
        )

    def _sync_launch_button_state(self) -> None:
        """Render green Launch Game or blue Running based on the active detail game's live state."""
        cur = self._current_detail_game
        running = bool(cur is not None and cur.game_id in self._running_game_ids)
        self.btn_lib_launch.setText(tr("btn_lib_running" if running else "btn_lib_launch"))
        if self.btn_lib_launch.property("running") != running:
            self.btn_lib_launch.setProperty("running", running)
            style = self.btn_lib_launch.style()
            if style is not None:
                style.unpolish(self.btn_lib_launch)
                style.polish(self.btn_lib_launch)
            self.btn_lib_launch.update()

    def _mark_game_running(self, game_id: str) -> None:
        self._running_game_ids.add(game_id)
        self._sync_launch_button_state()

    def _clear_game_running(self, game_id: str) -> None:
        self._running_game_ids.discard(game_id)
        self._steam_running_watches.pop(game_id, None)
        if not self._steam_running_watches:
            self._steam_watch_timer.stop()
        self._sync_launch_button_state()

    def _on_steam_game_launched(self, game_id: str, steam_appid: int, exe_name: str) -> None:
        self._steam_running_watches[game_id] = {
            "appid": steam_appid,
            "exe_name": exe_name,
            "started_at": time.monotonic(),
            "seen_running": False,
            "miss_count": 0,
        }
        if not self._steam_watch_timer.isActive():
            self._steam_watch_timer.start()

    def _poll_steam_running_games(self) -> None:
        if self._closing or not self._steam_running_watches:
            self._steam_watch_timer.stop()
            return
        if _is_worker_running(self._steam_probe_worker):
            return
        targets = [
            (gid, int(info["appid"]) if info.get("appid") is not None else None, str(info.get("exe_name") or ""))
            for gid, info in list(self._steam_running_watches.items())
        ]
        worker = _SteamRunningProbeWorker(targets)
        worker.statuses.connect(self._on_steam_running_statuses)
        self._steam_probe_worker = worker
        self._track_worker(worker)
        worker.start()

    def _on_steam_running_statuses(self, statuses: object) -> None:
        self._steam_probe_worker = None
        if self._closing or not isinstance(statuses, dict):
            return
        now = time.monotonic()
        finished_ids: list[str] = []
        for gid, alive in statuses.items():
            info = self._steam_running_watches.get(gid)
            if info is None:
                continue
            if alive:
                info["seen_running"] = True
                info["miss_count"] = 0
                continue
            if info.get("seen_running"):
                misses = int(info.get("miss_count") or 0) + 1
                info["miss_count"] = misses
                if misses >= 2:
                    finished_ids.append(gid)
            else:
                started_at = float(info.get("started_at") or now)
                if (now - started_at) >= 25.0:
                    finished_ids.append(gid)
        if finished_ids:
            for gid in finished_ids:
                self._clear_game_running(gid)
            self._refresh_steam_playtime_async(force=True)

    def _lib_launch_settings(self) -> None:
        game = self._selected_game()
        if game is None:
            return
        self._game_settings = load_game_settings()
        initial_locale = game.launch_locale or read_game_steam_launch_locale(game)
        dlg = LaunchOptionsDialog(
            game,
            initial_launch_mode=self._game_settings.launch_mode,
            initial_locale=initial_locale,
            on_open_winetricks=lambda parent_dlg, g=game: self._open_winetricks_for_game(
                g, parent_dlg
            ),
            parent=self,
        )
        try:
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            chosen_mode = dlg.selected_launch_mode
            chosen_locale = dlg.selected_locale
            chosen_wined3d = dlg.selected_wined3d
            chosen_custom = dlg.selected_custom
        finally:
            dlg.deleteLater()

        self._game_settings = load_game_settings()
        self._game_settings.launch_mode = chosen_mode
        self._game_settings = save_game_settings(self._game_settings)

        def _apply_opts(g: ManagedGame) -> bool:
            g.launch_locale = chosen_locale
            g.japanese_locale = chosen_locale == "ja_JP.UTF-8"
            g.cunny_wined3d = chosen_wined3d
            g.custom_launch_options = chosen_custom
            return True

        try:
            updated_game = self.library.update_game(game.game_id, _apply_opts) or game
        except OSError as exc:
            QMessageBox.critical(self, tr("dlg_save_failed_title"), str(exc))
            return
        card = self._lib_cards_by_id.get(updated_game.game_id)
        if card is not None:
            card.update_game(updated_game)
        if (
            self._current_detail_game is not None
            and self._current_detail_game.game_id == updated_game.game_id
        ):
            self._current_detail_game = updated_game

        # Ensure the Steam wrapper script is up to date (reads launch_locale & custom options live too).
        launcher = ensure_cunny_steam_launcher()
        disp_name = updated_game.title_for(get_language())
        if updated_game.steam_appid is not None:
            aid = updated_game.steam_appid
            is_native = updated_game.is_native_steam_game
            gid = updated_game.game_id

            def _sync_lo() -> tuple[bool, bool, str]:
                live_ok, wrote_vdf, final_lo = ensure_live_steam_game_launch_options(
                    aid,
                    is_native_steam=is_native,
                    launcher_path=launcher,
                    game_id=gid,
                    launch_locale=chosen_locale,
                    wined3d_mode=chosen_wined3d,
                    custom_launch_options=chosen_custom,
                )
                return live_ok, wrote_vdf, final_lo

            worker = _SteamLiveSyncWorker(_sync_lo)
            worker.synced.connect(
                lambda live_ok, _wrote, _lo, nm=disp_name: self._on_lib_status(
                    tr("lo_saved_live" if live_ok else "lo_saved_local", name=nm)
                )
            )
            self._track_worker(worker)
            worker.start()
        else:
            self._on_lib_status(tr("lo_saved_local", name=disp_name))

    def _lib_launch_game(self) -> None:
        game = self._selected_game()
        if game is None or game.game_id in self._running_game_ids:
            return
        self._game_settings = load_game_settings()
        if not game.is_native_steam_game and self._game_settings.launch_mode not in (
            LAUNCH_MODE_STEAM,
            LAUNCH_MODE_LOCAL,
        ):
            chosen = self._prompt_launch_mode(first_launch=True)
            if chosen is None:
                return
            self._game_settings.launch_mode = chosen
            self._game_settings = save_game_settings(self._game_settings)
            mode_label = tr("launch_mode_local" if chosen == LAUNCH_MODE_LOCAL else "launch_mode_steam")
            self._on_lib_status(tr("launch_settings_saved", mode=mode_label))

        self._refresh_protons()
        effective_cunny = resolve_effective_cunny_settings(self._game_settings, game)
        if effective_cunny.upscaling_enabled and not ensure_cunny_runtime().ready:
            QMessageBox.warning(
                self,
                tr("gs_title"),
                tr("gs_launch_missing_runtime"),
            )
            return

        proton = self._find_proton_for_game(game)
        eff_locale = game.launch_locale
        if not game.is_native_steam_game:
            sync_proton_dir_changes_to_game_dir(game, log=self.append_log)
            game, eff_locale = self._sync_game_from_steam_shortcut(game)
            exe = Path(game.exe_path) if game.exe_path else Path("")
            if not game.exe_path or not exe.is_file():
                QMessageBox.warning(
                    self, tr("lib_exe_missing_title"), tr("lib_exe_missing_msg", path=exe)
                )
                return

        if not game.is_native_steam_game and self._game_settings.launch_mode == LAUNCH_MODE_LOCAL:
            if proton is None:
                QMessageBox.warning(self, tr("dlg_no_proton_title"), tr("dlg_no_proton_simple"))
                return
            exe = Path(game.exe_path) if game.exe_path else Path("")
            if not game.exe_path or not exe.is_file():
                QMessageBox.warning(
                    self, tr("lib_exe_missing_title"), tr("lib_exe_missing_msg", path=exe)
                )
                return
            self._mark_game_running(game.game_id)
            local_worker = _TestLaunchWorker(
                game,
                proton,
                effective_cunny=effective_cunny,
                launch_locale=eff_locale,
            )
            local_worker.status_line.connect(self._on_lib_status)
            local_worker.playtime_recorded.connect(self._on_local_playtime_recorded)
            local_worker.launch_error.connect(
                lambda msg: QMessageBox.warning(self, tr("gs_title"), msg)
            )
            local_worker.finished.connect(
                lambda gid=game.game_id: self._clear_game_running(gid)
            )
            self._track_worker(local_worker)
            local_worker.start()
            return

        if game.is_native_steam_game:
            if game.steam_appid is None:
                QMessageBox.warning(
                    self,
                    tr("steam_launch_failed_title"),
                    tr("steam_launch_no_appid", name=game.name),
                )
                return
        else:
            shortcuts = read_steam_shortcuts()
            matched_sc = (
                next((sc for sc in shortcuts if sc.appid == (game.steam_appid & 0xFFFFFFFF)), None)
                if game.steam_appid is not None
                else None
            )
            if matched_sc is None and proton is None:
                QMessageBox.warning(self, tr("dlg_no_proton_title"), tr("dlg_no_proton_simple"))
                return

        self._mark_game_running(game.game_id)
        worker = _SteamLaunchWorker(
            game,
            proton=proton,
            effective_cunny=effective_cunny,
        )
        worker.status_line.connect(self._on_lib_status)
        worker.appid_updated.connect(self._on_steam_launch_appid_updated)
        worker.launched_steam.connect(self._on_steam_game_launched)
        worker.launch_failed.connect(self._clear_game_running)
        worker.launch_error.connect(
            lambda msg: QMessageBox.warning(self, tr("steam_launch_failed_title"), msg)
        )
        self._track_worker(worker)
        worker.start()

    def _lib_cunny_settings(self) -> None:
        game = self._selected_game()
        if game is None:
            return
        dlg = GameCunnyDialog(game, self, on_open_global=self._open_game_settings_dialog)
        try:
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            chosen_res = dlg.chosen_res
            chosen_fps = dlg.chosen_fps
        finally:
            dlg.deleteLater()

        def _apply_cunny(g: ManagedGame) -> bool:
            g.cunny_res = chosen_res
            g.cunny_fps = chosen_fps
            return True

        try:
            updated_game = self.library.update_game(game.game_id, _apply_cunny) or game
        except OSError as exc:
            QMessageBox.critical(self, tr("dlg_save_failed_title"), str(exc))
            return
        card = self._lib_cards_by_id.get(updated_game.game_id)
        if card is not None:
            card.update_game(updated_game)
        if (
            self._current_detail_game is not None
            and self._current_detail_game.game_id == updated_game.game_id
        ):
            self._current_detail_game = updated_game

    def _open_winetricks_for_game(
        self, game: ManagedGame, dialog_parent: QWidget | None = None
    ) -> None:
        self._refresh_protons()
        proton = self._find_proton_for_game(game)
        if proton is None:
            QMessageBox.warning(
                dialog_parent or self, tr("dlg_no_proton_title"), tr("dlg_no_proton_simple")
            )
            return
        dlg = WinetricksDialog(game, proton, dialog_parent or self)
        dlg.log_forwarded.connect(self.append_log)
        try:
            dlg.exec()
        finally:
            dlg.deleteLater()

    def _lib_update_game(self) -> None:
        game = self._selected_game()
        if game is None:
            return
        proton_dir = resolve_proton_patch_target(game)
        if proton_dir is None:
            QMessageBox.warning(
                self,
                tr("lib_proton_dir_missing_title"),
                tr("lib_proton_dir_missing_msg", path=game.compat_dir or "-"),
            )
            return
        picked = open_file_dialog(
            self,
            tr("patch_pick_title"),
            str(default_downloads_dir()),
            tr("patch_pick_filter"),
        )
        if not picked:
            return
        self._refresh_protons()
        proton = self._find_proton_for_game(game)
        dlg = PatchUpdateDialog(
            game,
            Path(picked),
            proton,
            installer_dpi=self._resolve_installer_dpi(),
            parent=self,
        )
        dlg.log_forwarded.connect(self.append_log)
        try:
            dlg.exec()
        finally:
            dlg.deleteLater()

    def _open_folder_in_file_manager(self, target: Path) -> None:
        opener = shutil.which("xdg-open")
        if opener is None:
            return
        subprocess.Popen(
            [opener, str(target)],
            env=sanitized_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def _trigger_proton_dir_sync(
        self,
        games: list[ManagedGame] | None = None,
        *,
        min_age_seconds: float = 0.0,
    ) -> None:
        if self._closing or _is_worker_running(self._proton_sync_worker):
            return
        targets = list(games) if games is not None else []
        if not targets and self._watched_proton_game_ids:
            by_id = {g.game_id: g for g in self.library.list_games()}
            targets = [by_id[gid] for gid in self._watched_proton_game_ids if gid in by_id]
        if not targets:
            return
        worker = _ProtonSyncWorker(targets, min_age_seconds=min_age_seconds)
        worker.log_line.connect(self.append_log)
        self._proton_sync_worker = worker
        self._track_worker(worker)
        worker.start()

    def _on_proton_sync_timer(self) -> None:
        if not self._watched_proton_game_ids:
            self._proton_sync_timer.stop()
            return
        self._trigger_proton_dir_sync(min_age_seconds=1.5)

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowDeactivate:
            self._hide_hover_preview()
        elif event.type() == QEvent.Type.WindowActivate:
            if self.pages.currentIndex() == 1:
                self._refresh_steam_playtime_async(force=True)
            if self._watched_proton_game_ids:
                self._trigger_proton_dir_sync(min_age_seconds=0.0)
            elif self._current_detail_game is not None:
                self._trigger_proton_dir_sync([self._current_detail_game], min_age_seconds=0.0)

    def _lib_open_proton_dir(self) -> None:
        game = self._selected_game()
        if game is None:
            return
        target: Path | None = None
        if game.game_dir:
            gd = Path(game.game_dir).expanduser()
            if gd.is_dir():
                target = gd
        if target is None or not target.is_dir():
            if game.exe_path:
                ep = Path(game.exe_path).expanduser().parent
                if ep.is_dir():
                    target = ep
        if target is None or not target.is_dir():
            target = locate_proton_game_dir(
                compat_dir=game.compat_dir,
                steam_appid=game.steam_appid,
                old_install_rel=game.old_install_rel,
                game_dir=game.game_dir,
                exe_path=game.exe_path,
                game_name=game.name,
            )
        if target is None or not target.is_dir():
            compat = resolve_game_compat_dir(game)
            if compat is not None and compat.is_dir():
                pfx = resolve_wineprefix(compat)
                drive_c = pfx / "drive_c"
                target = drive_c if drive_c.is_dir() else compat
        if target is None or not target.is_dir():
            QMessageBox.information(
                self,
                tr("lib_proton_dir_missing_title"),
                tr("lib_proton_dir_missing_msg", path=game.game_dir or game.compat_dir or "-"),
            )
            return
        self._watched_proton_game_ids.add(game.game_id)
        if not self._proton_sync_timer.isActive():
            self._proton_sync_timer.start()
        self._open_folder_in_file_manager(target)

    def _set_lib_detail_actions_enabled(self, enabled: bool) -> None:
        self.btn_lib_launch.setEnabled(enabled)
        self.btn_lib_more.setEnabled(enabled)
        for _key, act in self._lib_more_actions:
            act.setEnabled(enabled)

    def _lib_update_steam_artwork(self) -> None:
        if _is_worker_running(self._artwork_worker) or _is_worker_running(self._delete_worker):
            return
        game = self._selected_game()
        if game is None:
            return
        sync_proton_dir_changes_to_game_dir(game, log=self.append_log)
        game, _synced_locale = self._sync_game_from_steam_shortcut(game)
        candidates = collect_game_executables(game)
        dlg = SteamSettingsDialog(game, candidates, parent=self)
        try:
            if dlg.exec() != QDialog.DialogCode.Accepted or dlg.selected_exe is None:
                return
            chosen_exe = dlg.selected_exe
        finally:
            dlg.deleteLater()
        restart_steam = self._confirm_steam_restart()
        self._set_lib_detail_actions_enabled(False)
        self._on_lib_status(tr("lib_steam_art_updating", name=game.name))
        worker = _SteamArtworkWorker(
            game,
            new_exe_path=chosen_exe,
            lang=get_language(),
            restart_steam=restart_steam,
        )
        worker.log_line.connect(self.append_log)
        worker.completed.connect(self._on_steam_artwork_completed)
        self._artwork_worker = worker
        self._track_worker(worker)
        worker.start()

    def _on_steam_artwork_completed(
        self, res: SteamArtworkUpdateResult, game_id: str, game_name: str
    ) -> None:
        self._artwork_worker = None
        self._set_lib_detail_actions_enabled(True)
        self._clear_lib_status()

        if res.error:
            QMessageBox.warning(self, tr("lib_steam_art_fail_title"), res.error)
            return

        # Sync updated executable, locale flag, Steam AppID, and localized cover/metadata into library.json
        changed = False
        eff_lang = res.lang or get_language()

        def _apply_steam_res(g: ManagedGame) -> bool:
            nonlocal changed
            local_changed = False
            if res.exe_path and g.exe_path != res.exe_path:
                g.exe_path = res.exe_path
                local_changed = True
            if res.launch_options_updated and res.launch_locale is not None:
                if g.launch_locale != res.launch_locale:
                    g.launch_locale = res.launch_locale
                    local_changed = True
                want_jp = res.launch_locale == "ja_JP.UTF-8"
                if g.japanese_locale != want_jp:
                    g.japanese_locale = want_jp
                    local_changed = True
            if res.appid is not None and g.steam_appid != res.appid:
                g.steam_appid = res.appid
                local_changed = True
            if res.portrait_cache_path and Path(res.portrait_cache_path).is_file():
                if g.cover_portrait != res.portrait_cache_path:
                    g.cover_portrait = res.portrait_cache_path
                    local_changed = True
                if g.covers_by_lang.get(eff_lang) != res.portrait_cache_path:
                    g.covers_by_lang[eff_lang] = res.portrait_cache_path
                    local_changed = True
            if res.matched_title_match is not None:
                if apply_title_match_metadata(g, res.matched_title_match, lang=eff_lang, force=True):
                    local_changed = True
            changed = local_changed
            return local_changed

        self.library.update_game(game_id, _apply_steam_res)
        if changed:
            self._refresh_library_table()

        slots_str = ", ".join(sorted(res.written))
        lines: list[str] = []
        if res.exe_updated:
            lines.append(
                tr(
                    "lib_steam_art_exe_updated_msg",
                    name=game_name,
                    appid=res.appid or "-",
                    exe=Path(res.exe_path).name if res.exe_path else "-",
                )
            )
        if res.launch_options_updated:
            if res.launch_locale:
                lines.append(tr("lib_steam_art_locale_set_msg", locale=res.launch_locale))
            else:
                lines.append(tr("lib_steam_art_locale_cleared_msg"))
        if res.written:
            if lines:
                lines.append(
                    tr("lib_steam_art_slots_line", count=len(res.written), slots=slots_str)
                )
            else:
                lines.append(
                    tr(
                        "lib_steam_art_done_msg",
                        name=game_name,
                        appid=res.appid or "-",
                        count=len(res.written),
                        slots=slots_str,
                    )
                )
        msg = "\n".join(lines)
        msg += tr("lib_steam_art_restarted_note") if res.restarted_steam else tr("lib_steam_art_stopped_note")
        QMessageBox.information(self, tr("lib_steam_art_done_title"), msg)

    def _lib_change_local_cover(self) -> None:
        game = self._selected_game()
        if game is None:
            return
        picked = open_file_dialog(
            self,
            tr("local_cover_pick_title"),
            str(default_downloads_dir()),
            tr("local_cover_pick_filter"),
        )
        if not picked:
            return
        src_path = Path(picked).expanduser()
        img = QImage(str(src_path)) if src_path.is_file() else QImage()
        if not src_path.is_file() or img.isNull():
            QMessageBox.warning(
                self,
                tr("local_cover_invalid_title"),
                tr("local_cover_invalid_msg"),
            )
            return

        covers_dir = data_dir() / "covers"
        covers_dir.mkdir(parents=True, exist_ok=True)
        src_ext = src_path.suffix.lower() if src_path.suffix else ".png"
        if src_ext in (".png", ".jpg", ".jpeg"):
            dest_path = covers_dir / f"custom_{game.game_id}_{int(time.time())}{src_ext}"
            try:
                shutil.copy2(src_path, dest_path)
            except OSError as exc:
                QMessageBox.critical(self, tr("dlg_save_failed_title"), str(exc))
                return
        else:
            dest_path = covers_dir / f"custom_{game.game_id}_{int(time.time())}.png"
            if not img.save(str(dest_path), "PNG"):
                QMessageBox.critical(self, tr("dlg_save_failed_title"), tr("local_cover_invalid_msg"))
                return

        old_custom = game.custom_cover

        def _apply_cover(g: ManagedGame) -> bool:
            g.custom_cover = str(dest_path)
            return True

        try:
            updated_game = self.library.update_game(game.game_id, _apply_cover) or game
        except OSError as exc:
            QMessageBox.critical(self, tr("dlg_save_failed_title"), str(exc))
            return

        if old_custom and old_custom != str(dest_path):
            old_p = Path(old_custom)
            if old_p.is_file() and old_p.parent == covers_dir:
                try:
                    old_p.unlink()
                except OSError:
                    pass

        synced_steam_cover: Path | None = None
        if updated_game.steam_appid is not None:
            try:
                synced_steam_cover = install_local_cover_to_steam_grid(
                    updated_game.steam_appid, dest_path
                )
            except OSError:
                synced_steam_cover = None

        card = self._lib_cards_by_id.get(updated_game.game_id)
        if card is not None:
            card.update_game(updated_game)
        if (
            self._current_detail_game is not None
            and self._current_detail_game.game_id == updated_game.game_id
        ):
            self._current_detail_game = updated_game
            self._populate_game_detail(updated_game)
        status_key = (
            "local_cover_updated_steam_status"
            if synced_steam_cover is not None
            else "local_cover_updated_status"
        )
        self._on_lib_status(tr(status_key, name=updated_game.name))

    def _lib_cover_source(self) -> None:
        game = self._selected_game()
        if game is None:
            return
        cur_lang = get_language()
        dlg = CoverSourceDialog(game, self)
        try:
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            chosen_source = dlg.chosen_source
            source_label = dlg.chosen_label
        finally:
            dlg.deleteLater()

        def _apply_source(g: ManagedGame) -> bool:
            g.cover_source = chosen_source
            return True

        try:
            updated_game = self.library.update_game(game.game_id, _apply_source) or game
        except OSError as exc:
            QMessageBox.critical(self, tr("dlg_save_failed_title"), str(exc))
            return

        disp_name = updated_game.title_for(cur_lang)
        self._on_lib_status(tr("cover_src_fetching", name=disp_name, source=source_label))
        worker = _GameCoverSourceWorker(updated_game, chosen_source, lang=cur_lang)
        worker.cover_fetched.connect(
            lambda gid, path, src=chosen_source, lbl=source_label, nm=disp_name: self._on_game_cover_source_ready(
                gid, path, src, lbl, nm
            )
        )
        self._track_worker(worker)
        worker.start()

    def _on_game_cover_source_ready(
        self,
        game_id: str,
        cover_path: str,
        chosen_source: str,
        source_label: str,
        disp_name: str,
    ) -> None:
        if self._closing:
            return
        if not cover_path or not Path(cover_path).is_file():
            self._on_lib_status(tr("cover_src_not_found", name=disp_name, source=source_label))
            return

        cur_lang = get_language()

        def _apply_cover(g: ManagedGame) -> bool:
            g.cover_source = chosen_source
            g.custom_cover = ""
            g.cover_portrait = cover_path
            g.covers_by_lang = {cur_lang: cover_path}
            return True

        try:
            updated_game = self.library.update_game(game_id, _apply_cover)
        except OSError as exc:
            QMessageBox.critical(self, tr("dlg_save_failed_title"), str(exc))
            return
        if updated_game is None:
            return

        if not updated_game.is_native_steam_game and updated_game.steam_appid is not None:
            try:
                install_local_cover_to_steam_grid(updated_game.steam_appid, Path(cover_path))
            except OSError:
                pass

        _COVER_PIXMAP_CACHE.pop(cover_path, None)
        self._cover_upscaler.resolve_or_enqueue(updated_game.game_id, cover_path)
        self._cover_upscaler.prioritize(updated_game.game_id)
        card = self._lib_cards_by_id.get(updated_game.game_id)
        if card is not None:
            card.update_game(updated_game)
        if (
            self._current_detail_game is not None
            and self._current_detail_game.game_id == updated_game.game_id
        ):
            self._current_detail_game = updated_game
            self._populate_game_detail(updated_game)
        self._on_lib_status(tr("cover_src_updated", name=disp_name, source=source_label))

    def _lib_remove(self) -> None:
        if _is_worker_running(self._delete_worker) or _is_worker_running(self._artwork_worker):
            return
        game = self._selected_game()
        if game is None:
            return
        confirm_key = "lib_remove_steam_msg" if game.is_native_steam_game else "lib_remove_msg"
        reply = QMessageBox.question(
            self,
            tr("lib_remove_title"),
            tr(confirm_key, name=game.name),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        restart_steam = False if game.is_native_steam_game else self._confirm_steam_restart()
        self._set_lib_detail_actions_enabled(False)
        self._on_lib_status(tr("lib_removing", name=game.name))
        worker = _DeleteGameWorker(self.library, game, restart_steam=restart_steam)
        worker.log_line.connect(self.append_log)
        worker.completed.connect(self._on_delete_completed)
        self._delete_worker = worker
        self._track_worker(worker)
        worker.start()

    def _on_delete_completed(self, res: DeleteGameResult, deleted_game_id: str) -> None:
        self._delete_worker = None
        self._watched_proton_game_ids.discard(deleted_game_id)
        if not self._watched_proton_game_ids:
            self._proton_sync_timer.stop()
        self._set_lib_detail_actions_enabled(True)
        self._clear_lib_status()
        if (
            self._current_detail_game is not None
            and self._current_detail_game.game_id == deleted_game_id
        ):
            self._lib_back_to_grid()
        self._refresh_library_table()
        if res.errors:
            QMessageBox.warning(
                self,
                tr("lib_remove_fail_title"),
                tr("lib_remove_fail_msg", detail="\n".join(res.errors)),
            )

    def running_background_workers(self) -> list[QThread]:
        """Return any background QThreads still running on this window."""
        return [w for w in list(self._bg_workers) if _is_worker_running(w)]

    def closeEvent(self, event) -> None:
        self._hide_hover_preview(immediate=True)
        has_active_io = (
            _is_worker_running(self._import_worker)
            or _is_worker_running(self._delete_worker)
            or _is_worker_running(self._artwork_worker)
            or _is_worker_running(self.finalize_worker)
        )
        if self.active_session is not None or has_active_io:
            reply = QMessageBox.question(
                self, tr("dlg_close_busy_title"), tr("dlg_close_busy_msg")
            )
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        self._closing = True
        self._proton_sync_timer.stop()
        self._steam_watch_timer.stop()
        self._hover_show_timer.stop()
        self._hover_hide_timer.stop()
        self._status_hide_timer.stop()
        self._proton_dl_manager.cancel()
        self._cover_upscaler.cleanup()
        if self.active_session is not None:
            if _is_worker_running(self.prepare_worker):
                try:
                    self.prepare_worker.progress_changed.disconnect()
                    self.prepare_worker.prepared.disconnect()
                    self.prepare_worker.failed.disconnect()
                except (TypeError, RuntimeError):
                    pass
                self.prepare_worker.cancel()
                self.prepare_worker.wait(5000)
            finalize_done = True
            if _is_worker_running(self.finalize_worker):
                try:
                    self.finalize_worker.completed.disconnect()
                    self.finalize_worker.failed.disconnect()
                except (TypeError, RuntimeError):
                    pass
                finalize_done = self.finalize_worker.wait(30000)
            self.active_session.terminate_installer()
            if _is_worker_running(self.wait_worker):
                try:
                    self.wait_worker.log_line.disconnect()
                    self.wait_worker.finished_code.disconnect()
                except (TypeError, RuntimeError):
                    pass
                self.wait_worker.wait(3000)
            if finalize_done:
                self.active_session.cleanup()

        # Wait cleanly for file-moving / uninstalling workers without force-killing mid-write.
        protected_workers = {
            w
            for w in (self._import_worker, self._delete_worker, self._artwork_worker, self.finalize_worker)
            if w is not None
        }
        network_worker_types = (
            _LibraryCoverWorker,
            _DescriptionLocalizeWorker,
            _CoverDownloadWorker,
            _GameCoverSourceWorker,
            _TitleLookupWorker,
            _PlaytimeRefreshWorker,
            _LibraryDiscoverWorker,
            _SteamLiveSyncWorker,
            _SteamRunningProbeWorker,
        )
        local_bg: list[QThread] = []
        network_bg: list[QThread] = []
        for w in list(self._bg_workers):
            if not _is_worker_running(w):
                continue
            if w in protected_workers:
                w.wait(30000)
                continue
            stop_qthread_gracefully(w)
            if isinstance(w, network_worker_types):
                network_bg.append(w)
            else:
                local_bg.append(w)

        remaining_local = wait_qthreads_with_budget(local_bg, timeout_ms=3000)
        remaining_net = wait_qthreads_with_budget(network_bg, timeout_ms=1000)
        for w in (*remaining_local, *remaining_net):
            if w in self._bg_workers:
                self._bg_workers.remove(w)
            detach_qthread(w)
        cleanup_detached_qthreads(timeout_ms=500)
        event.accept()
