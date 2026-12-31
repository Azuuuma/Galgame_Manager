"""Custom Qt widgets for Galgame_Manager."""

from __future__ import annotations

import math
import os
import time
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import (
    QAbstractProxyModel,
    QDateTime,
    QEvent,
    QLocale,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    QThread,
    QTimer,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QDragEnterEvent,
    QDropEvent,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QAbstractScrollArea,
    QApplication,
    QComboBox,
    QFileDialog,
    QFileSystemModel,
    QHeaderView,
    QLabel,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollBar,
    QSizePolicy,
    QStyle,
    QStyleOptionButton,
    QStyledItemDelegate,
    QTreeView,
    QWidget,
)

from ..config import default_downloads_dir
from ..core.disc_image import (
    INSTALLER_EXTENSIONS,
    SPLIT_MDF_RE,
    SUPPORTED_EXTENSIONS,
    normalize_disc_inputs,
)
from ..core.models import DiscImage
from ..core.utils import format_bytes
from ..i18n import tr


_DETACHED_THREADS: list[QThread] = []


def is_qthread_running(worker: QThread | None) -> bool:
    """Return True if `worker` is alive and running, safely ignoring deleted C++ wrappers."""
    if worker is None:
        return False
    try:
        return bool(worker.isRunning())
    except RuntimeError:
        return False


def stop_qthread_gracefully(worker: QThread | None) -> None:
    """Request cooperative cancellation/stop on a QThread without calling unsafe terminate()."""
    if not is_qthread_running(worker):
        return
    assert worker is not None
    for attr in ("stop", "cancel", "terminate_process"):
        fn = getattr(worker, attr, None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass
            break
    try:
        worker.requestInterruption()
    except RuntimeError:
        pass


def wait_qthreads_with_budget(
    workers: Iterable[QThread],
    timeout_ms: int = 1500,
) -> list[QThread]:
    """Wait across `workers` sharing one total deadline; return any threads still running."""
    unique: list[QThread] = []
    seen_ids: set[int] = set()
    for w in workers:
        if w is None or id(w) in seen_ids:
            continue
        seen_ids.add(id(w))
        if is_qthread_running(w):
            unique.append(w)
    if not unique:
        return []
    deadline = time.monotonic() + max(0, int(timeout_ms)) / 1000.0
    still_running: list[QThread] = []
    for w in unique:
        if not is_qthread_running(w):
            continue
        rem_ms = int(round((deadline - time.monotonic()) * 1000.0))
        if rem_ms > 0:
            try:
                w.wait(rem_ms)
            except RuntimeError:
                continue
        if is_qthread_running(w):
            still_running.append(w)
    return still_running


def detach_qthread(worker: QThread) -> None:
    """Keep a Python reference to a finishing QThread until it exits cleanly without terminate()."""
    if not is_qthread_running(worker):
        try:
            worker.deleteLater()
        except RuntimeError:
            pass
        return
    if worker not in _DETACHED_THREADS:
        _DETACHED_THREADS.append(worker)

    def _release(w: QThread = worker) -> None:
        if w in _DETACHED_THREADS:
            _DETACHED_THREADS.remove(w)
        try:
            w.deleteLater()
        except RuntimeError:
            pass

    try:
        worker.finished.connect(_release)
        if worker.isFinished():
            _release()
    except RuntimeError:
        if worker in _DETACHED_THREADS:
            _DETACHED_THREADS.remove(worker)


def cleanup_detached_qthreads(timeout_ms: int = 1000) -> list[QThread]:
    """Request stop on all detached QThreads, wait up to `timeout_ms`, and return any still running."""
    snapshot = list(_DETACHED_THREADS)
    for w in snapshot:
        stop_qthread_gracefully(w)
    still_running = wait_qthreads_with_budget(snapshot, timeout_ms=timeout_ms)
    running_ids = {id(w) for w in still_running}
    for w in snapshot:
        if id(w) not in running_ids and w in _DETACHED_THREADS:
            _DETACHED_THREADS.remove(w)
            try:
                w.deleteLater()
            except RuntimeError:
                pass
    return still_running


def make_form_key_label(text: str, *, align_top: bool = False) -> QLabel:
    """Create a muted right-aligned plain-text form label shared by settings/status dialogs."""
    lbl = QLabel(text)
    lbl.setTextFormat(Qt.TextFormat.PlainText)
    v_align = Qt.AlignmentFlag.AlignTop if align_top else Qt.AlignmentFlag.AlignVCenter
    lbl.setAlignment(Qt.AlignmentFlag.AlignRight | v_align)
    lbl.setStyleSheet("color: #57606a; font-weight: 700; background-color: transparent;")
    return lbl


class DropdownActionButton(QPushButton):
    """Push button with a clean right-aligned V-chevron matching QComboBox without a tinted cap."""

    def __init__(self, text: str = "", parent=None, *, chevron_space: int = 26) -> None:
        super().__init__(text, parent)
        self._chevron_space = chevron_space
        self._menu_open = False
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def set_menu_open(self, opened: bool) -> None:
        if self._menu_open != opened:
            self._menu_open = opened
            self.update()

    def sizeHint(self) -> QSize:
        base = super().sizeHint()
        text_w = self.fontMetrics().horizontalAdvance(self.text()) if self.text() else 0
        return QSize(max(base.width(), text_w + self._chevron_space + 32), base.height())

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        opt = QStyleOptionButton()
        self.initStyleOption(opt)

        enabled = self.isEnabled()
        hovered = bool(opt.state & QStyle.StateFlag.State_MouseOver) and enabled
        sunken = bool(opt.state & QStyle.StateFlag.State_Sunken) and enabled
        active = self._menu_open and enabled

        if not enabled:
            bg = QColor("#f6f8fa")
            border = QColor("#d8dee4")
            text_fg = QColor("#8c959f")
            arrow_fg = QColor("#8c959f")
        elif active:
            bg = QColor("#ddf4ff")
            border = QColor("#0969da")
            text_fg = QColor("#1f2328")
            arrow_fg = QColor("#57606a")
        elif sunken:
            bg = QColor("#e5e8eb")
            border = QColor("#8c959f")
            text_fg = QColor("#1f2328")
            arrow_fg = QColor("#57606a")
        elif hovered:
            bg = QColor("#f3f4f6")
            border = QColor("#8c959f")
            text_fg = QColor("#1f2328")
            arrow_fg = QColor("#57606a")
        else:
            bg = QColor("#ffffff")
            border = QColor("#d0d7de")
            text_fg = QColor("#1f2328")
            arrow_fg = QColor("#57606a")

        outer = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = 6.0
        painter.setPen(QPen(border, 1.0))
        painter.setBrush(bg)
        painter.drawRoundedRect(outer, radius, radius)

        text = self.text()
        if text:
            text_rect = QRectF(
                outer.left() + 8.0,
                outer.top(),
                max(0.0, outer.width() - float(self._chevron_space) - 8.0),
                outer.height(),
            )
            painter.setPen(text_fg)
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignCenter, text)

        # Draw crisp open rounded V-chevron matching QComboBox::down-arrow
        cx = outer.right() - float(self._chevron_space) / 2.0
        cy = outer.center().y() + 0.5
        half_w = 4.3
        half_h = 2.0
        chevron = QPainterPath()
        chevron.moveTo(QPointF(cx - half_w, cy - half_h))
        chevron.lineTo(QPointF(cx, cy + half_h))
        chevron.lineTo(QPointF(cx + half_w, cy - half_h))
        pen = QPen(
            arrow_fg,
            1.7,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(chevron)
        painter.end()


def extract_dropped_game_paths(event) -> list[Path]:
    """Return dropped local directories or `.exe` files from a Qt drag/drop event."""
    if not event.mimeData().hasUrls():
        return []
    valid: list[Path] = []
    for url in event.mimeData().urls():
        if not url.isLocalFile():
            continue
        p = Path(url.toLocalFile())
        if p.is_dir() or (p.is_file() and p.suffix.lower() == ".exe"):
            valid.append(p)
    return valid


def export_log_text(parent: QWidget, content: str) -> None:
    """Prompt the user for a destination path and export background log text."""
    if not content.strip():
        QMessageBox.information(parent, tr("dlg_export_log_title"), tr("dlg_export_log_empty"))
        return
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    default_path = str(default_downloads_dir() / f"Galgame_Manager_{stamp}.log")
    target = save_file_dialog(
        parent,
        tr("dlg_export_log_title"),
        default_path,
        tr("dlg_export_log_filter"),
    )
    if not target:
        return
    try:
        Path(target).write_text(content, encoding="utf-8")
        QMessageBox.information(parent, tr("dlg_done_title"), tr("dlg_export_log_ok", path=target))
    except OSError as exc:
        QMessageBox.critical(parent, tr("dlg_fail_title"), str(exc))


class DiscListWidget(QListWidget):
    """Drag-and-drop reorderable list of logical optical discs and local EXE installer folders."""

    discs_changed = Signal()
    error_occurred = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setWordWrap(True)
        self.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSpacing(6)
        self.model().rowsMoved.connect(self._on_rows_moved)

    def _recompute_item_heights(self) -> None:
        vw = self.viewport().width()
        # Reserve width for list padding (6+6), item padding (10+10), border (2), spacing (12), and CJK wrap slack.
        avail_w = max(160, vw - 64)
        fm = self.fontMetrics()
        flags = Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        default_item_h = max(64, fm.lineSpacing() * 2 + 34)
        heights: list[int] = []
        for i in range(self.count()):
            item = self.item(i)
            if item is None:
                continue
            rect = fm.boundingRect(QRect(0, 0, avail_w, 10000), flags, item.text())
            # Include QListWidget::item vertical padding (10+10), border (2), line-height and HiDPI slack.
            h = max(64, rect.height() + 34)
            item.setSizeHint(QSize(0, h))
            heights.append(h)

        # Exact 2-slot height so top/middle/bottom inner gaps all equal 12px (padding 6 + spacing 6)
        if len(heights) >= 2:
            two_slots_h = heights[0] + heights[1]
        elif len(heights) == 1:
            two_slots_h = heights[0] + default_item_h
        else:
            two_slots_h = default_item_h * 2
        # 2 items + padding(6*2) + spacing(6*4) + border(1*2) = two_slots_h + 38
        target_h = two_slots_h + 38
        if self.minimumHeight() != target_h or self.maximumHeight() != target_h:
            self.setFixedHeight(target_h)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._recompute_item_heights()
        QTimer.singleShot(0, self, self._recompute_item_heights)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._recompute_item_heights()
        QTimer.singleShot(0, self, self._recompute_item_heights)

    def _on_rows_moved(self, *_args) -> None:
        self.refresh_labels()
        self.discs_changed.emit()

    def add_paths(self, paths: list[Path], auto_sort: bool = True) -> None:
        if not paths:
            return
        try:
            incoming = normalize_disc_inputs(paths, auto_sort=auto_sort)
        except Exception as exc:
            self.error_occurred.emit(str(exc))
            return

        existing_keys = {d.primary_path.resolve() for d in self.get_discs()}
        added = False
        for disc in incoming:
            key = disc.primary_path.resolve()
            if key in existing_keys:
                continue
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, disc)
            self.addItem(item)
            existing_keys.add(key)
            added = True

        if added:
            self.refresh_labels()
            self.discs_changed.emit()

    def get_discs(self) -> list[DiscImage]:
        out: list[DiscImage] = []
        for i in range(self.count()):
            disc = self.item(i).data(Qt.ItemDataRole.UserRole)
            if isinstance(disc, DiscImage):
                out.append(disc)
        return out

    def remove_selected(self) -> None:
        row = self.currentRow()
        if row < 0:
            return
        self.takeItem(row)
        self.refresh_labels()
        self.discs_changed.emit()

    def clear_discs(self) -> None:
        self.clear()
        self._recompute_item_heights()
        self.discs_changed.emit()

    def refresh_labels(self) -> None:
        for i in range(self.count()):
            item = self.item(i)
            if item is None:
                continue
            disc = item.data(Qt.ItemDataRole.UserRole)
            if not isinstance(disc, DiscImage):
                continue
            fs = disc.layout.filesystem if disc.layout else "UNKNOWN"
            mode = disc.layout.mode_name if disc.layout else "?"
            label = disc.volume_label or tr("disc_no_label")
            if disc.is_local_dir:
                badge = tr("disc_badge_exe")
                prefix = f"EXE {i + 1}"
            else:
                badge = tr("disc_badge_direct") if disc.can_direct_mount else tr("disc_badge_convert")
                prefix = f"Disc {i + 1}"
            desc_extra = f" + {disc.descriptor_path.name}" if disc.descriptor_path else ""
            line2 = tr(
                "disc_item_line2",
                fmt=disc.format_tag,
                fs=fs,
                mode=mode,
                label=label,
                size=format_bytes(disc.total_size),
                badge=badge,
            )
            item.setText(f"{prefix}   {disc.display_name}{desc_extra}\n{line2}")
            if disc.notes:
                item.setToolTip("\n".join(disc.notes))
        self._recompute_item_heights()
        QTimer.singleShot(0, self, self._recompute_item_heights)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.isLocalFile():
                    p = Path(url.toLocalFile())
                    suf = p.suffix.lower()
                    if (
                        p.is_dir()
                        or suf in SUPPORTED_EXTENSIONS
                        or suf in INSTALLER_EXTENSIONS
                        or SPLIT_MDF_RE.match(p.suffix)
                    ):
                        event.acceptProposedAction()
                        return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        if event.mimeData().hasUrls():
            paths = [Path(u.toLocalFile()) for u in event.mimeData().urls() if u.isLocalFile()]
            self.add_paths(paths, auto_sort=True)
            event.acceptProposedAction()
            return
        super().dropEvent(event)


FILE_DIALOG_MIN_SIZE = (832, 520)
FILE_DIALOG_SIZE = (910, 572)


class _ComboPopupGapFilter(QObject):
    """Add a 4px vertical gap between a standard QComboBox and its dropdown popup."""

    def __init__(self, combo: QComboBox, popup: QWidget) -> None:
        super().__init__(popup)
        self._combo = combo
        self._popup = popup

    def eventFilter(self, obj, event) -> bool:
        if obj is self._popup and event.type() == QEvent.Type.Show:
            g_top = self._combo.mapToGlobal(QPoint(0, 0)).y()
            g_bot = self._combo.mapToGlobal(QPoint(0, self._combo.height())).y()
            if self._popup.y() >= g_bot - 2:
                self._popup.move(self._popup.x(), g_bot + 4)
            elif self._popup.y() + self._popup.height() <= g_top + 2:
                self._popup.move(self._popup.x(), max(0, g_top - self._popup.height() - 4))
        return super().eventFilter(obj, event)


def _configure_transparent_combo_popup(combo: QComboBox) -> None:
    """Make a QComboBox's popup container transparent with a 4px gap and no corner artifacts."""
    view = combo.view()
    if view is None:
        return
    view.setAutoFillBackground(False)
    if view.viewport() is not None:
        view.viewport().setAutoFillBackground(False)
    popup = view.window()
    if popup is not None and popup is not combo.window():
        popup.setWindowFlags(
            popup.windowFlags()
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.NoDropShadowWindowHint
        )
        popup.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        popup.setAutoFillBackground(False)
        gap_filter = _ComboPopupGapFilter(combo, popup)
        popup.installEventFilter(gap_filter)


class _FileDateFallbackDelegate(QStyledItemDelegate):
    """Fill missing Date Modified cells in QFileDialog's treeView via direct stat fallback."""

    def initStyleOption(self, option, index) -> None:
        super().initStyleOption(option, index)
        if index.column() != 3 or (option.text and option.text.strip()):
            return
        src_model = index.model()
        src_index = index
        while isinstance(src_model, QAbstractProxyModel):
            src_index = src_model.mapToSource(src_index)
            src_model = src_model.sourceModel()
        if not isinstance(src_model, QFileSystemModel):
            return
        file_path = src_model.filePath(src_index)
        if not file_path:
            return
        try:
            st = os.stat(file_path)
        except OSError:
            try:
                st = os.lstat(file_path)
            except OSError:
                return
        dt = QDateTime.fromSecsSinceEpoch(int(st.st_mtime))
        if dt.isValid():
            option.text = QLocale().toString(dt, QLocale.FormatType.ShortFormat)


def _configure_file_dialog_columns(tree: QTreeView) -> None:
    header = tree.header()
    if header is None or header.count() < 4:
        return
    header.setStretchLastSection(False)
    header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    for col, width in ((1, 90), (2, 95), (3, 165)):
        header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
        header.resizeSection(col, width)


def _build_file_dialog(
    parent,
    title: str,
    directory: str,
    *,
    file_mode: QFileDialog.FileMode,
    accept_mode: QFileDialog.AcceptMode = QFileDialog.AcceptMode.AcceptOpen,
    name_filter: str = "",
) -> QFileDialog:
    target_dir = directory or str(default_downloads_dir())
    dlg = QFileDialog(parent, title)
    dlg.setOption(QFileDialog.Option.DontUseNativeDialog, True)
    dlg.setFileMode(file_mode)
    dlg.setAcceptMode(accept_mode)
    if name_filter:
        dlg.setNameFilter(name_filter)
    dlg.setDirectory(target_dir)
    dlg.setMinimumSize(*FILE_DIALOG_MIN_SIZE)
    dlg.resize(*FILE_DIALOG_SIZE)
    for combo in dlg.findChildren(QComboBox):
        _configure_transparent_combo_popup(combo)
    icon_size = QSize(24, 24)
    sidebar = dlg.findChild(QListView, "sidebar")
    if sidebar is not None and sidebar.iconSize().isValid() and sidebar.iconSize().width() >= 20:
        icon_size = sidebar.iconSize()
    elif sidebar is not None:
        sidebar.setIconSize(icon_size)
    for view_name in ("treeView", "listView"):
        view = dlg.findChild(QAbstractItemView, view_name)
        if view is not None:
            view.setIconSize(icon_size)
    tree = dlg.findChild(QTreeView, "treeView")
    if tree is not None:
        tree.setItemDelegateForColumn(3, _FileDateFallbackDelegate(tree))
        _configure_file_dialog_columns(tree)
        QTimer.singleShot(0, tree, lambda t=tree: _configure_file_dialog_columns(t))
    return dlg


def open_file_dialog(parent, title: str, directory: str, name_filter: str = "") -> str:
    dlg = _build_file_dialog(
        parent,
        title,
        directory,
        file_mode=QFileDialog.FileMode.ExistingFile,
        name_filter=name_filter,
    )
    try:
        if dlg.exec() == QFileDialog.DialogCode.Accepted:
            files = dlg.selectedFiles()
            return files[0] if files else ""
        return ""
    finally:
        dlg.deleteLater()


def open_dir_dialog(parent, title: str, directory: str) -> str:
    dlg = _build_file_dialog(
        parent,
        title,
        directory,
        file_mode=QFileDialog.FileMode.Directory,
    )
    dlg.setOption(QFileDialog.Option.ShowDirsOnly, True)
    try:
        if dlg.exec() == QFileDialog.DialogCode.Accepted:
            files = dlg.selectedFiles()
            return files[0] if files else ""
        return ""
    finally:
        dlg.deleteLater()


def save_file_dialog(parent, title: str, directory: str, name_filter: str = "") -> str:
    dlg = _build_file_dialog(
        parent,
        title,
        directory,
        file_mode=QFileDialog.FileMode.AnyFile,
        accept_mode=QFileDialog.AcceptMode.AcceptSave,
        name_filter=name_filter,
    )
    try:
        if dlg.exec() == QFileDialog.DialogCode.Accepted:
            files = dlg.selectedFiles()
            return files[0] if files else ""
        return ""
    finally:
        dlg.deleteLater()


class CleanComboBox(QComboBox):
    """QComboBox using a unified QMenu popup with a guaranteed 4px gap on Wayland and X11."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._popup_closed_at: float = 0.0

    def _set_popup_open(self, opened: bool) -> None:
        self.setProperty("popupOpen", opened)
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.isEnabled():
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.isEnabled():
            if self.rect().contains(event.position().toPoint()):
                self.showPopup()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def showPopup(self) -> None:
        if not self.isEnabled() or self.count() <= 0:
            return
        if time.monotonic() - self._popup_closed_at < 0.22:
            return
        menu = QMenu(self)
        model = self.model()
        actions = []
        for idx in range(self.count()):
            act = menu.addAction(self.itemText(idx).replace("&", "&&"))
            act.setData(idx)
            if model is not None:
                flags = model.flags(model.index(idx, self.modelColumn()))
                act.setEnabled(bool(flags & Qt.ItemFlag.ItemIsEnabled))
            actions.append(act)

        cur_idx = self.currentIndex()
        if 0 <= cur_idx < len(actions):
            menu.setActiveAction(actions[cur_idx])

        menu.ensurePolished()
        menu.setFixedWidth(max(self.width(), menu.sizeHint().width()))
        menu_h = menu.sizeHint().height()

        screen = self.screen() or QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen is not None else None
        g_top = self.mapToGlobal(QPoint(0, 0)).y()
        g_bot = self.mapToGlobal(QPoint(0, self.height())).y()
        if (
            avail is not None
            and g_bot + 4 + menu_h > avail.bottom()
            and g_top - 4 - menu_h >= avail.top()
        ):
            pos = self.mapToGlobal(QPoint(0, -(menu_h + 4)))
        else:
            pos = self.mapToGlobal(QPoint(0, self.height() + 4))

        self._set_popup_open(True)
        chosen = None
        try:
            chosen = menu.exec(pos)
        finally:
            self._popup_closed_at = time.monotonic()
            self._set_popup_open(False)
            menu.deleteLater()

        if chosen is not None:
            picked = chosen.data()
            if isinstance(picked, int) and 0 <= picked < self.count():
                if picked != self.currentIndex():
                    self.setCurrentIndex(picked)
                self.activated.emit(picked)


class SmoothProgressBar(QWidget):
    """Rounded progress bar whose fill is strictly clipped inside its pill track.

    Avoids the Qt6 QSS indeterminate QProgressBar bug where the blue chunk
    overflows past rounded corners and splits across both ends.
    """

    def __init__(self, parent=None, *, height: int = 16) -> None:
        super().__init__(parent)
        self._min = 0
        self._max = 100
        self._val = 0
        self._phase = 0.0
        self.setFixedHeight(height)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._tick)

    def setRange(self, minimum: int, maximum: int) -> None:
        self._min = minimum
        self._max = maximum
        self._sync_timer()
        self.update()

    def setValue(self, value: int) -> None:
        self._val = value
        self.update()

    def _is_indeterminate(self) -> bool:
        return self._min == 0 and self._max == 0

    def _sync_timer(self) -> None:
        if self.isVisible() and self._is_indeterminate():
            if not self._timer.isActive():
                self._timer.start()
        elif self._timer.isActive():
            self._timer.stop()

    def _tick(self) -> None:
        self._phase = (self._phase + 0.065) % (2.0 * math.pi)
        self.update()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_timer()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        if self._timer.isActive():
            self._timer.stop()

    def paintEvent(self, event) -> None:
        w = float(self.width())
        h = float(self.height())
        if w <= 2.0 or h <= 2.0:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        outer = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
        radius = min(6.0, outer.height() / 2.0)

        track_path = QPainterPath()
        track_path.addRoundedRect(outer, radius, radius)
        painter.fillPath(track_path, QColor("#eaeef2"))

        inner = outer.adjusted(1.5, 1.5, -1.5, -1.5)
        if inner.width() > 2.0 and inner.height() > 2.0:
            inner_r = max(1.0, min(radius - 1.0, inner.height() / 2.0))
            clip_path = QPainterPath()
            clip_path.addRoundedRect(inner, inner_r, inner_r)
            painter.save()
            painter.setClipPath(clip_path)

            if self._is_indeterminate():
                bar_w = max(44.0, inner.width() * 0.28)
                travel = max(0.0, inner.width() - bar_w)
                t = 0.5 - 0.5 * math.cos(self._phase)
                bar_rect = QRectF(inner.left() + travel * t, inner.top(), bar_w, inner.height())
                bar_path = QPainterPath()
                bar_path.addRoundedRect(bar_rect, inner_r, inner_r)
                painter.fillPath(bar_path, QColor("#0969da"))
            elif self._max > self._min:
                ratio = max(0.0, min(1.0, (self._val - self._min) / float(self._max - self._min)))
                if ratio > 0.0:
                    fill_w = inner.width() * ratio
                    bar_rect = QRectF(inner.left(), inner.top(), fill_w, inner.height())
                    bar_path = QPainterPath()
                    bar_path.addRoundedRect(bar_rect, inner_r, inner_r)
                    painter.fillPath(bar_path, QColor("#0969da"))

            painter.restore()

        painter.setPen(QPen(QColor("#d0d7de"), 1.0))
        painter.drawPath(track_path)
        painter.end()


class _ScrollBarAutoHider(QObject):
    """Automatically hides a QScrollBar thumb when idle and reveals it on scroll or hover."""

    IDLE_HIDE_MS = 1000

    def __init__(self, scrollbar: QScrollBar) -> None:
        super().__init__(scrollbar)
        self._sb = scrollbar
        self._updating = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(self.IDLE_HIDE_MS)
        self._timer.timeout.connect(self._hide_if_idle)

        # Initialize idleHidden before polishing; defer re-polish if already visible.
        scrollbar.setProperty("idleHidden", True)
        if scrollbar.isVisible():
            QTimer.singleShot(0, self, self._repolish_scrollbar)
        scrollbar.valueChanged.connect(self._on_activity)
        scrollbar.sliderPressed.connect(self._on_pressed)
        scrollbar.sliderReleased.connect(self._schedule_hide)
        scrollbar.installEventFilter(self)

        # Also wake the scrollbar on wheel events inside its parent scroll area's viewport.
        area = self._find_scroll_area(scrollbar)
        if area is not None:
            vp = area.viewport()
            if vp is not None:
                vp.installEventFilter(self)

    @staticmethod
    def _find_scroll_area(sb: QScrollBar) -> QAbstractScrollArea | None:
        parent = sb.parent()
        for _ in range(3):
            if parent is None:
                return None
            if isinstance(parent, QAbstractScrollArea):
                return parent
            parent = parent.parent()
        return None

    def _repolish_scrollbar(self) -> None:
        sb = getattr(self, "_sb", None)
        if sb is None or self._updating:
            return
        try:
            self._updating = True
            style = sb.style()
            if style is not None:
                style.unpolish(sb)
                style.polish(sb)
            sb.update()
        except RuntimeError:
            pass
        finally:
            self._updating = False

    def _set_idle_hidden(self, hidden: bool) -> None:
        sb = getattr(self, "_sb", None)
        if sb is None or self._updating:
            return
        try:
            if bool(sb.property("idleHidden")) == hidden:
                return
            self._updating = True
            sb.setProperty("idleHidden", hidden)
            style = sb.style()
            if style is not None:
                style.unpolish(sb)
                style.polish(sb)
            sb.update()
        except RuntimeError:
            pass
        finally:
            self._updating = False

    def _on_pressed(self) -> None:
        self._timer.stop()
        self._set_idle_hidden(False)

    def _on_activity(self, *_args) -> None:
        sb = getattr(self, "_sb", None)
        if sb is None:
            return
        try:
            if sb.maximum() <= sb.minimum():
                self._timer.stop()
                self._set_idle_hidden(True)
                return
            self._set_idle_hidden(False)
            if sb.isSliderDown() or sb.underMouse():
                self._timer.stop()
            else:
                self._timer.start()
        except RuntimeError:
            pass

    def _schedule_hide(self) -> None:
        sb = getattr(self, "_sb", None)
        if sb is None:
            return
        try:
            if not sb.isSliderDown() and not sb.underMouse():
                self._timer.start()
        except RuntimeError:
            pass

    def _hide_if_idle(self) -> None:
        sb = getattr(self, "_sb", None)
        if sb is None:
            return
        try:
            if sb.isSliderDown() or sb.underMouse():
                return
            self._set_idle_hidden(True)
        except RuntimeError:
            pass

    def eventFilter(self, obj, event) -> bool:
        sb = getattr(self, "_sb", None)
        if sb is None:
            return False
        try:
            etype = event.type()
            if obj is sb:
                if etype in (
                    QEvent.Type.Enter,
                    QEvent.Type.HoverEnter,
                    QEvent.Type.MouseMove,
                    QEvent.Type.MouseButtonPress,
                    QEvent.Type.Wheel,
                ):
                    self._on_activity()
                elif etype in (QEvent.Type.Leave, QEvent.Type.HoverLeave):
                    self._schedule_hide()
                elif etype == QEvent.Type.Hide:
                    self._timer.stop()
                    self._set_idle_hidden(True)
            elif etype == QEvent.Type.Wheel:
                self._on_activity()
        except RuntimeError:
            pass
        return False


class AutoHideScrollBarManager(QObject):
    """Application-wide event filter attaching auto-hide behavior to every QScrollBar."""

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._hiders: set[_ScrollBarAutoHider] = set()

    def eventFilter(self, obj, event) -> bool:
        if isinstance(obj, QScrollBar) and event.type() in (QEvent.Type.Show, QEvent.Type.Polish):
            if obj.objectName() != "overlayScrollBar" and not obj.property("_gm_auto_hide_attached"):
                obj.setProperty("_gm_auto_hide_attached", True)
                hider = _ScrollBarAutoHider(obj)
                self._hiders.add(hider)
                hider.destroyed.connect(lambda _o=None, h=hider: self._hiders.discard(h))
        return False
