"""Global CuNNy Settings, Per-Game CuNNy Settings, and Per-Game Proton Settings dialogs."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QObject, QThread, QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
)

from ..core.cunny import (
    FPS_LIMIT_OPTIONS,
    NESTED_RES_AUTO,
    NESTED_RES_OPTIONS,
    PER_GAME_FPS_GLOBAL,
    PER_GAME_FPS_UNLIMITED,
    PER_GAME_RES_GLOBAL,
    PER_GAME_RES_OPTIONS,
    SHADER_OFF,
    GameSettings,
    ensure_cunny_runtime,
    load_game_settings,
    normalize_nested_res,
    normalize_per_game_fps,
    normalize_per_game_res,
    save_game_settings,
)
from ..core.models import ManagedGame, ProtonTool
from ..core.proton import discover_proton_tools
from ..core.proton_downloader import (
    DEFAULT_GE_PROTON_TARGETS,
    ProtonDownloadItem,
    default_compat_tools_dir,
    download_and_install_ge_proton,
    plan_ge_proton_downloads,
)
from ..core.utils import format_bytes
from ..i18n import get_language, tr
from .widgets import CleanComboBox, SmoothProgressBar, make_form_key_label


def _select_combo_data(combo: CleanComboBox, value: str) -> None:
    idx = combo.findData(value)
    if idx >= 0:
        combo.setCurrentIndex(idx)
    elif combo.count() > 0:
        combo.setCurrentIndex(0)


def _fit_dialog_compact_size(dialog: QDialog, *, min_w: int = 540, max_w: int = 720) -> None:
    dialog.layout().activate()
    dialog.adjustSize()
    hint = dialog.sizeHint()
    target_w = max(min_w, min(hint.width(), max_w))
    target_h = dialog.layout().heightForWidth(target_w)
    if target_h <= 0:
        target_h = hint.height()
    dialog.resize(target_w, max(target_h, dialog.minimumSizeHint().height()))


class GameSettingsDialog(QDialog):
    """Global dialog for CuNNy shader upscaling, resolution (720P default), and FPS (60 default)."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("gs_title"))
        self._settings = load_game_settings()
        self.saved_settings: GameSettings = self._settings

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        box = QGroupBox(tr("gs_group"))
        grid = QGridLayout(box)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(12)
        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 1)

        # Row 0: Global CuNNy Shader (order: Off, Fast, 4x16 [default], 8x32)
        grid.addWidget(make_form_key_label(tr("gs_row_shader")), 0, 0)
        self.combo_shader = CleanComboBox()
        self.combo_shader.setMinimumWidth(300)
        self.combo_shader.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.combo_shader.addItem(tr("gs_shader_off"), SHADER_OFF)
        self.combo_shader.addItem(tr("gs_shader_fast"), "Fast-NVL")
        self.combo_shader.addItem(tr("gs_shader_4x16"), "4x16-NVL")
        self.combo_shader.addItem(tr("gs_shader_8x32"), "8x32-NVL")
        _select_combo_data(self.combo_shader, self._settings.shader)
        self.combo_shader.currentIndexChanged.connect(self._sync_shader_controls)
        grid.addWidget(self.combo_shader, 0, 1)

        # Row 1: Global Upscale Resolution (defaults to 720P)
        grid.addWidget(make_form_key_label(tr("gs_row_res")), 1, 0)
        self.combo_res = CleanComboBox()
        self.combo_res.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        for res_val in NESTED_RES_OPTIONS:
            label = tr("gs_res_auto") if res_val == NESTED_RES_AUTO else res_val
            self.combo_res.addItem(label, res_val)
        _select_combo_data(self.combo_res, self._settings.nested_res)
        grid.addWidget(self.combo_res, 1, 1)

        # Row 2: Frame Rate Limit (defaults to 60 FPS)
        grid.addWidget(make_form_key_label(tr("gs_row_fps")), 2, 0)
        self.combo_fps = CleanComboBox()
        self.combo_fps.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        for fps_val in FPS_LIMIT_OPTIONS:
            label = tr("gs_fps_unlimited") if not fps_val else tr("gs_fps_value", fps=fps_val)
            self.combo_fps.addItem(label, fps_val)
        _select_combo_data(self.combo_fps, self._settings.fps_limit)
        grid.addWidget(self.combo_fps, 2, 1)

        # Row 3: CuNNy Runtime Status
        grid.addWidget(make_form_key_label(tr("gs_row_runtime")), 3, 0)
        self.lbl_runtime = QLabel()
        self.lbl_runtime.setTextFormat(Qt.TextFormat.PlainText)
        self.lbl_runtime.setWordWrap(True)
        self.lbl_runtime.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self.lbl_runtime, 3, 1)

        layout.addWidget(box, 0)

        hint = QLabel(tr("gs_hint"))
        hint.setWordWrap(True)
        hint.setObjectName("mutedHint")
        layout.addWidget(hint)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(12)
        btn_save = QPushButton(tr("gs_btn_save"))
        btn_save.setObjectName("primaryButton")
        btn_save.setFixedHeight(36)
        btn_save.clicked.connect(self._on_save)
        btn_cancel = QPushButton(tr("btn_cancel"))
        btn_cancel.setFixedHeight(36)
        btn_cancel.clicked.connect(self.reject)
        btn_row.addStretch(1)
        btn_row.addWidget(btn_save)
        btn_row.addWidget(btn_cancel)
        layout.addLayout(btn_row)

        self._refresh_runtime_status()
        self._sync_shader_controls()
        _fit_dialog_compact_size(self)
        QTimer.singleShot(0, self, lambda: _fit_dialog_compact_size(self))

    def _refresh_runtime_status(self) -> None:
        rt = ensure_cunny_runtime()
        if rt.ready:
            self.lbl_runtime.setText(tr("gs_runtime_ready"))
            self.lbl_runtime.setStyleSheet("color: #1a7f37; font-weight: 700; background-color: transparent;")
        else:
            self.lbl_runtime.setText(tr("gs_runtime_missing"))
            self.lbl_runtime.setStyleSheet("color: #9a6700; font-weight: 700; background-color: transparent;")

    def _sync_shader_controls(self) -> None:
        enabled = bool(self.combo_shader.currentData())
        self.combo_res.setEnabled(enabled)
        self.combo_fps.setEnabled(enabled)

    def _on_save(self) -> None:
        existing = load_game_settings()
        cfg = GameSettings(
            shader=str(self.combo_shader.currentData() or ""),
            nested_res=normalize_nested_res(str(self.combo_res.currentData() or "")),
            fps_limit=str(self.combo_fps.currentData() or ""),
            launch_mode=existing.launch_mode,
        )
        try:
            self.saved_settings = save_game_settings(cfg)
        except OSError as exc:
            QMessageBox.critical(self, tr("dlg_save_failed_title"), str(exc))
            return
        self.accept()


class GameCunnyDialog(QDialog):
    """Per-game CuNNy configuration dialog with a bottom-left button opening Global settings."""

    def __init__(
        self,
        game: ManagedGame,
        parent=None,
        *,
        on_open_global: Callable[[QDialog], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_open_global = on_open_global
        disp_name = game.title_for(get_language())
        self.setWindowTitle(tr("gc_title", name=disp_name))

        self.chosen_res: str = normalize_per_game_res(game.cunny_res)
        self.chosen_fps: str = normalize_per_game_fps(game.cunny_fps)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        box = QGroupBox(tr("gc_group"))
        grid = QGridLayout(box)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(12)
        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 1)

        # Row 0: Per-Game Resolution Override (defaults to Follow Global)
        grid.addWidget(make_form_key_label(tr("gs_row_res")), 0, 0)
        self.combo_res = CleanComboBox()
        self.combo_res.setMinimumWidth(300)
        self.combo_res.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        for res_val in PER_GAME_RES_OPTIONS:
            label = tr("gc_follow_global") if res_val == PER_GAME_RES_GLOBAL else res_val
            self.combo_res.addItem(label, res_val)
        _select_combo_data(self.combo_res, self.chosen_res)
        grid.addWidget(self.combo_res, 0, 1)

        # Row 1: Per-Game Frame Rate Limit
        grid.addWidget(make_form_key_label(tr("gs_row_fps")), 1, 0)
        self.combo_fps = CleanComboBox()
        self.combo_fps.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.combo_fps.addItem(tr("gc_follow_global"), PER_GAME_FPS_GLOBAL)
        for fps_val in FPS_LIMIT_OPTIONS:
            if not fps_val:
                self.combo_fps.addItem(tr("gs_fps_unlimited"), PER_GAME_FPS_UNLIMITED)
            else:
                self.combo_fps.addItem(tr("gs_fps_value", fps=fps_val), fps_val)
        _select_combo_data(self.combo_fps, self.chosen_fps)
        grid.addWidget(self.combo_fps, 1, 1)

        layout.addWidget(box, 0)

        hint = QLabel(tr("gc_hint"))
        hint.setWordWrap(True)
        hint.setObjectName("mutedHint")
        layout.addWidget(hint)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(12)
        self.btn_global = QPushButton(tr("gc_btn_global"))
        self.btn_global.setFixedHeight(36)
        self.btn_global.clicked.connect(self._open_global_settings)
        btn_save = QPushButton(tr("gs_btn_save"))
        btn_save.setObjectName("primaryButton")
        btn_save.setFixedHeight(36)
        btn_save.clicked.connect(self._on_save)
        btn_cancel = QPushButton(tr("btn_cancel"))
        btn_cancel.setFixedHeight(36)
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(self.btn_global)
        btn_row.addStretch(1)
        btn_row.addWidget(btn_save)
        btn_row.addWidget(btn_cancel)
        layout.addLayout(btn_row)

        _fit_dialog_compact_size(self)
        QTimer.singleShot(0, self, lambda: _fit_dialog_compact_size(self))

    def _open_global_settings(self) -> None:
        if self._on_open_global is not None:
            self._on_open_global(self)
            return
        dlg = GameSettingsDialog(self)
        try:
            dlg.exec()
        finally:
            dlg.deleteLater()

    def _on_save(self) -> None:
        self.chosen_res = normalize_per_game_res(str(self.combo_res.currentData() or ""))
        self.chosen_fps = normalize_per_game_fps(str(self.combo_fps.currentData() or ""))
        self.accept()


class _ProtonDownloadWorker(QThread):
    """Background worker resolving and installing requested GE-Proton builds into compatibilitytools.d."""

    plan_ready = Signal(object)  # list[ProtonDownloadItem]
    item_updated = Signal(int, str, object, object, str)  # (idx, status, bytes_done, bytes_total, err)
    version_installed = Signal(str)  # tag
    log_line = Signal(str)
    completed = Signal(int, int, int, bool)  # (installed, skipped, failed, cancelled)

    def __init__(self, targets: tuple[str, ...] = DEFAULT_GE_PROTON_TARGETS) -> None:
        super().__init__()
        self.targets = targets
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        installed = 0
        skipped = 0
        failed = 0
        items = plan_ge_proton_downloads(
            self.targets, is_cancelled=lambda: self._stop
        )
        self.plan_ready.emit(items)
        if self._stop:
            self.completed.emit(installed, skipped, failed, True)
            return

        for idx, item in enumerate(items):
            if self._stop:
                break
            if item.status == "skipped":
                skipped += 1
                self.log_line.emit(f"[Proton-DL] {item.tag}: already installed locally, skipped")
                continue
            if item.status == "failed":
                failed += 1
                self.log_line.emit(f"[Proton-DL] {item.tag}: {item.error}")
                continue
            self.log_line.emit(f"[Proton-DL] Starting download: {item.tag}")
            last_pct = -1

            def _on_prog(done: int, total: int, i: int = idx) -> None:
                nonlocal last_pct
                pct = int((done * 100) / total) if total > 0 else -1
                if pct != last_pct or done == total:
                    last_pct = pct
                    self.item_updated.emit(i, "downloading", done, total, "")

            def _on_stage(stage: str, i: int = idx) -> None:
                self.item_updated.emit(i, stage, 0, 0, "")

            try:
                dest = download_and_install_ge_proton(
                    item.tag,
                    download_url=item.download_url,
                    on_progress=_on_prog,
                    on_stage=_on_stage,
                    is_cancelled=lambda: self._stop,
                )
                installed += 1
                self.item_updated.emit(idx, "done", item.bytes_total, item.bytes_total, "")
                self.version_installed.emit(item.tag)
                self.log_line.emit(f"[Proton-DL] Installed {item.tag} -> {dest}")
            except Exception as exc:
                if self._stop or str(exc) == "cancelled":
                    self.item_updated.emit(idx, "failed", 0, 0, "cancelled")
                    break
                failed += 1
                err_txt = str(exc)
                self.item_updated.emit(idx, "failed", 0, 0, err_txt)
                self.log_line.emit(f"[Proton-DL] Failed {item.tag}: {err_txt}")

        self.completed.emit(installed, skipped, failed, self._stop)


class ProtonDownloadManager(QObject):
    """App-lifetime manager keeping GE-Proton downloads running in the background across dialogs."""

    state_changed = Signal()
    version_installed = Signal(str)
    log_line = Signal(str)
    finished_summary = Signal(int, int, int, bool)  # (installed, skipped, failed, cancelled)

    def __init__(
        self,
        parent=None,
        *,
        track_worker: Callable[[QThread], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._track_worker = track_worker
        self._worker: _ProtonDownloadWorker | None = None
        self.items: list[ProtonDownloadItem] = []
        self.checking: bool = False
        self.running: bool = False
        self.last_summary: tuple[int, int, int, bool] | None = None

    def is_running(self) -> bool:
        return bool(self.running and self._worker is not None)

    def start(self, targets: tuple[str, ...] = DEFAULT_GE_PROTON_TARGETS) -> bool:
        if self.is_running():
            return False
        self.items = []
        self.checking = True
        self.running = True
        self.last_summary = None
        worker = _ProtonDownloadWorker(targets)
        worker.plan_ready.connect(self._on_plan_ready)
        worker.item_updated.connect(self._on_item_updated)
        worker.version_installed.connect(self.version_installed.emit)
        worker.log_line.connect(self.log_line.emit)
        worker.completed.connect(self._on_completed)
        self._worker = worker
        if self._track_worker is not None:
            self._track_worker(worker)
        self.state_changed.emit()
        worker.start()
        return True

    def cancel(self) -> None:
        if self._worker is not None:
            self._worker.stop()

    def _on_plan_ready(self, items: object) -> None:
        self.checking = False
        if isinstance(items, list):
            self.items = list(items)
        self.state_changed.emit()

    def _on_item_updated(
        self, idx: int, status: str, done: object, total: object, err: str
    ) -> None:
        if 0 <= idx < len(self.items):
            it = self.items[idx]
            it.status = status
            if isinstance(done, int) and done >= 0:
                if status == "downloading" or done > 0:
                    it.bytes_done = done
            if isinstance(total, int) and total > 0:
                it.bytes_total = total
            if err:
                it.error = err
        self.state_changed.emit()

    def _on_completed(self, installed: int, skipped: int, failed: int, cancelled: bool) -> None:
        self.checking = False
        self.running = False
        self._worker = None
        self.last_summary = (installed, skipped, failed, cancelled)
        self.state_changed.emit()
        self.finished_summary.emit(installed, skipped, failed, cancelled)


class ProtonDownloadProgressDialog(QDialog):
    """Live progress view for background GE-Proton downloads (closing keeps downloading)."""

    def __init__(self, manager: ProtonDownloadManager, parent=None) -> None:
        super().__init__(parent)
        self._manager = manager
        self.setWindowTitle(tr("pdl_dlg_title"))
        self.setMinimumWidth(580)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        self._lbl_hint = QLabel(
            tr("pdl_dlg_hint", dir=str(default_compat_tools_dir()))
        )
        self._lbl_hint.setWordWrap(True)
        self._lbl_hint.setObjectName("mutedHint")
        layout.addWidget(self._lbl_hint)

        self._progress = SmoothProgressBar(self)
        self._progress.setFixedHeight(10)
        layout.addWidget(self._progress)

        self._box = QGroupBox(tr("pdl_dlg_title"))
        self._grid = QGridLayout(self._box)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(12)
        self._grid.setVerticalSpacing(10)
        self._grid.setColumnStretch(0, 0)
        self._grid.setColumnStretch(1, 1)
        layout.addWidget(self._box)

        self._row_widgets: list[tuple[QLabel, QLabel]] = []
        self._lbl_checking = QLabel(tr("pdl_checking"))
        self._lbl_checking.setWordWrap(True)
        self._grid.addWidget(self._lbl_checking, 0, 0, 1, 2)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(12)
        self._btn_cancel = QPushButton(tr("pdl_btn_cancel"))
        self._btn_cancel.setFixedHeight(36)
        self._btn_cancel.clicked.connect(self._on_cancel_download)
        self._btn_bg = QPushButton(tr("pdl_btn_background"))
        self._btn_bg.setObjectName("primaryButton")
        self._btn_bg.setFixedHeight(36)
        self._btn_bg.clicked.connect(self.accept)
        btn_row.addWidget(self._btn_cancel)
        btn_row.addStretch(1)
        btn_row.addWidget(self._btn_bg)
        layout.addLayout(btn_row)

        self._manager.state_changed.connect(self._refresh_view)
        self._refresh_view()
        _fit_dialog_compact_size(self, min_w=580, max_w=740)

    def _on_cancel_download(self) -> None:
        self._btn_cancel.setEnabled(False)
        self._manager.cancel()

    def _format_item_status(self, it: ProtonDownloadItem) -> tuple[str, str]:
        if it.status == "skipped":
            return tr("pdl_status_skipped"), "#57606a"
        if it.status == "downloading":
            if it.bytes_total > 0:
                pct = min(100, int((it.bytes_done * 100) / it.bytes_total))
                return (
                    tr(
                        "pdl_status_downloading",
                        pct=pct,
                        done=format_bytes(it.bytes_done),
                        total=format_bytes(it.bytes_total),
                    ),
                    "#0969da",
                )
            return tr("pdl_status_downloading_unk", done=format_bytes(it.bytes_done)), "#0969da"
        if it.status == "extracting":
            return tr("pdl_status_extracting"), "#0969da"
        if it.status == "done":
            return tr("pdl_status_done"), "#1a7f37"
        if it.status == "failed":
            return tr("pdl_status_failed", err=it.error or "-"), "#cf222e"
        return tr("pdl_status_pending"), "#57606a"

    def _refresh_view(self) -> None:
        items = self._manager.items
        if self._manager.checking or not items:
            self._lbl_checking.setVisible(True)
            self._progress.setRange(0, 0)
        else:
            self._lbl_checking.setVisible(False)
            if len(self._row_widgets) != len(items):
                for k_lbl, v_lbl in self._row_widgets:
                    k_lbl.deleteLater()
                    v_lbl.deleteLater()
                self._row_widgets.clear()
                for row_idx, it in enumerate(items, start=1):
                    k_lbl = make_form_key_label(f"{it.tag}:")
                    v_lbl = QLabel()
                    v_lbl.setWordWrap(True)
                    v_lbl.setTextFormat(Qt.TextFormat.PlainText)
                    self._grid.addWidget(k_lbl, row_idx, 0)
                    self._grid.addWidget(v_lbl, row_idx, 1)
                    self._row_widgets.append((k_lbl, v_lbl))
                _fit_dialog_compact_size(self, min_w=580, max_w=740)

            total_units = max(1, len(items) * 100)
            done_units = 0
            any_active = False
            for idx, it in enumerate(items):
                k_lbl, v_lbl = self._row_widgets[idx]
                k_lbl.setText(f"{it.tag}:")
                txt, color = self._format_item_status(it)
                v_lbl.setText(txt)
                v_lbl.setStyleSheet(f"color: {color}; font-weight: 700; background-color: transparent;")
                if it.status in ("skipped", "done", "failed"):
                    done_units += 100
                elif it.status == "extracting":
                    done_units += 92
                    any_active = True
                elif it.status == "downloading":
                    any_active = True
                    if it.bytes_total > 0:
                        done_units += min(90, int((it.bytes_done * 90) / it.bytes_total))
                    else:
                        done_units += 10
            if any_active or not self._manager.is_running():
                self._progress.setRange(0, total_units)
                self._progress.setValue(done_units if self._manager.is_running() else total_units)
            else:
                self._progress.setRange(0, 0)

        running = self._manager.is_running()
        self._btn_cancel.setVisible(running)
        self._btn_cancel.setEnabled(running)
        self._btn_bg.setText(tr("pdl_btn_background") if running else tr("btn_close"))

    def done(self, result: int) -> None:
        try:
            self._manager.state_changed.disconnect(self._refresh_view)
        except (TypeError, RuntimeError):
            pass
        super().done(result)


class ProtonSettingsDialog(QDialog):
    """Per-game dialog for selecting the Proton version used for one managed game only."""

    def __init__(
        self,
        game: ManagedGame,
        proton_tools: list[ProtonTool],
        parent=None,
        *,
        download_manager: ProtonDownloadManager | None = None,
    ) -> None:
        super().__init__(parent)
        disp_name = game.title_for(get_language())
        self.setWindowTitle(tr("ps_title", name=disp_name))
        self._proton_tools = list(proton_tools)
        self._download_manager = download_manager
        self.chosen_proton: str = (game.proton_compat_name or "").strip()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        box = QGroupBox(tr("ps_group"))
        grid = QGridLayout(box)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(12)
        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 1)

        grid.addWidget(make_form_key_label(tr("ps_row_proton")), 0, 0)
        self.combo_proton = CleanComboBox()
        self.combo_proton.setMinimumWidth(300)
        self.combo_proton.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._populate_proton_combo(self.chosen_proton)
        grid.addWidget(self.combo_proton, 0, 1)

        layout.addWidget(box, 0)

        hint = QLabel(tr("ps_hint"))
        hint.setWordWrap(True)
        hint.setObjectName("mutedHint")
        layout.addWidget(hint)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(12)
        self.btn_auto_download = QPushButton(tr("ps_btn_auto_dl"))
        self.btn_auto_download.setFixedHeight(36)
        self.btn_auto_download.clicked.connect(self._on_auto_download_clicked)
        btn_save = QPushButton(tr("gs_btn_save"))
        btn_save.setObjectName("primaryButton")
        btn_save.setFixedHeight(36)
        btn_save.clicked.connect(self._on_save)
        btn_cancel = QPushButton(tr("btn_cancel"))
        btn_cancel.setFixedHeight(36)
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(self.btn_auto_download)
        btn_row.addStretch(1)
        btn_row.addWidget(btn_save)
        btn_row.addWidget(btn_cancel)
        layout.addLayout(btn_row)

        if self._download_manager is not None:
            self._download_manager.state_changed.connect(self._sync_download_button)
            self._download_manager.version_installed.connect(self._on_new_proton_installed)
        self._sync_download_button()

        _fit_dialog_compact_size(self)
        QTimer.singleShot(0, self, lambda: _fit_dialog_compact_size(self))

    def _populate_proton_combo(self, selected_value: str) -> None:
        self.combo_proton.clear()
        self.combo_proton.addItem(tr("ps_proton_auto"), "")
        seen_compat: set[str] = set()
        for tool in self._proton_tools:
            if tool.compat_name in seen_compat:
                continue
            seen_compat.add(tool.compat_name)
            self.combo_proton.addItem(tool.display_name, tool.compat_name)
        if selected_value and selected_value not in seen_compat:
            self.combo_proton.addItem(selected_value, selected_value)
        _select_combo_data(self.combo_proton, selected_value)

    def _sync_download_button(self) -> None:
        if self._download_manager is not None and self._download_manager.is_running():
            self.btn_auto_download.setText(tr("ps_btn_dl_progress"))
        else:
            self.btn_auto_download.setText(tr("ps_btn_auto_dl"))

    def _on_new_proton_installed(self, _tag: str) -> None:
        current_sel = str(self.combo_proton.currentData() or "").strip()
        self._proton_tools = discover_proton_tools()
        self._populate_proton_combo(current_sel)

    def _on_auto_download_clicked(self) -> None:
        mgr = self._download_manager
        if mgr is None:
            mgr = ProtonDownloadManager(self)
            self._download_manager = mgr
            mgr.state_changed.connect(self._sync_download_button)
            mgr.version_installed.connect(self._on_new_proton_installed)
        if not mgr.is_running():
            reply = QMessageBox.question(
                self,
                tr("pdl_confirm_title"),
                tr("pdl_confirm_msg"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
            mgr.start()
        dlg = ProtonDownloadProgressDialog(mgr, self)
        try:
            dlg.exec()
        finally:
            dlg.deleteLater()
        self._sync_download_button()

    def done(self, result: int) -> None:
        if self._download_manager is not None:
            try:
                self._download_manager.state_changed.disconnect(self._sync_download_button)
                self._download_manager.version_installed.disconnect(self._on_new_proton_installed)
            except (TypeError, RuntimeError):
                pass
        super().done(result)

    def _on_save(self) -> None:
        self.chosen_proton = str(self.combo_proton.currentData() or "").strip()
        self.accept()
