"""Dialog for analyzing and applying official `.exe` game update patches."""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path

from PySide6.QtCore import QRect, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QVBoxLayout,
)

from ..core.models import ManagedGame, ProtonTool
from ..core.patcher import (
    PatchAnalysis,
    PatchResult,
    analyze_patch_exe,
    apply_patch_container,
    apply_patch_extract,
    resolve_proton_patch_target,
    sanitize_target_rel_dir,
)
from ..core.utils import terminate_process_group
from ..i18n import get_language, tr
from .widgets import SmoothProgressBar, detach_qthread


class _PatchAnalyzeWorker(QThread):
    analyzed = Signal(object)  # PatchAnalysis
    failed = Signal(str)

    def __init__(self, exe_path: Path, game: ManagedGame) -> None:
        super().__init__()
        self.exe_path = exe_path
        self.game = game

    def run(self) -> None:
        try:
            self.analyzed.emit(analyze_patch_exe(self.exe_path, self.game))
        except Exception as exc:
            self.failed.emit(str(exc))


class _PatchApplyWorker(QThread):
    log_line = Signal(str)
    completed = Signal(object)  # PatchResult
    cancelled = Signal()
    failed = Signal(str)

    def __init__(
        self,
        *,
        mode: str,
        exe_path: Path,
        game: ManagedGame,
        proton: ProtonTool | None,
        analysis: PatchAnalysis,
        target_rel_dir: str,
        required_files: list[str],
        installer_dpi: int,
    ) -> None:
        super().__init__()
        self.mode = mode
        self.exe_path = exe_path
        self.game = game
        self.proton = proton
        self.analysis = analysis
        self.target_rel_dir = target_rel_dir
        self.required_files = required_files
        self.installer_dpi = installer_dpi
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

    def terminate_process(self) -> None:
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
        proton_dir = resolve_proton_patch_target(self.game, target_rel=self.target_rel_dir)
        if proton_dir is None:
            self.failed.emit(tr("lib_proton_dir_missing_msg", path=self.game.compat_dir or "-"))
            return
        try:
            if self.mode == "extract":
                res = apply_patch_extract(
                    self.exe_path,
                    proton_dir,
                    self.analysis,
                    game=self.game,
                    log=self.log_line.emit,
                )
            else:
                if self.proton is None:
                    raise RuntimeError(tr("dlg_no_proton_simple"))
                res = apply_patch_container(
                    self.exe_path,
                    self.game,
                    self.proton,
                    self.target_rel_dir,
                    self.required_files,
                    installer_dpi=self.installer_dpi,
                    on_process=self._on_process,
                    log=self.log_line.emit,
                )
            if self._cancelled:
                self.cancelled.emit()
            else:
                self.completed.emit(res)
        except Exception as exc:
            if self._cancelled:
                self.cancelled.emit()
            else:
                self.failed.emit(str(exc))
        finally:
            with self._lock:
                self._proc = None


class PatchUpdateDialog(QDialog):
    """Analyze an official update `.exe` and apply it via direct extraction or container."""

    log_forwarded = Signal(str)

    def __init__(
        self,
        game: ManagedGame,
        exe_path: Path,
        proton: ProtonTool | None,
        installer_dpi: int = 96,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.game = game
        self.exe_path = exe_path
        self.proton = proton
        self.installer_dpi = installer_dpi
        self.analysis: PatchAnalysis | None = None
        self._analyze_worker: _PatchAnalyzeWorker | None = None
        self._apply_worker: _PatchApplyWorker | None = None

        self.setWindowTitle(tr("patch_title", name=game.title_for(get_language())))
        self.setMinimumSize(720, 480)
        self.resize(820, 560)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        info_box = QGroupBox(tr("patch_group_info"))
        self._info_box = info_box
        info_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        form = QGridLayout(info_box)
        self._info_form = form
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(10)
        form.setColumnStretch(0, 0)
        form.setColumnStretch(1, 1)
        self._key_labels: list[QLabel] = []

        def _add_info_row(row_idx: int, key_text: str, field_widget, *, align_center: bool = False) -> None:
            if key_text:
                lbl_k = QLabel(key_text)
                v_align = Qt.AlignmentFlag.AlignVCenter if align_center else Qt.AlignmentFlag.AlignTop
                lbl_k.setAlignment(Qt.AlignmentFlag.AlignRight | v_align)
                self._key_labels.append(lbl_k)
                form.addWidget(lbl_k, row_idx, 0, Qt.AlignmentFlag.AlignRight | v_align)
            if isinstance(field_widget, QLabel):
                field_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
                form.addWidget(field_widget, row_idx, 1)
            elif hasattr(field_widget, "addWidget"):
                form.addLayout(field_widget, row_idx, 1)
            else:
                form.addWidget(field_widget, row_idx, 1)

        self.lbl_pkg = QLabel(str(exe_path))
        self.lbl_pkg.setWordWrap(True)
        self.lbl_pkg.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.lbl_pkg.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        _add_info_row(0, tr("patch_row_file"), self.lbl_pkg)

        proton_dir = resolve_proton_patch_target(game)
        self.lbl_dest = QLabel(str(proton_dir) if proton_dir is not None else "-")
        self.lbl_dest.setWordWrap(True)
        self.lbl_dest.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.lbl_dest.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        _add_info_row(1, tr("patch_row_dest"), self.lbl_dest)

        self.lbl_engine = QLabel(tr("patch_analyzing"))
        _add_info_row(2, tr("patch_row_engine"), self.lbl_engine)

        mode_row = QHBoxLayout()
        mode_row.setContentsMargins(0, 0, 0, 0)
        mode_row.setSpacing(12)
        self.mode_group = QButtonGroup(self)
        self.radio_extract = QRadioButton(tr("patch_mode_extract"))
        self.radio_container = QRadioButton(tr("patch_mode_container"))
        self.mode_group.addButton(self.radio_extract)
        self.mode_group.addButton(self.radio_container)
        self.radio_extract.toggled.connect(self._on_mode_changed)
        mode_row.addWidget(self.radio_extract)
        mode_row.addWidget(self.radio_container)
        mode_row.addStretch(1)
        _add_info_row(3, tr("patch_row_mode"), mode_row, align_center=True)

        self.edit_target = QLineEdit()
        self.edit_target.setFixedHeight(36)
        self.edit_target.setPlaceholderText(r"C:\Brand\GameFolder")
        self.edit_target.textChanged.connect(self._on_target_text_changed)
        _add_info_row(4, tr("patch_row_target"), self.edit_target, align_center=True)

        self.lbl_notes = QLabel("")
        self.lbl_notes.setWordWrap(True)
        self.lbl_notes.setObjectName("mutedHint")
        self.lbl_notes.setVisible(False)
        _add_info_row(5, "", self.lbl_notes)
        layout.addWidget(info_box)

        self.lbl_files_hdr = QLabel(tr("patch_files_header", total=0, overwrite=0, added=0))
        layout.addWidget(self.lbl_files_hdr)

        self.files_edit = QPlainTextEdit()
        self.files_edit.setObjectName("patchFilesEdit")
        self.files_edit.setMinimumHeight(100)
        self.files_edit.setPlaceholderText(tr("patch_files_ph"))
        layout.addWidget(self.files_edit, 1)

        self.lbl_files_hint = QLabel(tr("patch_files_hint"))
        self.lbl_files_hint.setWordWrap(True)
        self.lbl_files_hint.setObjectName("mutedHint")
        layout.addWidget(self.lbl_files_hint)

        self.progress = SmoothProgressBar(height=16)
        self.progress.setRange(0, 0)
        layout.addWidget(self.progress)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(12)
        self.btn_stop = QPushButton(tr("overlay_btn_stop"))
        self.btn_stop.setObjectName("dangerButton")
        self.btn_stop.setFixedHeight(36)
        self.btn_stop.setVisible(False)
        self.btn_stop.clicked.connect(self._stop_running)
        btn_row.addWidget(self.btn_stop)
        btn_row.addStretch(1)

        self.btn_apply = QPushButton(tr("patch_btn_start"))
        self.btn_apply.setObjectName("primaryButton")
        self.btn_apply.setFixedHeight(36)
        self.btn_apply.setEnabled(False)
        self.btn_apply.clicked.connect(self._start_apply)
        self.btn_close = QPushButton(tr("btn_close"))
        self.btn_close.setFixedHeight(36)
        self.btn_close.clicked.connect(self.accept)
        btn_row.addWidget(self.btn_apply)
        btn_row.addWidget(self.btn_close)
        layout.addLayout(btn_row)

        self._begin_analyze()

    def _sync_wrapped_label_heights(self) -> None:
        key_w = max((lbl.sizeHint().width() for lbl in self._key_labels), default=110)
        box_inner = max(240, self._info_box.contentsRect().width() - key_w - 40)
        for lbl in (self.lbl_pkg, self.lbl_dest):
            lbl.ensurePolished()
            col_w = lbl.width() if lbl.width() > 100 else box_inner
            eff_w = max(200, min(col_w, box_inner))
            font = lbl.font()
            font.setBold(True)
            fm = QFontMetrics(font)
            rect = fm.boundingRect(
                QRect(0, 0, eff_w, 10000),
                int(Qt.TextFlag.TextWordWrap | Qt.TextFlag.TextWrapAnywhere),
                lbl.text() or " ",
            )
            h = max(fm.lineSpacing(), rect.height()) + 8
            lbl.setMinimumHeight(h)
            lbl.setMaximumHeight(h + 12)
        self._info_form.invalidate()
        self._info_box.updateGeometry()
        if self.layout() is not None:
            self.layout().activate()
        min_h = self.minimumSizeHint().height()
        if min_h > self.height():
            self.resize(self.width(), min_h)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self, self._sync_wrapped_label_heights)
        QTimer.singleShot(40, self, self._sync_wrapped_label_heights)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_wrapped_label_heights()

    def _append_log(self, line: str) -> None:
        self.log_forwarded.emit(line)

    def _begin_analyze(self) -> None:
        self._analyze_worker = _PatchAnalyzeWorker(self.exe_path, self.game)
        self._analyze_worker.analyzed.connect(self._on_analyzed)
        self._analyze_worker.failed.connect(self._on_analyze_failed)
        self._analyze_worker.start()

    def _on_analyzed(self, analysis: PatchAnalysis) -> None:
        worker = self._analyze_worker
        self._analyze_worker = None
        if worker is not None:
            detach_qthread(worker)
        self.analysis = analysis
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setVisible(False)

        tool_suffix = f" ({analysis.extract_tool})" if analysis.extract_tool else ""
        self.lbl_engine.setText(f"{analysis.engine}{tool_suffix}")
        self.edit_target.setText("C:\\" + analysis.target_rel_dir.replace("/", "\\"))

        self.radio_extract.setEnabled(analysis.can_direct_extract)
        if analysis.recommended_mode == "extract" and analysis.can_direct_extract:
            self.radio_extract.setChecked(True)
        else:
            self.radio_container.setChecked(True)
        self._on_mode_changed()

        if analysis.notes:
            self.lbl_notes.setText("\n".join(analysis.notes))
            self.lbl_notes.setVisible(True)
        else:
            self.lbl_notes.setVisible(False)

        self.lbl_files_hdr.setText(
            tr(
                "patch_files_header",
                total=len(analysis.required_files),
                overwrite=len(analysis.existing_matches),
                added=len(analysis.new_files),
            )
        )
        self.files_edit.setPlainText("\n".join(analysis.required_files))
        self.btn_apply.setEnabled(True)
        self._sync_wrapped_label_heights()
        self._append_log(
            f"[Patch] {self.game.name}: {self.exe_path.name} -> {analysis.engine}{tool_suffix} "
            f"(mode={analysis.recommended_mode}, files={len(analysis.required_files)})"
        )

    def _on_analyze_failed(self, err: str) -> None:
        worker = self._analyze_worker
        self._analyze_worker = None
        if worker is not None:
            detach_qthread(worker)
        self.progress.setVisible(False)
        self.lbl_engine.setText(tr("status_failed"))
        self._append_log(f"[Patch] Analyze failed ({self.exe_path.name}): {err}")
        QMessageBox.critical(self, tr("dlg_fail_title"), err)

    def _on_target_text_changed(self, text: str) -> None:
        proton_dir = resolve_proton_patch_target(self.game, target_rel=text.strip())
        if proton_dir is not None:
            self.lbl_dest.setText(str(proton_dir))
            self._sync_wrapped_label_heights()

    def _on_mode_changed(self) -> None:
        is_container = self.radio_container.isChecked()
        self.edit_target.setEnabled(is_container)
        self.files_edit.setReadOnly(not is_container)

    def _start_apply(self) -> None:
        if self.analysis is None or (self._apply_worker is not None and self._apply_worker.isRunning()):
            return
        mode = "extract" if self.radio_extract.isChecked() and self.analysis.can_direct_extract else "container"
        if mode == "container" and self.proton is None:
            QMessageBox.warning(self, tr("dlg_no_proton_title"), tr("dlg_no_proton_simple"))
            return

        required = [
            line.strip()
            for line in self.files_edit.toPlainText().splitlines()
            if line.strip()
        ]
        target_text = self.edit_target.text().strip() or self.analysis.target_rel_dir

        self.btn_apply.setEnabled(False)
        self.btn_close.setEnabled(False)
        self.radio_extract.setEnabled(False)
        self.radio_container.setEnabled(False)
        self.edit_target.setEnabled(False)
        self.files_edit.setReadOnly(True)
        self.btn_stop.setEnabled(True)
        self.btn_stop.setVisible(mode == "container")
        self.progress.setRange(0, 0)
        self.progress.setVisible(True)
        self._sync_wrapped_label_heights()
        self._append_log(f"[Patch] Start {mode} update for {self.game.name}: {self.exe_path}")
        if mode == "container":
            clean_rel = sanitize_target_rel_dir(target_text, self.analysis.target_rel_dir or self.game.game_id or "GalgamePatch")
            win_target = "C:\\" + clean_rel.replace("/", "\\")
            clipboard = QApplication.clipboard()
            if clipboard is not None:
                clipboard.setText(win_target)
                self._append_log(tr("log_patch_copied_path", path=win_target))

        self._apply_worker = _PatchApplyWorker(
            mode=mode,
            exe_path=self.exe_path,
            game=self.game,
            proton=self.proton,
            analysis=self.analysis,
            target_rel_dir=target_text,
            required_files=required,
            installer_dpi=self.installer_dpi,
        )
        self._apply_worker.log_line.connect(self._append_log)
        self._apply_worker.completed.connect(self._on_applied)
        self._apply_worker.cancelled.connect(self._on_apply_cancelled)
        self._apply_worker.failed.connect(self._on_apply_failed)
        self._apply_worker.start()

    def _stop_running(self) -> None:
        if self._apply_worker is not None:
            self.btn_stop.setEnabled(False)
            self._apply_worker.terminate_process()

    def _release_apply_worker(self) -> None:
        worker = self._apply_worker
        self._apply_worker = None
        if worker is not None:
            detach_qthread(worker)

    def _restore_controls(self) -> None:
        self.progress.setRange(0, 100)
        self.progress.setValue(100)
        self.progress.setVisible(False)
        self.btn_stop.setVisible(False)
        self.btn_stop.setEnabled(True)
        self.btn_apply.setEnabled(True)
        self.btn_close.setEnabled(True)
        if self.analysis is not None:
            self.radio_extract.setEnabled(self.analysis.can_direct_extract)
        self.radio_container.setEnabled(True)
        self._on_mode_changed()
        self._sync_wrapped_label_heights()

    def _on_applied(self, res: PatchResult) -> None:
        self._release_apply_worker()
        self._restore_controls()
        msg = tr(
            "patch_done_msg",
            overwritten=len(res.overwritten),
            added=len(res.added),
        )
        if res.proton_sync_dir:
            msg += "\n" + tr("patch_done_proton", path=res.proton_sync_dir)
        if res.reg_updated > 0:
            msg += "\n" + tr("patch_done_reg", count=res.reg_updated)
        self._append_log(f"[Patch] Completed for {self.game.name}: {msg.replace(chr(10), ' | ')}")
        QMessageBox.information(self, tr("dlg_done_title"), msg)

    def _on_apply_cancelled(self) -> None:
        self._release_apply_worker()
        self._restore_controls()
        self._append_log(f"[Patch] Cancelled for {self.game.name}")

    def _on_apply_failed(self, err: str) -> None:
        self._release_apply_worker()
        self._restore_controls()
        self._append_log(err)
        QMessageBox.critical(self, tr("dlg_fail_title"), err)

    def done(self, result: int) -> None:
        apply_w = self._apply_worker
        self._apply_worker = None
        if apply_w is not None:
            try:
                apply_w.log_line.disconnect()
                apply_w.completed.disconnect()
                apply_w.cancelled.disconnect()
                apply_w.failed.disconnect()
            except (TypeError, RuntimeError):
                pass
            if apply_w.isRunning():
                apply_w.terminate_process()
                apply_w.wait(500)
            detach_qthread(apply_w)
        analyze_w = self._analyze_worker
        self._analyze_worker = None
        if analyze_w is not None:
            try:
                analyze_w.analyzed.disconnect()
                analyze_w.failed.disconnect()
            except (TypeError, RuntimeError):
                pass
            if analyze_w.isRunning():
                analyze_w.wait(500)
            detach_qthread(analyze_w)
        super().done(result)
