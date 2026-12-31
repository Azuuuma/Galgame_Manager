"""Graphical dialogs for environment status and winetricks."""

from __future__ import annotations

import subprocess
import threading
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QThread, QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
)

from ..config import __version__, cache_dir, data_dir, default_steam_root
from ..core.metadata import (
    METADATA_SOURCE_AUTO,
    METADATA_SOURCE_VNDB,
    METADATA_SOURCE_YMGAL,
    get_metadata_source,
    set_metadata_source,
)
from ..core.models import ManagedGame, ProtonTool
from ..core.prefix import discover_system_jp_fonts, resolve_wineprefix
from ..core.proton import (
    ProtonRunner,
    discover_proton_tools,
    find_binary,
    is_proton_ge,
    list_steam_linux_runtimes,
)
from ..core.steam_artwork import get_steamgriddb_api_key, set_steamgriddb_api_key
from ..core.utils import find_sevenzip, terminate_process_group
from ..i18n import SUPPORTED_LANGUAGES, get_language, set_language, tr
from .widgets import CleanComboBox, detach_qthread, export_log_text, make_form_key_label


class EnvironmentDialog(QDialog):
    """Graphical status check dialog (uses plain-text QGridLayout to avoid Qt6 rich-text clipping)."""

    def __init__(
        self,
        parent=None,
        *,
        on_export_log: Callable[[QDialog], None] | None = None,
        on_language_changed: Callable[[str], None] | None = None,
        on_metadata_source_changed: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_export_log = on_export_log
        self._on_language_changed = on_language_changed
        self._on_metadata_source_changed = on_metadata_source_changed
        self.setWindowTitle(tr("env_title"))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        self._box = QGroupBox(tr("env_group"))
        grid = QGridLayout(self._box)
        self._grid = grid
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(12)
        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 0)
        grid.setColumnStretch(2, 1)

        self._row_key_labels: list[tuple[str, QLabel]] = []

        # Row 0: plain version number (no 'v'), aligned vertically & horizontally with value column
        ver_key_lbl = make_form_key_label(tr("env_row_version"), align_top=True)
        self._row_key_labels.append(("env_row_version", ver_key_lbl))
        grid.addWidget(ver_key_lbl, 0, 0)
        ver_spacer = QLabel("")
        ver_spacer.setFixedWidth(18)
        grid.addWidget(ver_spacer, 0, 1)
        ver_label = QLabel(__version__)
        ver_label.setTextFormat(Qt.TextFormat.PlainText)
        ver_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        ver_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        ver_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        ver_label.setStyleSheet("font-weight: 700; color: #1f2328; background-color: transparent;")
        grid.addWidget(ver_label, 0, 2)

        self._rows: dict[str, tuple[QLabel, QLabel]] = {}
        entries = [
            ("proton", "env_row_proton"),
            ("runtime", "env_row_runtime"),
            ("udisksctl", "env_row_udisks"),
            ("sevenzip", "env_row_7z"),
            ("winetricks", "env_row_wt"),
            ("fonts", "env_row_fonts"),
        ]
        for row_idx, (key, label_key) in enumerate(entries, start=1):
            key_lbl = make_form_key_label(tr(label_key), align_top=True)
            self._row_key_labels.append((label_key, key_lbl))
            grid.addWidget(key_lbl, row_idx, 0)
            icon_lbl = QLabel("")
            icon_lbl.setTextFormat(Qt.TextFormat.PlainText)
            icon_lbl.setFixedWidth(18)
            icon_lbl.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
            text_lbl = QLabel("")
            text_lbl.setTextFormat(Qt.TextFormat.PlainText)
            text_lbl.setWordWrap(True)
            text_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            text_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            text_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            text_lbl.setStyleSheet("color: #1f2328; background-color: transparent;")
            grid.addWidget(icon_lbl, row_idx, 1)
            grid.addWidget(text_lbl, row_idx, 2)
            self._rows[key] = (icon_lbl, text_lbl)

        # Metadata source selector placed right above SteamGridDB
        meta_row_idx = len(entries) + 1
        meta_key_lbl = make_form_key_label(tr("env_row_meta_source"))
        self._row_key_labels.append(("env_row_meta_source", meta_key_lbl))
        grid.addWidget(meta_key_lbl, meta_row_idx, 0)
        self._meta_icon_lbl = QLabel("✓")
        self._meta_icon_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self._meta_icon_lbl.setFixedWidth(18)
        self._meta_icon_lbl.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
        self._meta_icon_lbl.setStyleSheet("color: #1a7f37; font-weight: 700; background-color: transparent;")
        grid.addWidget(self._meta_icon_lbl, meta_row_idx, 1)
        self._meta_source_entries: tuple[tuple[str, str], ...] = (
            (METADATA_SOURCE_AUTO, "env_meta_source_auto"),
            (METADATA_SOURCE_YMGAL, "env_meta_source_ymgal"),
            (METADATA_SOURCE_VNDB, "env_meta_source_vndb"),
        )
        self._combo_meta_source = CleanComboBox()
        self._combo_meta_source.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._populate_meta_source_combo(get_metadata_source())
        self._combo_meta_source.currentIndexChanged.connect(self._on_meta_source_selected)
        grid.addWidget(self._combo_meta_source, meta_row_idx, 2)

        # Optional SteamGridDB API key row for high-resolution community Steam artwork
        sgdb_row_idx = meta_row_idx + 1
        sgdb_key_lbl = make_form_key_label(tr("env_row_sgdb"))
        self._row_key_labels.append(("env_row_sgdb", sgdb_key_lbl))
        grid.addWidget(sgdb_key_lbl, sgdb_row_idx, 0)
        self._sgdb_icon_lbl = QLabel("")
        self._sgdb_icon_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self._sgdb_icon_lbl.setFixedWidth(18)
        self._sgdb_icon_lbl.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._sgdb_icon_lbl, sgdb_row_idx, 1)
        self._edit_sgdb_key = QLineEdit(get_steamgriddb_api_key())
        self._edit_sgdb_key.setEchoMode(QLineEdit.EchoMode.PasswordEchoOnEdit)
        self._edit_sgdb_key.setPlaceholderText(tr("env_sgdb_ph"))
        self._edit_sgdb_key.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._edit_sgdb_key.returnPressed.connect(self._save_sgdb_key)
        grid.addWidget(self._edit_sgdb_key, sgdb_row_idx, 2)

        layout.addWidget(self._box, 0)

        row_actions = QHBoxLayout()
        row_actions.setContentsMargins(0, 0, 0, 0)
        row_actions.setSpacing(12)
        self._btn_export_log = QPushButton(tr("btn_export_log"))
        self._btn_export_log.clicked.connect(self._export_log)
        self._btn_lang = QPushButton(tr("env_btn_lang"))
        self._btn_lang.clicked.connect(self._cycle_language)
        self._btn_sgdb_save = QPushButton(tr("env_sgdb_save"))
        self._btn_sgdb_save.clicked.connect(self._save_sgdb_key)
        self._btn_close = QPushButton(tr("btn_close"))
        self._btn_close.clicked.connect(self.accept)
        self._action_buttons = [
            self._btn_export_log,
            self._btn_lang,
            self._btn_sgdb_save,
            self._btn_close,
        ]
        for btn in self._action_buttons:
            btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            row_actions.addWidget(btn, 1)
        layout.addLayout(row_actions)

        self.refresh()
        self._auto_refresh_timer = QTimer(self)
        self._auto_refresh_timer.setInterval(3000)
        self._auto_refresh_timer.timeout.connect(self.refresh)
        self._auto_refresh_timer.start()
        self._fit_compact_size()
        QTimer.singleShot(0, self, self._fit_compact_size)

    def _box_left_inset(self) -> int:
        left = self._box.contentsRect().left()
        return left if left >= 10 else 13

    def _apply_column_alignment(self, total_w: int) -> None:
        """Align the SteamGridDB input and value column left edge with bottom button #2 using 12px gaps."""
        gap = 12
        icon_w = 18
        outer_margin = 12
        inset = self._box_left_inset()
        content_w = max(400, total_w - 2 * outer_margin)
        btn_w = max(110, (content_w - 3 * gap) // 4)
        max_lbl_w = max((lbl.sizeHint().width() for _, lbl in self._row_key_labels), default=120)
        col0_w = max(max_lbl_w, btn_w - inset - icon_w - gap)
        self._grid.setColumnMinimumWidth(0, col0_w)

    def _fit_compact_size(self) -> None:
        for btn in self._action_buttons:
            btn.ensurePolished()
        self._box.ensurePolished()
        gap = 12
        icon_w = 18
        outer_margin = 12
        inset = self._box_left_inset()
        max_lbl_w = max((lbl.sizeHint().width() for _, lbl in self._row_key_labels), default=120)
        max_btn_w = max((btn.sizeHint().width() for btn in self._action_buttons), default=120)
        max_val_w = max(
            (lbl.fontMetrics().horizontalAdvance(lbl.text()) for _, lbl in self._rows.values() if lbl.text()),
            default=0,
        )
        desired_col2_w = min(max_val_w + 24, 680)
        val_btn_w = (desired_col2_w + inset - 2 * gap + 2) // 3
        btn_w = max(max_btn_w, max_lbl_w + inset + icon_w + gap, val_btn_w, 168)
        target_w = 4 * btn_w + 3 * gap + 2 * outer_margin
        self._apply_column_alignment(target_w)
        self.setMinimumWidth(target_w)
        self.layout().activate()
        self.adjustSize()
        target_h = self.layout().heightForWidth(target_w)
        if target_h <= 0:
            target_h = self.sizeHint().height()
        self.resize(target_w, max(target_h, self.minimumSizeHint().height()))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_column_alignment(self.width())

    def _populate_meta_source_combo(self, selected_code: str) -> None:
        self._combo_meta_source.blockSignals(True)
        try:
            self._combo_meta_source.clear()
            target_idx = 0
            for idx, (code, label_key) in enumerate(self._meta_source_entries):
                self._combo_meta_source.addItem(tr(label_key), code)
                if code == selected_code:
                    target_idx = idx
            self._combo_meta_source.setCurrentIndex(target_idx)
        finally:
            self._combo_meta_source.blockSignals(False)

    def _on_meta_source_selected(self, index: int) -> None:
        code = str(self._combo_meta_source.itemData(index) or METADATA_SOURCE_AUTO)
        try:
            saved = set_metadata_source(code)
        except OSError as exc:
            QMessageBox.critical(self, tr("dlg_save_failed_title"), str(exc))
            return
        if self._on_metadata_source_changed is not None:
            self._on_metadata_source_changed(saved)

    def _retranslate_ui(self) -> None:
        self.setWindowTitle(tr("env_title"))
        self._box.setTitle(tr("env_group"))
        for label_key, lbl in self._row_key_labels:
            lbl.setText(tr(label_key))
        self._edit_sgdb_key.setPlaceholderText(tr("env_sgdb_ph"))
        current_src = str(self._combo_meta_source.currentData() or get_metadata_source())
        self._populate_meta_source_combo(current_src)
        self._btn_export_log.setText(tr("btn_export_log"))
        self._btn_lang.setText(tr("env_btn_lang"))
        self._btn_sgdb_save.setText(tr("env_sgdb_save"))
        self._btn_close.setText(tr("btn_close"))

    def _cycle_language(self) -> None:
        codes = [code for code, _label in SUPPORTED_LANGUAGES]
        cur = get_language()
        try:
            next_code = codes[(codes.index(cur) + 1) % len(codes)]
        except ValueError:
            next_code = codes[0]
        if self._on_language_changed is not None:
            self._on_language_changed(next_code)
        else:
            set_language(next_code, persist=True)
        self._retranslate_ui()
        self.refresh()
        self._fit_compact_size()

    def done(self, result: int) -> None:
        self._auto_refresh_timer.stop()
        super().done(result)

    def _set_status(self, key: str, ok: bool, text: str, warn_only: bool = False) -> None:
        icon_lbl, text_lbl = self._rows[key]
        color = "#1a7f37" if ok else ("#9a6700" if warn_only else "#cf222e")
        icon = "✓" if ok else ("⚠" if warn_only else "✕")
        icon_lbl.setText(icon)
        icon_lbl.setStyleSheet(f"color: {color}; font-weight: 700; background-color: transparent;")
        text_lbl.setText(text)

    def refresh(self) -> None:
        bins = [data_dir() / "bin"]
        tools = discover_proton_tools()
        ge_tools = [t for t in tools if is_proton_ge(t.display_name) or is_proton_ge(t.compat_name)]
        if ge_tools:
            self._set_status("proton", True, tr("env_proton_ge", count=len(tools), first=ge_tools[0].display_name))
        elif tools:
            self._set_status("proton", False, tr("env_proton_only_official", first=tools[0].display_name), warn_only=True)
        else:
            self._set_status("proton", False, tr("env_proton_missing"))

        runtimes = list_steam_linux_runtimes(default_steam_root())
        if runtimes:
            self._set_status("runtime", True, ", ".join(runtimes))
        else:
            self._set_status("runtime", False, tr("env_runtime_missing"), warn_only=True)

        ud = find_binary("udisksctl", bins)
        self._set_status("udisksctl", ud is not None, str(ud) if ud else tr("env_udisks_missing"), warn_only=True)

        sz = find_sevenzip(bins)
        self._set_status("sevenzip", sz is not None, str(sz) if sz else tr("env_7z_missing"), warn_only=True)

        wt = find_binary("winetricks", bins)
        self._set_status("winetricks", wt is not None, str(wt) if wt else tr("env_wt_missing"), warn_only=True)

        fonts = discover_system_jp_fonts([data_dir() / "fonts"])
        if fonts:
            self._set_status("fonts", True, ", ".join(face for _, face in fonts[:2]))
        else:
            self._set_status("fonts", False, tr("env_fonts_missing"), warn_only=True)

        self._refresh_sgdb_icon()

    def _refresh_sgdb_icon(self) -> None:
        has_key = bool(get_steamgriddb_api_key())
        color = "#1a7f37" if has_key else "#9a6700"
        self._sgdb_icon_lbl.setText("✓" if has_key else "⚠")
        self._sgdb_icon_lbl.setStyleSheet(
            f"color: {color}; font-weight: 700; background-color: transparent;"
        )

    def _save_sgdb_key(self) -> None:
        try:
            saved = set_steamgriddb_api_key(self._edit_sgdb_key.text())
        except OSError as exc:
            QMessageBox.critical(self, tr("dlg_save_failed_title"), str(exc))
            return
        self._edit_sgdb_key.setText(saved)
        self._refresh_sgdb_icon()
        QMessageBox.information(
            self,
            tr("env_sgdb_saved_title"),
            tr("env_sgdb_saved_msg") if saved else tr("env_sgdb_cleared_msg"),
        )

    def _export_log(self) -> None:
        if self._on_export_log is not None:
            self._on_export_log(self)
            return
        log_path = cache_dir() / "runtime.log"
        content = ""
        try:
            if log_path.is_file():
                content = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            content = ""
        export_log_text(self, content)


class _WinetricksWorker(QThread):
    log_line = Signal(str)
    finished_result = Signal(int, bool)  # returncode, was_cancelled

    def __init__(self, proton: ProtonTool, compat_dir: Path, verbs: list[str]) -> None:
        super().__init__()
        self.proton = proton
        self.compat_dir = compat_dir
        self.verbs = verbs
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._cancelled = False

    def _on_process(self, proc: subprocess.Popen[str]) -> None:
        should_stop = False
        with self._lock:
            self._proc = proc
            should_stop = self._cancelled
        if should_stop:
            terminate_process_group(proc)

    def stop(self) -> None:
        with self._lock:
            self._cancelled = True
            proc = self._proc
        if proc is not None:
            threading.Thread(
                target=terminate_process_group,
                args=(proc,),
                daemon=True,
            ).start()

    def run(self) -> None:
        runner = ProtonRunner(extra_bin_dirs=[data_dir() / "bin"], log=self.log_line.emit)
        pfx = resolve_wineprefix(self.compat_dir)
        try:
            res = runner.run_winetricks(
                self.proton,
                pfx,
                self.verbs,
                compat_dir=self.compat_dir,
                on_process=self._on_process,
            )
            self.finished_result.emit(res.returncode, self._cancelled)
        except Exception as exc:
            self.log_line.emit(str(exc))
            self.finished_result.emit(1, self._cancelled)
        finally:
            with self._lock:
                self._proc = None


class WinetricksDialog(QDialog):
    """GUI dialog to install common winetricks components silently in the background."""

    log_forwarded = Signal(str)

    def __init__(self, game: ManagedGame, proton: ProtonTool, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("wt_title", name=game.title_for(get_language())))
        self.setMinimumWidth(560)
        self.game = game
        self.proton = proton
        self._worker: _WinetricksWorker | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        prompt = QLabel(tr("wt_prompt", compat=game.compat_dir))
        prompt.setWordWrap(True)
        prompt.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        layout.addWidget(prompt)

        self.checks: dict[str, QPushButton] = {}
        presets = [
            ("quartz", "wt_desc_quartz"),
            ("lavfilters", "wt_desc_lavfilters"),
            ("d3dx9", "wt_desc_d3dx9"),
            ("wmp11", "wt_desc_wmp11"),
            ("fakejapanese_ipamona", "wt_desc_jpfont"),
        ]
        options_box = QFrame(self)
        options_box.setObjectName("componentCardBox")
        options_layout = QVBoxLayout(options_box)
        options_layout.setContentsMargins(12, 12, 12, 12)
        options_layout.setSpacing(8)
        for verb, desc_key in presets:
            btn = QPushButton(tr(desc_key))
            btn.setObjectName("componentOption")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFixedHeight(40)
            btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            self.checks[verb] = btn
            options_layout.addWidget(btn)
        layout.addWidget(options_box)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(12)
        self.btn_run = QPushButton(tr("wt_btn_run"))
        self.btn_run.setObjectName("primaryButton")
        self.btn_run.setFixedHeight(36)
        self.btn_run.clicked.connect(self._run)
        self.btn_close = QPushButton(tr("btn_close"))
        self.btn_close.setFixedHeight(36)
        self.btn_close.clicked.connect(self._on_close_or_cancel)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_run)
        btn_row.addWidget(self.btn_close)
        layout.addLayout(btn_row)

        self.adjustSize()
        self.resize(max(self.width(), 600), self.sizeHint().height())

    def _set_inputs_enabled(self, enabled: bool) -> None:
        for cb in self.checks.values():
            cb.setEnabled(enabled)
        self.btn_run.setEnabled(enabled)

    def _on_close_or_cancel(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            self.btn_close.setEnabled(False)
            self._worker.stop()
            return
        self.accept()

    def _run(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        verbs = [v for v, cb in self.checks.items() if cb.isChecked()]
        if not verbs:
            QMessageBox.information(self, tr("wt_none_title"), tr("wt_none_msg"))
            return
        self._set_inputs_enabled(False)
        self.btn_run.setText(tr("status_running"))
        self.btn_close.setText(tr("btn_cancel"))
        self.btn_close.setEnabled(True)
        self.log_forwarded.emit(f"[Winetricks] {self.game.name}: {' '.join(verbs)}")
        self._worker = _WinetricksWorker(self.proton, Path(self.game.compat_dir), verbs)
        self._worker.log_line.connect(self.log_forwarded.emit)
        self._worker.finished_result.connect(self._on_done)
        self._worker.start()

    def _on_done(self, rc: int, cancelled: bool) -> None:
        worker = self._worker
        self._worker = None
        if worker is not None:
            detach_qthread(worker)
        self.btn_run.setText(tr("wt_btn_run"))
        self._set_inputs_enabled(True)
        self.btn_close.setText(tr("btn_close"))
        self.btn_close.setEnabled(True)
        self.log_forwarded.emit(f"[Winetricks] {self.game.name} exited with code {rc}")
        if cancelled:
            return
        if rc == 0:
            QMessageBox.information(self, tr("wt_done_title"), tr("wt_done_msg"))
        else:
            QMessageBox.warning(self, tr("wt_warn_title"), tr("wt_warn_msg", code=rc))

    def done(self, result: int) -> None:
        worker = self._worker
        self._worker = None
        if worker is not None:
            try:
                worker.log_line.disconnect()
                worker.finished_result.disconnect()
            except (TypeError, RuntimeError):
                pass
            if worker.isRunning():
                worker.stop()
                worker.wait(500)
            detach_qthread(worker)
        super().done(result)
