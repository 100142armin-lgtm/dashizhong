"""Flameshot-style region screenshot + in-place annotation editor.

Tools (aligned with https://flameshot.org/ feature set):
  pen, marker/highlighter, arrow, rectangle, ellipse, text, number counter,
  pixelate, blur, solid fill box; undo/redo; copy; save; pin.

Capture uses virtual desktop (multi-monitor). Editing is on a fullscreen overlay.
"""

from __future__ import annotations

import math
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np
from PyQt6.QtCore import QByteArray, QBuffer, QIODevice, QMimeData, QEvent, QPoint, QPointF, QRect, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QCursor,
    QFont,
    QGuiApplication,
    QImage,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QShortcut,
    QWheelEvent,
)
from PyQt6.QtWidgets import (
    QApplication,
    QColorDialog,
    QFileDialog,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

try:
    import mss
except ImportError:
    mss = None  # type: ignore

try:
    from PIL import Image, ImageFilter
except ImportError:
    Image = None  # type: ignore
    ImageFilter = None  # type: ignore


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------

def virtual_desktop_geometry() -> QRect:
    geo = QRect()
    for screen in QGuiApplication.screens():
        geo = geo.united(screen.geometry())
    if geo.isNull() or geo.width() <= 0:
        screen = QGuiApplication.primaryScreen()
        if screen:
            return screen.geometry()
        return QRect(0, 0, 1920, 1080)
    return geo


def capture_virtual_desktop() -> tuple[QPixmap, QRect]:
    """Grab entire virtual desktop. Returns (pixmap, geometry in global coords)."""
    geo = virtual_desktop_geometry()
    if mss is not None:
        try:
            with mss.mss() as sct:
                mon = sct.monitors[0]  # all monitors
                shot = sct.grab(mon)
                # Fast path: mss raw buffer is BGRA (little-endian 0xAARRGGBB = QImage.Format_RGB32)
                # Avoids slow full-screen numpy channel shuffling (~15ms vs ~250ms on 4K/multi-monitor).
                img = QImage(
                    shot.bgra,
                    shot.width,
                    shot.height,
                    shot.width * 4,
                    QImage.Format.Format_RGB32,
                ).copy()
                left, top = mon["left"], mon["top"]
                return QPixmap.fromImage(img), QRect(left, top, shot.width, shot.height)
        except Exception:
            pass
    # Fallback: Qt primary / stitched screens
    screens = QGuiApplication.screens()
    if not screens:
        raise RuntimeError("没有可用的显示器")
    # stitch
    geo = virtual_desktop_geometry()
    out = QPixmap(geo.width(), geo.height())
    out.fill(Qt.GlobalColor.black)
    painter = QPainter(out)
    for screen in screens:
        g = screen.geometry()
        pm = screen.grabWindow(0)
        painter.drawPixmap(g.x() - geo.x(), g.y() - geo.y(), pm)
    painter.end()
    return out, geo


# ---------------------------------------------------------------------------
# Annotations
# ---------------------------------------------------------------------------

@dataclass
class Stroke:
    kind: str  # pen|marker|arrow|rect|ellipse|text|number|pixelate|blur|fill
    points: list[QPointF] = field(default_factory=list)
    color: QColor = field(default_factory=lambda: QColor(239, 68, 68))
    width: float = 4.0
    text: str = ""
    number: int = 0
    # for pixelate/blur: store processed pixmap of the rect region after apply
    baked: QImage | None = None


# In-canvas dock tools (drawn around selection like Flameshot — always visible)
# kind: tool | action | width_minus | width_plus | color | color_more
# key, icon_id (for vector draw), tooltip, kind
DOCK_TOOL_ROW: list[tuple[str, str, str, str]] = [
    ("pen", "pen", "画笔", "tool"),
    ("marker", "marker", "高亮", "tool"),
    ("arrow", "arrow", "箭头", "tool"),
    ("rect", "rect", "矩形", "tool"),
    ("ellipse", "ellipse", "椭圆", "tool"),
    ("fill", "fill", "色块", "tool"),
    ("text", "text", "文字", "tool"),
    ("number", "number", "序号", "tool"),
    ("pixelate", "pixelate", "马赛克", "tool"),
    ("blur", "blur", "模糊", "tool"),
]
# Default editor action shortcuts (overridable via cfg / 截图设置)
DEFAULT_EDITOR_SHORTCUTS: dict[str, str] = {
    "copy": "Ctrl+C",
    "save": "Ctrl+S",
    "pin": "Ctrl+P",
    "undo": "Ctrl+Z",
    "redo": "Ctrl+Y",
    "accept": "Return",
    "cancel": "Esc",
}

DOCK_ACTION_ROW: list[tuple[str, str, str, str]] = [
    ("undo", "undo", "撤销", "action"),
    ("redo", "redo", "重做", "action"),
    ("reselect", "reselect", "重选区域", "action"),
    ("copy", "copy", "复制", "action"),
    ("upload", "upload", "上传到 Google Drive", "action"),
    ("pin", "pin", "钉住", "action"),
    ("accept", "accept", "完成", "action"),
    ("cancel", "cancel", "取消", "action"),
]
DOCK_COLORS = [
    QColor(239, 68, 68),
    QColor(249, 115, 22),
    QColor(234, 179, 8),
    QColor(34, 197, 94),
    QColor(14, 165, 233),
    QColor(59, 130, 246),
    QColor(168, 85, 247),
    QColor(255, 255, 255),
    QColor(15, 23, 42),
]


def copy_image_to_clipboard(image: QImage) -> None:
    """Robust clipboard copier injecting both Qt multi-format MIME and Windows CF_DIB."""
    if image is None or image.isNull():
        return
    
    # 1. Qt Clipboard (PNG / ARGB32)
    cb = QApplication.clipboard()
    if cb is not None:
        try:
            formatted = image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
            mime = QMimeData()
            mime.setImageData(formatted)

            png_ba = QByteArray()
            png_buf = QBuffer(png_ba)
            png_buf.open(QIODevice.OpenModeFlag.WriteOnly)
            formatted.save(png_buf, "PNG")
            png_buf.close()
            mime.setData("image/png", png_ba)

            cb.setMimeData(mime)
        except Exception:
            cb.setImage(image)

    # 2. Windows Native Win32 CF_DIB (Standard 24-bit RGB DIB)
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            import io
            from PIL import Image as PilImage

            # Convert QImage to pure 24-bit RGB PIL Image to avoid BMP Premultiplied Alpha issues
            rgb_img = image.convertToFormat(QImage.Format.Format_RGBA8888)
            ptr = rgb_img.bits()
            ptr.setsize(rgb_img.sizeInBytes())
            arr = np.frombuffer(ptr, np.uint8).reshape((rgb_img.height(), rgb_img.width(), 4))
            pil_img = PilImage.fromarray(arr, "RGBA").convert("RGB")
            
            output = io.BytesIO()
            pil_img.save(output, "BMP")
            raw_bmp = output.getvalue()
            output.close()

            if len(raw_bmp) > 14:
                dib_data = raw_bmp[14:]  # Strip 14-byte BITMAPFILEHEADER to get CF_DIB
                user32 = ctypes.windll.user32
                kernel32 = ctypes.windll.kernel32

                kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
                kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
                kernel32.GlobalLock.restype = ctypes.c_void_p
                kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
                kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
                user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]

                GMEM_MOVEABLE = 0x0002
                CF_DIB = 8

                if user32.OpenClipboard(None):
                    user32.EmptyClipboard()
                    h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(dib_data))
                    if h_mem:
                        ptr = kernel32.GlobalLock(h_mem)
                        if ptr:
                            ctypes.memmove(ptr, dib_data, len(dib_data))
                            kernel32.GlobalUnlock(h_mem)
                            user32.SetClipboardData(CF_DIB, h_mem)
                    user32.CloseClipboard()
        except Exception:
            pass


class PinnedShot(QWidget):
    """Pin screenshot to desktop (always on top, draggable)."""

    def __init__(self, pixmap: QPixmap, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._pm = pixmap
        self.resize(pixmap.size())
        self._drag = False
        self._origin = QPoint()
        self.setCursor(Qt.CursorShape.SizeAllCursor)

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        p.setPen(QPen(QColor(56, 189, 248), 2))
        p.setBrush(QBrush(self._pm))
        p.drawRect(0, 0, self.width() - 1, self.height() - 1)
        p.drawPixmap(1, 1, self.width() - 2, self.height() - 2, self._pm)

    def mousePressEvent(self, e: QMouseEvent) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self._drag = True
            self._origin = e.globalPosition().toPoint() - self.frameGeometry().topLeft()
        elif e.button() == Qt.MouseButton.RightButton:
            self.close()

    def mouseMoveEvent(self, e: QMouseEvent) -> None:
        if self._drag:
            self.move(e.globalPosition().toPoint() - self._origin)

    def mouseReleaseEvent(self, e: QMouseEvent) -> None:
        self._drag = False

    def mouseDoubleClickEvent(self, e: QMouseEvent) -> None:
        self.close()


class ScreenshotEditor(QWidget):
    """Fullscreen selection + annotation (Flameshot workflow)."""

    finished = pyqtSignal(object)  # QImage | None

    def __init__(
        self,
        bg: QPixmap,
        desk_geo: QRect,
        *,
        cfg: dict | None = None,
        state: dict | None = None,
        notify_callback: Callable[[str, str, bool], None] | None = None,
        host=None,
        parent=None,
    ):
        super().__init__(parent)
        self.bg = bg
        self.desk_geo = desk_geo
        self.cfg = cfg if isinstance(cfg, dict) else {}
        self.state = state if isinstance(state, dict) else {}
        self.notify_callback = notify_callback
        self.host = host
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setGeometry(desk_geo)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        # Keep mouse events even after clicking toolbar buttons
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        # Tool windows often miss wheel without focus — track app-level wheels while open
        self._wheel_filter_installed = False
        self._finished_emitted = False
        self._save_dialog = None

        # phase: "select" = aim crosshair + drag region; "edit" = multi-tool annotation
        # (Flameshot-style: stay in edit until save/exit/cancel — never auto re-select)
        self.phase = "select"
        # IMPORTANT: selecting starts False — only True while left-button drag.
        # Previously True on open made any mouse-move draw a huge box from (0,0).
        self.selecting = False
        self.sel_origin = QPoint()
        self.sel = QRect()

        self.tool = "pen"
        self.color = QColor(239, 68, 68)
        self.pen_w = 4  # brush thickness (not QWidget.width)
        self.drawing = False
        self.cur_stroke: Stroke | None = None
        self.strokes: list[Stroke] = []
        self.redo_stack: list[Stroke] = []
        self.number_seq = 1
        # Track cursor for Flameshot-style crosshair (local coords)
        try:
            gp = QCursor.pos()
            self.hover = QPoint(gp.x() - desk_geo.x(), gp.y() - desk_geo.y())
        except Exception:
            self.hover = QPoint(desk_geo.width() // 2, desk_geo.height() // 2)
        self._status_hint = ""
        # Painted Flameshot-style dock around selection: list of (key, label, kind, QRect)
        # dock hits: key, icon_id, tip, kind, rect
        self._dock_hits: list[tuple[str, str, str, str, QRect]] = []
        self._dock_panel = QRect()
        self._hover_dock_key = ""
        self._text_edit: QLineEdit | None = None
        self._text_panel: QWidget | None = None
        self._text_anchor = QPoint()

        self._pinned: list[PinnedShot] = []
        self._action_shortcuts: list[QShortcut] = []
        self._editor_shortcut_map = self._load_editor_shortcuts()
        # ShareX 8-direction handles & capsule dock
        self._active_handle = ""
        self._drag_start_pos = QPoint()
        self._drag_start_sel = QRect()
        self._sub_dock_panel = QRect()

        # Shortcuts must NOT steal Enter while typing annotation text.
        # ApplicationShortcut so Tool-window focus quirks still get Ctrl+C etc.
        self._install_action_shortcuts()

        # Blank cursor so the painted region-selection crosshair is the only aim.
        self.setCursor(Qt.CursorShape.BlankCursor)
        QTimer.singleShot(0, self._sync_hover_from_global)

    def _sync_hover_from_global(self) -> None:
        try:
            gp = QCursor.pos()
            self.hover = QPoint(gp.x() - self.desk_geo.x(), gp.y() - self.desk_geo.y())
            self.update()
        except Exception:
            pass

    def _load_editor_shortcuts(self) -> dict[str, str]:
        out = dict(DEFAULT_EDITOR_SHORTCUTS)
        cfg = self.cfg if isinstance(self.cfg, dict) else {}
        for act in ("copy", "save", "pin", "undo", "redo"):
            key = f"shortcut_{act}"
            val = str(cfg.get(key) or "").strip()
            if val:
                out[act] = val
        return out

    def _shortcut_label(self, act: str) -> str:
        return (self._editor_shortcut_map.get(act) or "").strip()

    def _tip_with_shortcut(self, base: str, act: str) -> str:
        sc = self._shortcut_label(act)
        return f"{base} ({sc})" if sc else base

    def _install_action_shortcuts(self) -> None:
        for sc in self._action_shortcuts:
            try:
                sc.setParent(None)
                sc.deleteLater()
            except Exception:
                pass
        self._action_shortcuts.clear()

        def _bind(seq: str, handler) -> None:
            seq = (seq or "").strip()
            if not seq:
                return
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(Qt.ShortcutContext.ApplicationShortcut)
            sc.activated.connect(handler)
            self._action_shortcuts.append(sc)

        m = self._editor_shortcut_map
        _bind(m.get("copy", "Ctrl+C"), lambda: self._shortcut_action("copy"))
        _bind(m.get("save", "Ctrl+S"), lambda: self._shortcut_action("save"))
        _bind(m.get("pin", "Ctrl+P"), lambda: self._shortcut_action("pin"))
        _bind(m.get("undo", "Ctrl+Z"), lambda: self._shortcut_action("undo"))
        _bind(m.get("redo", "Ctrl+Y"), lambda: self._shortcut_action("redo"))
        _bind("Ctrl+Shift+Z", lambda: self._shortcut_action("redo"))
        _bind(m.get("cancel", "Esc"), self._on_esc_shortcut)
        self._sc_return = QShortcut(QKeySequence("Return"), self)
        self._sc_return.setContext(Qt.ShortcutContext.ApplicationShortcut)
        self._sc_return.activated.connect(self._on_enter_shortcut)
        self._action_shortcuts.append(self._sc_return)
        self._sc_enter = QShortcut(QKeySequence("Enter"), self)
        self._sc_enter.setContext(Qt.ShortcutContext.ApplicationShortcut)
        self._sc_enter.activated.connect(self._on_enter_shortcut)
        self._action_shortcuts.append(self._sc_enter)

    def _shortcut_action(self, act: str) -> None:
        if self._text_input_active():
            return
        if self.phase == "select" and act in ("copy", "save", "pin", "accept"):
            if self.sel.isNull() or self.sel.width() < 4:
                self._status_hint = "请先框选区域，再使用快捷键"
                self.update()
                return
            self._enter_edit_mode()
        self._on_action(act)

    def _set_action_shortcuts_enabled(self, enabled: bool) -> None:
        for sc in self._action_shortcuts:
            try:
                sc.setEnabled(enabled)
            except Exception:
                pass

    def _set_tool(self, t: str) -> None:
        self.tool = t
        self.drawing = False
        self.cur_stroke = None
        self.setCursor(Qt.CursorShape.CrossCursor)
        self._status_hint = f"当前工具：{t} · 在选区内拖动画图"
        self._rebuild_dock()
        self.update()
        self.activateWindow()
        self.setFocus(Qt.FocusReason.MouseFocusReason)

    def _set_color(self, c: QColor) -> None:
        self.color = QColor(c)
        self._status_hint = f"颜色 {self.color.name()}"
        self.update()

    def _set_width(self, w: int) -> None:
        old = self.pen_w
        self.pen_w = max(1, min(40, int(w)))
        if self.pen_w == old and self.phase == "edit":
            self._status_hint = f"粗细 {self.pen_w} · 滚轮可调"
            self.update()
            return
        self._status_hint = f"粗细 {self.pen_w} · 滚轮可调"
        if self.phase == "edit":
            try:
                self._rebuild_dock()
            except Exception:
                pass
        self.update()

    def _install_wheel_filter(self) -> None:
        app = QApplication.instance()
        if app is None or self._wheel_filter_installed:
            return
        app.installEventFilter(self)
        self._wheel_filter_installed = True

    def _remove_wheel_filter(self) -> None:
        app = QApplication.instance()
        if app is None or not self._wheel_filter_installed:
            return
        try:
            app.removeEventFilter(self)
        except Exception:
            pass
        self._wheel_filter_installed = False

    def showEvent(self, e) -> None:  # type: ignore[override]
        super().showEvent(e)
        self._install_wheel_filter()
        self.activateWindow()
        self.raise_()
        self.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def closeEvent(self, e) -> None:  # type: ignore[override]
        self._remove_wheel_filter()
        if not self._finished_emitted:
            self._finished_emitted = True
            self.finished.emit(None)
        super().closeEvent(e)

    def hideEvent(self, e) -> None:  # type: ignore[override]
        self._remove_wheel_filter()
        super().hideEvent(e)

    def enterEvent(self, e) -> None:  # type: ignore[override]
        super().enterEvent(e)
        self.activateWindow()
        self.setFocus(Qt.FocusReason.MouseFocusReason)

    def event(self, e) -> bool:  # type: ignore[override]
        if e.type() == QEvent.Type.Wheel:
            self.wheelEvent(e)  # type: ignore[arg-type]
            return True
        return super().event(e)

    def eventFilter(self, obj, event) -> bool:  # type: ignore[override]
        if not self.isVisible():
            return False
        if event.type() != QEvent.Type.Wheel:
            return False
        if self.phase != "edit":
            return False
        if self._text_input_active():
            return False
        try:
            gp = QCursor.pos()
            if not self.frameGeometry().contains(gp):
                return False
        except Exception:
            pass
        self.wheelEvent(event)  # type: ignore[arg-type]
        return True

    def wheelEvent(self, e: QWheelEvent) -> None:  # type: ignore[override]
        """Mouse wheel adjusts brush thickness (edit mode)."""
        if self.phase != "edit":
            try:
                super().wheelEvent(e)
            except Exception:
                pass
            return
        if self._text_input_active():
            try:
                super().wheelEvent(e)
            except Exception:
                pass
            return
        delta = int(e.angleDelta().y())
        if delta == 0:
            delta = int(e.angleDelta().x())
        if delta == 0:
            delta = int(e.pixelDelta().y())
        if delta == 0:
            delta = int(e.pixelDelta().x())
        if delta == 0:
            e.accept()
            return
        step = max(1, min(4, abs(delta) // 120 if abs(delta) >= 120 else 1))
        if delta > 0:
            self._set_width(self.pen_w + step)
        else:
            self._set_width(self.pen_w - step)
        e.accept()

    def _enter_edit_mode(self) -> None:
        """Lock selection and enable continuous multi-tool annotation."""
        self.phase = "edit"
        self.selecting = False
        self.drawing = False
        self.cur_stroke = None
        self.setCursor(Qt.CursorShape.CrossCursor)
        c = self._shortcut_label("copy") or "Ctrl+C"
        s = self._shortcut_label("save") or "Ctrl+S"
        p = self._shortcut_label("pin") or "Ctrl+P"
        
        # Auto-copy to clipboard if enabled in settings (default True)
        if self.cfg.get("auto_copy", True):
            img = self.export_image()
            if img is not None and not img.isNull():
                copy_image_to_clipboard(img)
                self._status_hint = f"已自动复制到剪贴板 · {c}复制 · {s}保存 · {p}图钉 · Esc取消"
            else:
                self._status_hint = f"滚轮调粗细 · {c}复制 · {s}保存 · {p}图钉 · Esc取消"
        else:
            self._status_hint = f"滚轮调粗细 · {c}复制 · {s}保存 · {p}图钉 · Esc取消"

        self._rebuild_dock()
        self.activateWindow()
        self.raise_()
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self.update()

    def _enter_select_mode(self, *, clear_strokes: bool = True) -> None:
        """Flameshot-style aim mode: crosshair + coordinates, no box until drag."""
        if clear_strokes:
            self.strokes.clear()
            self.redo_stack.clear()
            self.number_seq = 1
        self.cur_stroke = None
        self.drawing = False
        self.sel = QRect()
        self.phase = "select"
        self.selecting = False
        self._dock_hits = []
        self._dock_panel = QRect()
        self.setCursor(Qt.CursorShape.BlankCursor)
        self._status_hint = "移动准星对准目标，按住左键拖选范围 · Esc=取消"
        self._sync_hover_from_global()
        self.update()

    def _get_handles(self) -> dict[str, QRect]:
        if self.phase != "edit" or self.sel.isNull() or self.sel.width() < 10:
            return {}
        s = self.sel.normalized()
        r = 6
        x0, x1, x2 = s.left(), s.center().x(), s.right()
        y0, y1, y2 = s.top(), s.center().y(), s.bottom()

        return {
            "tl": QRect(x0 - r, y0 - r, r * 2, r * 2),
            "tm": QRect(x1 - r, y0 - r, r * 2, r * 2),
            "tr": QRect(x2 - r, y0 - r, r * 2, r * 2),
            "ml": QRect(x0 - r, y1 - r, r * 2, r * 2),
            "mr": QRect(x2 - r, y1 - r, r * 2, r * 2),
            "bl": QRect(x0 - r, y2 - r, r * 2, r * 2),
            "bm": QRect(x1 - r, y2 - r, r * 2, r * 2),
            "br": QRect(x2 - r, y2 - r, r * 2, r * 2),
        }

    def _is_near_border(self, pt: QPoint) -> bool:
        if self.sel.isNull():
            return False
        # Do not treat points on the dock panel as border drag
        if not self._dock_panel.isNull() and self._dock_panel.adjusted(-6, -6, 6, 6).contains(pt):
            return False
        if not self._sub_dock_panel.isNull() and self._sub_dock_panel.adjusted(-6, -6, 6, 6).contains(pt):
            return False
        s = self.sel.normalized()
        margin = 6
        on_left = abs(pt.x() - s.left()) <= margin and s.top() <= pt.y() <= s.bottom()
        on_right = abs(pt.x() - s.right()) <= margin and s.top() <= pt.y() <= s.bottom()
        on_top = abs(pt.y() - s.top()) <= margin and s.left() <= pt.x() <= s.right()
        on_bottom = abs(pt.y() - s.bottom()) <= margin and s.left() <= pt.x() <= s.right()
        return on_left or on_right or on_top or on_bottom

    def _hit_handle(self, pt: QPoint) -> str:
        # If hovering/clicking over dock, never activate resize handles
        if not self._dock_panel.isNull() and self._dock_panel.adjusted(-4, -4, 4, 4).contains(pt):
            return ""
        if not self._sub_dock_panel.isNull() and self._sub_dock_panel.adjusted(-4, -4, 4, 4).contains(pt):
            return ""
        handles = self._get_handles()
        for k, rect in handles.items():
            if rect.adjusted(-4, -4, 4, 4).contains(pt):
                return k
        if self.phase == "edit" and not self.sel.isNull():
            if self._is_near_border(pt):
                return "inside"
        return ""

    def _rebuild_dock(self) -> None:
        """ShareX / PixPin style sleek single-row capsule dock + dynamic sub-bar."""
        self._dock_hits = []
        self._dock_panel = QRect()
        self._sub_dock_panel = QRect()
        if self.phase != "edit" or self.sel.isNull() or self.sel.width() < 4:
            return

        s = self.sel.normalized()
        btn_w, btn_h = 32, 32
        gap = 4
        pad_x = 10
        pad_y = 5

        tools = DOCK_TOOL_ROW
        actions = DOCK_ACTION_ROW

        tools_w = len(tools) * (btn_w + gap)
        sep_w = 12
        actions_w = len(actions) * (btn_w + gap) - gap
        main_w = pad_x * 2 + tools_w + sep_w + actions_w
        main_h = btn_h + pad_y * 2

        below_y = s.bottom() + 12
        above_y = s.top() - main_h - 12
        sub_h = 34 if self.tool in ("pen", "arrow", "rect", "ellipse", "text", "number") else 0
        total_h = main_h + (sub_h + 6 if sub_h > 0 else 0)

        if below_y + total_h <= self.height() - 10:
            panel_y = below_y
        elif above_y >= 10:
            panel_y = above_y
        else:
            panel_y = max(10, self.height() - total_h - 10)

        panel_x = s.center().x() - main_w // 2
        panel_x = max(10, min(panel_x, self.width() - main_w - 10))

        self._dock_panel = QRect(panel_x, panel_y, main_w, main_h)

        hits = []
        cx = panel_x + pad_x
        cy = panel_y + pad_y

        for key, icon_id, tip, kind in tools:
            label = tip
            r = QRect(cx, cy, btn_w, btn_h)
            hits.append((key, icon_id, label, kind, r))
            cx += btn_w + gap

        cx += 4
        hits.append(("sep", "sep", "", "sep", QRect(cx, cy + 4, 1, btn_h - 8)))
        cx += 8

        for key, icon_id, tip, kind in actions:
            label = tip
            if key in self._editor_shortcut_map:
                label = self._tip_with_shortcut(tip, key)
            r = QRect(cx, cy, btn_w, btn_h)
            hits.append((key, icon_id, label, kind, r))
            cx += btn_w + gap

        if sub_h > 0:
            sub_y = panel_y + main_h + 6
            sub_w = pad_x * 2 + 3 * 28 + 12 + len(DOCK_COLORS) * 26 + 32
            sub_x = panel_x + (main_w - sub_w) // 2
            sub_x = max(10, min(sub_x, self.width() - sub_w - 10))
            self._sub_dock_panel = QRect(sub_x, sub_y, sub_w, sub_h)

            scx = sub_x + pad_x
            scy = sub_y + 4
            hits.append(("width_minus", "w_minus", "更细 (滚轮下滚)", "width_minus", QRect(scx, scy, 26, 26)))
            scx += 28
            hits.append(("width_label", "w_label", str(self.pen_w), "width_label", QRect(scx, scy, 28, 26)))
            scx += 30
            hits.append(("width_plus", "w_plus", "更粗 (滚轮上滚)", "width_plus", QRect(scx, scy, 26, 26)))
            scx += 34

            for i, col in enumerate(DOCK_COLORS):
                r = QRect(scx, scy + 2, 22, 22)
                hits.append((f"color_{i}", "color", col.name(), "color", r))
                scx += 26

            hits.append(("color_more", "color_more", "自定义颜色", "color_more", QRect(scx, scy, 28, 26)))

        self._dock_hits = hits

    def _hit_dock(self, pos: QPoint) -> tuple[str, str, str, str] | None:
        for key, icon_id, tip, kind, rect in self._dock_hits:
            if kind == "sep":
                continue
            if rect.adjusted(-4, -4, 4, 4).contains(pos):
                return key, icon_id, tip, kind
        return None

    def _pos_on_dock_panel(self, pos: QPoint) -> bool:
        """Return True if pos is anywhere on the dock panels (even between buttons)."""
        if not self._dock_panel.isNull() and self._dock_panel.adjusted(-2, -2, 2, 2).contains(pos):
            return True
        if not self._sub_dock_panel.isNull() and self._sub_dock_panel.adjusted(-2, -2, 2, 2).contains(pos):
            return True
        return False

    def _draw_icon(self, p: QPainter, icon_id: str, rect: QRect, fg: QColor) -> None:
        """Vector icon for dock buttons (Flameshot-style recognition)."""
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        cx, cy = rect.center().x(), rect.center().y()
        pen = QPen(fg, 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        if icon_id == "pen":
            p.drawLine(cx - 8, cy + 8, cx + 8, cy - 8)
            p.setBrush(fg)
            p.drawEllipse(QPoint(cx + 8, cy - 8), 3, 3)
        elif icon_id == "marker":
            p.setBrush(QColor(fg.red(), fg.green(), fg.blue(), 100))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(cx - 10, cy - 6, 20, 12, 3, 3)
            p.setPen(pen)
            p.drawLine(cx - 10, cy + 8, cx + 10, cy + 8)
        elif icon_id == "arrow":
            p.drawLine(cx - 10, cy + 8, cx + 8, cy - 8)
            p.drawLine(cx + 8, cy - 8, cx + 2, cy - 8)
            p.drawLine(cx + 8, cy - 8, cx + 8, cy - 2)
        elif icon_id == "rect":
            p.drawRect(cx - 9, cy - 7, 18, 14)
        elif icon_id == "ellipse":
            p.drawEllipse(QPoint(cx, cy), 10, 7)
        elif icon_id == "text":
            p.setFont(QFont("Segoe UI", 13, QFont.Weight.Bold))
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, "T")
        elif icon_id == "number":
            p.setBrush(fg)
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QPoint(cx, cy), 9, 9)
            p.setPen(QPen(QColor(15, 23, 42), 2))
            p.setFont(QFont("Segoe UI", 10, QFont.Weight.Bold))
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, "1")
        elif icon_id == "pixelate":
            for i in range(3):
                for j in range(3):
                    if (i + j) % 2 == 0:
                        p.fillRect(cx - 9 + i * 6, cy - 9 + j * 6, 5, 5, fg)
        elif icon_id == "blur":
            p.setBrush(QColor(fg.red(), fg.green(), fg.blue(), 80))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QPoint(cx, cy), 10, 10)
            p.setBrush(QColor(fg.red(), fg.green(), fg.blue(), 160))
            p.drawEllipse(QPoint(cx, cy), 5, 5)
        elif icon_id == "undo":
            path = QPainterPath()
            path.moveTo(cx + 6, cy - 6)
            path.arcTo(cx - 8, cy - 8, 16, 16, 30, 200)
            p.drawPath(path)
            p.drawLine(cx - 8, cy - 2, cx - 2, cy - 8)
            p.drawLine(cx - 8, cy - 2, cx - 2, cy + 2)
        elif icon_id == "redo":
            path = QPainterPath()
            path.moveTo(cx - 6, cy - 6)
            path.arcTo(cx - 8, cy - 8, 16, 16, 150, -200)
            p.drawPath(path)
            p.drawLine(cx + 8, cy - 2, cx + 2, cy - 8)
            p.drawLine(cx + 8, cy - 2, cx + 2, cy + 2)
        elif icon_id == "reselect":
            p.setPen(QPen(fg, 2, Qt.PenStyle.DashLine, Qt.PenCapStyle.SquareCap))
            p.drawRect(cx - 9, cy - 7, 18, 14)
            p.setPen(QPen(fg, 3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.SquareCap))
            for ox, oy, dx, dy in (
                (-9, -7, 5, 0),
                (-9, -7, 0, 5),
                (9, -7, -5, 0),
                (9, -7, 0, 5),
                (-9, 7, 5, 0),
                (-9, 7, 0, -5),
                (9, 7, -5, 0),
                (9, 7, 0, -5),
            ):
                p.drawLine(cx + ox, cy + oy, cx + ox + dx, cy + oy + dy)
        elif icon_id == "copy":
            p.setPen(QPen(fg, 2))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(cx - 8, cy - 4, 16, 14, 2, 2)
            p.drawRoundedRect(cx - 4, cy - 9, 8, 6, 2, 2)
            p.drawLine(cx - 3, cy + 1, cx + 3, cy + 1)
            p.drawLine(cx - 3, cy + 5, cx + 3, cy + 5)
        elif icon_id == "upload":
            p.setPen(QPen(fg, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            p.setBrush(Qt.BrushStyle.NoBrush)
            cloud = QPainterPath()
            cloud.moveTo(cx - 8, cy + 3)
            cloud.lineTo(cx + 8, cy + 3)
            cloud.arcTo(cx + 2, cy - 4, 8, 8, -90, 160)
            cloud.arcTo(cx - 5, cy - 8, 10, 10, 0, 180)
            cloud.arcTo(cx - 10, cy - 3, 7, 7, 80, 150)
            cloud.closeSubpath()
            p.drawPath(cloud)
            p.drawLine(cx, cy + 1, cx, cy - 4)
            p.drawLine(cx - 3, cy - 1, cx, cy - 4)
            p.drawLine(cx + 3, cy - 1, cx, cy - 4)
        elif icon_id == "save":
            p.drawRoundedRect(cx - 8, cy - 8, 16, 16, 2, 2)
            p.drawRect(cx - 4, cy - 8, 8, 6)
            p.drawLine(cx - 3, cy + 2, cx + 3, cy + 2)
        elif icon_id == "pin":
            p.drawEllipse(QPoint(cx, cy - 4), 5, 5)
            p.drawLine(cx, cy + 1, cx, cy + 9)
        elif icon_id == "accept":
            p.setPen(QPen(fg, 3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            p.drawLine(cx - 7, cy, cx - 2, cy + 6)
            p.drawLine(cx - 2, cy + 6, cx + 8, cy - 6)
        elif icon_id == "cancel":
            p.setPen(QPen(fg, 3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(cx - 7, cy - 7, cx + 7, cy + 7)
            p.drawLine(cx + 7, cy - 7, cx - 7, cy + 7)
        elif icon_id == "w_minus":
            p.setPen(QPen(fg, 3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(cx - 7, cy, cx + 7, cy)
        elif icon_id == "w_plus":
            p.setPen(QPen(fg, 3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(cx - 7, cy, cx + 7, cy)
            p.drawLine(cx, cy - 7, cx, cy + 7)
        elif icon_id == "color_more":
            p.setFont(QFont("Segoe UI", 12, QFont.Weight.Bold))
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, "+")
        p.restore()

    def _paint_dock(self, p: QPainter) -> None:
        if not self._dock_hits:
            self._rebuild_dock()
        if self._dock_panel.isNull():
            return

        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        main_r = self._dock_panel
        p.setBrush(QColor(15, 23, 42, 235))
        p.setPen(QPen(QColor(56, 189, 248, 120), 1.5))
        p.drawRoundedRect(main_r, 21, 21)

        if not self._sub_dock_panel.isNull():
            sub_r = self._sub_dock_panel
            p.setBrush(QColor(15, 23, 42, 225))
            p.setPen(QPen(QColor(56, 189, 248, 90), 1.0))
            p.drawRoundedRect(sub_r, 17, 17)

        hover_tip = ""
        hover_rect = QRect()

        for key, icon_id, tip, kind, rect in self._dock_hits:
            if kind == "sep":
                p.setPen(QPen(QColor(255, 255, 255, 45), 1))
                p.drawLine(rect.topLeft(), rect.bottomLeft())
                continue

            if kind == "color":
                idx = int(key.split("_")[1])
                col = DOCK_COLORS[idx]
                p.setBrush(col)
                selected = col.rgb() == QColor(self.color).rgb()
                p.setPen(QPen(QColor(56, 189, 248) if selected else QColor(100, 116, 139, 150), 2.5 if selected else 1))
                p.drawEllipse(rect)
                if key == self._hover_dock_key:
                    hover_tip = f"颜色: {col.name()}"
                    hover_rect = rect
                continue

            if kind == "width_label":
                p.setPen(QColor(125, 211, 252))
                p.setFont(QFont("Segoe UI", 10, QFont.Weight.Bold))
                p.drawText(rect, Qt.AlignmentFlag.AlignCenter, f"{self.pen_w}px")
                continue

            active_tool = kind == "tool" and key == self.tool
            hover = key == self._hover_dock_key

            if hover and tip:
                hover_tip = tip
                hover_rect = rect

            if key == "cancel":
                bg = QColor(239, 68, 68, 240) if hover else QColor(220, 38, 38, 180)
                fg = QColor(255, 255, 255)
            elif key == "accept":
                bg = QColor(16, 185, 129, 240) if hover else QColor(16, 185, 129, 200)
                fg = QColor(255, 255, 255)
            elif active_tool:
                bg = QColor(2, 132, 199, 240)
                fg = QColor(255, 255, 255)
            elif hover:
                bg = QColor(255, 255, 255, 45)
                fg = QColor(125, 211, 252)
            else:
                bg = QColor(255, 255, 255, 0)
                fg = QColor(203, 213, 225)

            if bg.alpha() > 0:
                p.setBrush(bg)
                p.setPen(Qt.PenStyle.NoPen)
                p.drawRoundedRect(rect, 16, 16)

            self._draw_icon(p, icon_id, rect, fg)

        if hover_tip and not hover_rect.isNull():
            p.setFont(QFont("Microsoft YaHei", 9, QFont.Weight.Bold))
            fm = p.fontMetrics()
            tw = fm.horizontalAdvance(hover_tip) + 14
            th = fm.height() + 8
            tx = hover_rect.center().x() - tw // 2
            tx = max(10, min(tx, self.width() - tw - 10))
            ty = hover_rect.top() - th - 6
            if ty < 10:
                ty = hover_rect.bottom() + 6
            tip_r = QRect(tx, ty, tw, th)
            p.setBrush(QColor(15, 23, 42, 240))
            p.setPen(QPen(QColor(56, 189, 248, 150), 1))
            p.drawRoundedRect(tip_r, 6, 6)
            p.setPen(QColor(253, 224, 71))
            p.drawText(tip_r, Qt.AlignmentFlag.AlignCenter, hover_tip)

    def _paint_top_left_badge(self, p: QPainter) -> None:
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setFont(QFont("Microsoft YaHei", 10, QFont.Weight.Bold))

        brand_rect = QRect(16, 16, 215, 36)
        p.setBrush(QColor(15, 23, 42, 220))
        p.setPen(QPen(QColor(56, 189, 248, 120), 1))
        p.drawRoundedRect(brand_rect, 18, 18)

        logo_path = Path("logo.png")
        if logo_path.exists():
            pm = QPixmap(str(logo_path))
            if not pm.isNull():
                p.drawPixmap(24, 22, 24, 24, pm)

        p.setPen(QColor(241, 245, 249))
        p.drawText(54, 39, "SuperTools 截图编辑")

        if self.phase == "edit" and not self.sel.isNull() and self.sel.width() > 0:
            s = self.sel.normalized()
            size_txt = f"{s.width()} × {s.height()} px"
            p.setFont(QFont("Segoe UI", 10, QFont.Weight.Bold))
            fm = p.fontMetrics()
            sw = fm.horizontalAdvance(size_txt) + 14
            sh = 24
            sx = s.left()
            sy = max(10, s.top() - sh - 6)
            size_r = QRect(sx, sy, sw, sh)
            p.setBrush(QColor(2, 132, 199, 230))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(size_r, 6, 6)
            p.setPen(QColor(255, 255, 255))
            p.drawText(size_r, Qt.AlignmentFlag.AlignCenter, size_txt)

        p.restore()

    def _paint_handles(self, p: QPainter) -> None:
        handles = self._get_handles()
        if not handles:
            return
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        for key, rect in handles.items():
            center = rect.center()
            p.setBrush(QColor(255, 255, 255))
            p.setPen(QPen(QColor(2, 132, 199), 2))
            p.drawEllipse(center, 5, 5)

        p.restore()

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.drawPixmap(0, 0, self.bg)

        # SELECT phase
        if self.phase == "select":
            dim = QColor(0, 0, 0, 130)
            hx = max(0, min(self.hover.x(), self.width() - 1))
            hy = max(0, min(self.hover.y(), self.height() - 1))
            if self.selecting and not self.sel.isNull() and self.sel.width() > 0:
                s = self.sel.normalized()
                r = self.rect()
                p.fillRect(0, 0, r.width(), s.top(), dim)
                p.fillRect(0, s.bottom() + 1, r.width(), r.height() - s.bottom() - 1, dim)
                p.fillRect(0, s.top(), s.left(), s.height(), dim)
                p.fillRect(s.right() + 1, s.top(), r.width() - s.right() - 1, s.height(), dim)
                p.setPen(QPen(QColor(56, 189, 248), 2))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRect(s)
            else:
                p.fillRect(self.rect(), dim)
                p.setPen(QColor(226, 232, 240, 220))
                p.setFont(QFont("Microsoft YaHei", 14, QFont.Weight.Bold))
                p.drawText(
                    self.rect().adjusted(0, -100, 0, 0),
                    Qt.AlignmentFlag.AlignCenter,
                    "十字准星瞄准 · 按住左键拖出选区\nEsc = 取消",
                )

            p.setPen(QPen(QColor(14, 165, 233), 1))
            p.drawLine(0, hy, self.width(), hy)
            p.drawLine(hx, 0, hx, self.height())
            p.setPen(QPen(QColor(255, 255, 255), 1, Qt.PenStyle.DashLine))
            p.drawLine(0, hy, self.width(), hy)
            p.drawLine(hx, 0, hx, self.height())

            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(239, 68, 68), 2))
            p.drawEllipse(QPointF(hx, hy), 8, 8)
            p.setBrush(QColor(239, 68, 68))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QPointF(hx, hy), 3, 3)

            self._paint_top_left_badge(p)
            return

        # EDIT phase: Dim outside + Annotations + Handles + Capsule Dock
        if not self.sel.isNull() and self.sel.width() > 0:
            dim = QColor(0, 0, 0, 140)
            r = self.rect()
            s = self.sel.normalized()
            p.fillRect(0, 0, r.width(), s.top(), dim)
            p.fillRect(0, s.bottom() + 1, r.width(), r.height() - s.bottom() - 1, dim)
            p.fillRect(0, s.top(), s.left(), s.height(), dim)
            p.fillRect(s.right() + 1, s.top(), r.width() - s.right() - 1, s.height(), dim)

            # Fine Cyan Border
            p.setPen(QPen(QColor(56, 189, 248), 1.5, Qt.PenStyle.SolidLine))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(s)

        # Paint strokes
        if not self.sel.isNull():
            p.save()
            p.setClipRect(self.sel.normalized())
            for st in self.strokes:
                self._paint_stroke(p, st)
            if self.cur_stroke:
                self._paint_stroke(p, self.cur_stroke)
            p.restore()

        # Paint 8 handles, dock and top-left badge
        self._paint_handles(p)
        self._paint_dock(p)
        self._paint_top_left_badge(p)
    def _paint_stroke(self, p: QPainter, st: Stroke) -> None:
        if st.kind in ("pixelate", "blur") and st.baked is not None and len(st.points) >= 2:
            r = QRectF(st.points[0], st.points[1]).normalized().toRect()
            p.drawImage(r.topLeft(), st.baked)
            return
        col = QColor(st.color)
        if st.kind == "marker":
            col.setAlpha(90)
        pen = QPen(col, st.width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        if st.kind in ("pen", "marker"):
            if len(st.points) >= 2:
                path = self._smooth_stroke_path(st.points)
                p.drawPath(path)
            elif len(st.points) == 1:
                r = max(0.5, st.width / 2.0)
                p.setBrush(QBrush(col))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawEllipse(st.points[0], r, r)
        elif st.kind == "arrow" and len(st.points) >= 2:
            a, b = st.points[0], st.points[-1]
            p.drawLine(a, b)
            self._draw_arrow_head(p, a, b, col, st.width)
        elif st.kind in ("rect", "fill", "ellipse") and len(st.points) >= 2:
            r = QRectF(st.points[0], st.points[1]).normalized()
            if st.kind == "fill":
                fill = QColor(col)
                fill.setAlpha(180)
                p.setBrush(fill)
                p.setPen(Qt.PenStyle.NoPen)
                p.drawRect(r)
            elif st.kind == "rect":
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRect(r)
            else:
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(r)
        elif st.kind == "text" and st.points:
            p.setFont(QFont("Segoe UI", max(10, int(st.width * 3))))
            p.setPen(col)
            p.drawText(st.points[0], st.text or "")
        elif st.kind == "number" and st.points:
            r = 12 + st.width
            c = st.points[0]
            p.setBrush(col)
            p.setPen(QPen(Qt.GlobalColor.white, 2))
            p.drawEllipse(c, r, r)
            p.setPen(Qt.GlobalColor.white)
            p.setFont(QFont("Segoe UI", max(10, int(r)), QFont.Weight.Bold))
            p.drawText(QRectF(c.x() - r, c.y() - r, r * 2, r * 2), Qt.AlignmentFlag.AlignCenter, str(st.number))
        elif st.kind in ("pixelate", "blur") and len(st.points) >= 2:
            r = QRectF(st.points[0], st.points[1]).normalized()
            p.setPen(QPen(col, 1, Qt.PenStyle.DashLine))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(r)

    def _draw_arrow_head(self, p: QPainter, a: QPointF, b: QPointF, col: QColor, w: float) -> None:
        ang = math.atan2(b.y() - a.y(), b.x() - a.x())
        size = 10 + w * 1.5
        p1 = QPointF(b.x() - size * math.cos(ang - 0.4), b.y() - size * math.sin(ang - 0.4))
        p2 = QPointF(b.x() - size * math.cos(ang + 0.4), b.y() - size * math.sin(ang + 0.4))
        path = QPainterPath(b)
        path.lineTo(p1)
        path.lineTo(p2)
        path.closeSubpath()
        p.setBrush(col)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawPath(path)

    def _text_input_active(self) -> bool:
        return self._text_edit is not None or self._text_panel is not None

    def _on_esc_shortcut(self) -> None:
        if self._text_input_active():
            self._cancel_text_input()
            return
        self._on_action("cancel")

    def _on_enter_shortcut(self) -> None:
        # Enter while typing = confirm text only (never exit the whole editor)
        if self._text_input_active():
            self._commit_text_input()
            return
        self._on_action("accept")

    def keyPressEvent(self, e) -> None:
        if self._text_input_active() and e.key() == Qt.Key.Key_Escape:
            self._cancel_text_input()
            return
        if self._text_input_active() and e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._commit_text_input()
            e.accept()
            return
        super().keyPressEvent(e)

    def _clamp_to_sel(self, pos: QPoint) -> QPoint:
        s = self.sel.normalized()
        if s.isNull() or s.width() < 2:
            return pos
        return QPoint(
            max(s.left(), min(pos.x(), s.right())),
            max(s.top(), min(pos.y(), s.bottom())),
        )

    def _handle_dock_click(self, key: str, kind: str) -> bool:
        """Handle in-canvas dock button. Returns True if consumed."""
        if kind == "tool":
            self._set_tool(key)
            return True
        if kind == "action":
            self._on_action(key)
            return True
        if kind == "width_minus":
            self._set_width(self.pen_w - 1)
            self._rebuild_dock()
            return True
        if kind == "width_plus":
            self._set_width(self.pen_w + 1)
            self._rebuild_dock()
            return True
        if kind == "width_label":
            return True
        if kind == "color":
            idx = int(key.split("_")[1])
            self._set_color(DOCK_COLORS[idx])
            self._rebuild_dock()
            return True
        if kind == "color_more":
            c = QColorDialog.getColor(self.color, self, "选择颜色")
            if c.isValid():
                self._set_color(c)
                self._rebuild_dock()
            return True
        return False

    def _begin_text_input(self, pos: QPoint) -> None:
        """Visible in-place text field + 确认/取消 (Enter only commits text, not exit)."""
        self._cancel_text_input()
        self._text_anchor = QPoint(pos)
        fs = max(14, int(self.pen_w * 3))

        panel = QWidget(self)
        panel.setObjectName("textPanel")
        panel.setStyleSheet(
            """
            QWidget#textPanel {
                background: rgba(15, 23, 42, 0.96);
                border: 2px solid #38bdf8;
                border-radius: 10px;
            }
            QPushButton {
                background: #0ea5e9; color: white; border: none; border-radius: 6px;
                padding: 6px 12px; font-weight: 800;
            }
            QPushButton#soft { background: #334155; }
            """
        )
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        edit = QLineEdit(panel)
        edit.setStyleSheet(
            f"""
            QLineEdit {{
                background: #020617;
                color: {self.color.name()};
                border: 1px solid #38bdf8;
                border-radius: 6px;
                padding: 6px 8px;
                font-size: {fs}px;
                font-weight: 700;
                selection-background-color: #0ea5e9;
            }}
            """
        )
        edit.setPlaceholderText("在此输入文字…")
        edit.setMinimumWidth(200)
        # returnPressed only commits text (shortcut handler also checks text mode)
        edit.returnPressed.connect(self._commit_text_input)
        lay.addWidget(edit)

        row = QHBoxLayout()
        btn_ok = QPushButton("确认")
        btn_ok.setToolTip("把文字画到截图上（不会退出截图）")
        btn_ok.clicked.connect(self._commit_text_input)
        btn_cancel = QPushButton("取消", objectName="soft")
        btn_cancel.clicked.connect(self._cancel_text_input)
        row.addWidget(btn_ok)
        row.addWidget(btn_cancel)
        row.addStretch(1)
        lay.addLayout(row)

        panel.adjustSize()
        pw = max(panel.sizeHint().width(), 260)
        ph = max(panel.sizeHint().height(), fs + 70)
        panel.resize(pw, ph)

        s = self.sel.normalized()
        x = max(s.left() + 2, min(pos.x(), s.right() - pw - 2))
        y = max(s.top() + 2, min(pos.y(), s.bottom() - ph - 2))
        panel.move(x, y)
        panel.show()
        panel.raise_()
        edit.setFocus(Qt.FocusReason.OtherFocusReason)

        self._text_panel = panel
        self._text_edit = edit
        self._set_action_shortcuts_enabled(False)
        self._status_hint = "文字输入：Enter 或点「确认」写入 · Esc/取消 放弃 · 不会退出截图"
        self.update()

    def _destroy_text_ui(self) -> None:
        if self._text_panel is not None:
            self._text_panel.hide()
            self._text_panel.deleteLater()
            self._text_panel = None
        elif self._text_edit is not None:
            self._text_edit.hide()
            self._text_edit.deleteLater()
        self._text_edit = None
        self._set_action_shortcuts_enabled(True)

    def _commit_text_input(self) -> None:
        edit = self._text_edit
        if edit is None and self._text_panel is None:
            return
        text = (edit.text().strip() if edit is not None else "")
        pos = QPoint(self._text_anchor)
        self._destroy_text_ui()
        if text:
            st = Stroke(
                kind="text",
                points=[QPointF(pos)],
                color=QColor(self.color),
                width=float(self.pen_w),
                text=text,
            )
            self.strokes.append(st)
            self.redo_stack.clear()
            self._status_hint = f"已添加文字「{text[:20]}」· 共 {len(self.strokes)} 笔 · 可继续标注"
        else:
            self._status_hint = "未输入文字（已取消）"
        self.setFocus()
        self.update()

    def _cancel_text_input(self) -> None:
        if not self._text_input_active():
            return
        self._destroy_text_ui()
        self._status_hint = "已取消文字输入 · 可继续标注"
        self.setFocus()
        self.update()

    def mousePressEvent(self, e: QMouseEvent) -> None:
        if e.button() == Qt.MouseButton.RightButton:
            if self._text_input_active():
                self._cancel_text_input()
                return
            if self.drawing:
                self.drawing = False
                self.cur_stroke = None
                self.update()
            return
        if e.button() != Qt.MouseButton.LeftButton:
            return
        pos = e.position().toPoint()

        if self._text_input_active() and self._text_panel is not None:
            if not self._text_panel.geometry().contains(pos):
                self._commit_text_input()
            else:
                return
        elif self._text_edit is not None:
            if not self._text_edit.geometry().contains(pos):
                self._commit_text_input()
            else:
                return

        # SELECT PHASE
        if self.phase == "select":
            self.selecting = True
            self.sel_origin = pos
            self.sel = QRect(pos, pos)
            self.update()
            return

        # EDIT PHASE: Check Dock Click First (highest priority)
        hit = self._hit_dock(pos)
        if hit is not None:
            key, _icon, _tip, kind = hit
            self._handle_dock_click(key, kind)
            return
        # If clicking anywhere on the dock panel area (between buttons), consume the event
        if self._pos_on_dock_panel(pos):
            return

        # Check 8 Handles or Move Selection
        handle = self._hit_handle(pos)
        if handle:
            self._active_handle = handle
            self._drag_start_pos = pos
            self._drag_start_sel = QRect(self.sel)
            return

        s = self.sel.normalized()
        if s.isNull() or s.width() < 4:
            return
        if not s.contains(pos):
            self._status_hint = "请在选区内拖拽标注，或点击底部胶囊工具条"
            self.update()
            return

        pos = self._clamp_to_sel(pos)
        self.drawing = True
        self.redo_stack.clear()

        if self.tool == "text":
            self.drawing = False
            self._begin_text_input(pos)
            return

        if self.tool == "number":
            st = Stroke(
                kind="number",
                points=[QPointF(pos)],
                color=QColor(self.color),
                width=float(self.pen_w),
                number=self.number_seq,
            )
            self.number_seq += 1
            self.strokes.append(st)
            self.drawing = False
            self._status_hint = f"已添加序号 {st.number} · 共 {len(self.strokes)} 笔"
            self.update()
            return

        self.cur_stroke = Stroke(
            kind=self.tool,
            points=[QPointF(pos)],
            color=QColor(self.color),
            width=float(self.pen_w),
        )
        self.update()

    def mouseMoveEvent(self, e: QMouseEvent) -> None:
        pos = e.position().toPoint()
        self.hover = pos
        if self.phase == "select":
            if self.selecting:
                self.sel = QRect(self.sel_origin, pos).normalized()
            self.update()
            return

        if self.phase == "edit":
            if self._active_handle:
                dx = pos.x() - self._drag_start_pos.x()
                dy = pos.y() - self._drag_start_pos.y()
                s = QRect(self._drag_start_sel)
                h = self._active_handle
                if h == "inside":
                    s.translate(dx, dy)
                    if s.left() < 0: s.moveLeft(0)
                    if s.top() < 0: s.moveTop(0)
                    if s.right() > self.width() - 1: s.moveRight(self.width() - 1)
                    if s.bottom() > self.height() - 1: s.moveBottom(self.height() - 1)
                else:
                    if "t" in h: s.setTop(s.top() + dy)
                    if "b" in h: s.setBottom(s.bottom() + dy)
                    if "l" in h: s.setLeft(s.left() + dx)
                    if "r" in h: s.setRight(s.right() + dx)
                self.sel = s.normalized()
                self._rebuild_dock()
                self.update()
                return

            hit = self._hit_dock(pos)
            new_key = hit[0] if hit else ""
            if new_key != self._hover_dock_key:
                self._hover_dock_key = new_key
                if not self.drawing:
                    self.update()

            handle = self._hit_handle(pos)
            target_cursor = Qt.CursorShape.CrossCursor
            if handle in ("tl", "br"):
                target_cursor = Qt.CursorShape.SizeBDiagCursor
            elif handle in ("tr", "bl"):
                target_cursor = Qt.CursorShape.SizeFDiagCursor
            elif handle in ("tm", "bm"):
                target_cursor = Qt.CursorShape.SizeVerCursor
            elif handle in ("ml", "mr"):
                target_cursor = Qt.CursorShape.SizeHorCursor
            elif handle == "inside":
                target_cursor = Qt.CursorShape.SizeAllCursor if self._is_near_border(pos) else Qt.CursorShape.CrossCursor

            if self.cursor().shape() != target_cursor:
                self.setCursor(target_cursor)

            if self.drawing and self.cur_stroke:
                pos = self._clamp_to_sel(pos)
                if self.cur_stroke.kind in ("pen", "marker"):
                    self._append_freehand_point(self.cur_stroke, QPointF(pos))
                else:
                    if len(self.cur_stroke.points) == 1:
                        self.cur_stroke.points.append(QPointF(pos))
                    else:
                        self.cur_stroke.points[1] = QPointF(pos)
                self.update()

    def mouseReleaseEvent(self, e: QMouseEvent) -> None:
        if e.button() != Qt.MouseButton.LeftButton:
            return
        if self._active_handle:
            self._active_handle = ""
            self._rebuild_dock()
            self.update()
            return
        if self.phase == "select" and self.selecting:
            self.selecting = False
            self.sel = self.sel.normalized()
            if self.sel.width() < 4 or self.sel.height() < 4:
                self.sel = QRect()
                self.phase = "select"
            else:
                self._enter_edit_mode()
            self.update()
            return
        if self.phase == "edit" and self.drawing and self.cur_stroke:
            st = self.cur_stroke
            self.cur_stroke = None
            self.drawing = False
            if st.kind in ("pen", "marker"):
                end = self._clamp_to_sel(e.position().toPoint())
                self._append_freehand_point(st, QPointF(end), min_dist=0.5)
            if st.kind in ("pixelate", "blur") and len(st.points) >= 2:
                self._bake_region_effect(st)
            if st.kind in ("pen", "marker") and len(st.points) < 1:
                return
            if st.kind not in ("pen", "marker", "text", "number") and len(st.points) < 2:
                return
            self.strokes.append(st)
            self._status_hint = f"已添加 · 共 {len(self.strokes)} 笔 · 可继续换工具"
            self.update()
            return

    def _bake_region_effect(self, st: Stroke) -> None:
        r = QRectF(st.points[0], st.points[1]).normalized().toRect()
        r = r.intersected(self.rect())
        if r.width() < 2 or r.height() < 2:
            return
        # base from background + already baked strokes drawn... approximate: from bg only then overlay prior
        # Better: render composite crop
        composite = self._render_full_composite()
        crop = composite.copy(r)
        if Image is None:
            # simple pixelate with Qt
            if st.kind == "pixelate":
                scale = max(2, int(self.pen_w))
                small = crop.scaled(
                    max(1, r.width() // scale),
                    max(1, r.height() // scale),
                    Qt.AspectRatioMode.IgnoreAspectRatio,
                    Qt.TransformationMode.FastTransformation,
                )
                st.baked = small.scaled(r.size(), Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.FastTransformation)
            else:
                st.baked = crop.scaled(
                    max(1, r.width() // 8),
                    max(1, r.height() // 8),
                    Qt.AspectRatioMode.IgnoreAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                ).scaled(r.size(), Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
            return
        try:
            from PIL.ImageQt import fromqimage as pil_from_qimage, ImageQt as PilImageQt

            pil = pil_from_qimage(crop)
        except Exception:
            # Fallback: Qt soft scale
            st.baked = crop.scaled(
                max(1, r.width() // 8),
                max(1, r.height() // 8),
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            ).scaled(r.size(), Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
            return
        if st.kind == "pixelate":
            block = max(4, int(self.pen_w * 2))
            small = pil.resize((max(1, pil.width // block), max(1, pil.height // block)), Image.Resampling.NEAREST)
            pil = small.resize(pil.size, Image.Resampling.NEAREST)
        else:
            rad = max(2, int(self.pen_w))
            pil = pil.filter(ImageFilter.GaussianBlur(radius=rad))
        try:
            st.baked = pil.toqimage()
        except Exception:
            st.baked = PilImageQt(pil)

    def _render_full_composite(self) -> QImage:
        img = self.bg.toImage().convertToFormat(QImage.Format.Format_ARGB32)
        p = QPainter(img)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        for st in self.strokes:
            self._paint_stroke(p, st)
        p.end()
        return img

    def export_image(self) -> QImage | None:
        s = self.sel.normalized()
        if s.width() < 2 or s.height() < 2:
            return None
        full = self._render_full_composite()
        return full.copy(s)

    def _default_save_dir(self) -> Path:
        d = self.cfg.get("save_dir") or str(Path.home() / "Pictures" / "ParrotScreenshots")
        p = Path(d)
        p.mkdir(parents=True, exist_ok=True)
        return p

    @staticmethod
    def _append_freehand_point(stroke: Stroke, pt: QPointF, min_dist: float = 2.5) -> None:
        pts = stroke.points
        if not pts:
            pts.append(pt)
            return
        last = pts[-1]
        dx = pt.x() - last.x()
        dy = pt.y() - last.y()
        if dx * dx + dy * dy < min_dist * min_dist:
            return
        pts.append(pt)

    @staticmethod
    def _smooth_stroke_path(points: list[QPointF]) -> QPainterPath:
        if not points:
            return QPainterPath()
        if len(points) == 1:
            return QPainterPath(points[0])
        if len(points) == 2:
            path = QPainterPath(points[0])
            path.lineTo(points[1])
            return path
        path = QPainterPath(points[0])
        for i in range(1, len(points) - 1):
            mid = QPointF(
                (points[i].x() + points[i + 1].x()) * 0.5,
                (points[i].y() + points[i + 1].y()) * 0.5,
            )
            path.quadTo(points[i], mid)
        path.lineTo(points[-1])
        return path

    def _finish_ok(self, img: QImage) -> None:
        if not self._finished_emitted:
            self._finished_emitted = True
            self.finished.emit(img)
        self.close()

    def _auto_save_image(self, img: QImage) -> bool:
        try:
            path = self._default_save_dir() / f"shot_{time.strftime('%Y%m%d_%H%M%S')}_{time.time_ns() % 1000000000:09d}.png"
            if not img.save(str(path), "PNG"):
                raise OSError("无法写入图片，请检查保存目录和磁盘空间。")
            return True
        except Exception as exc:
            QMessageBox.warning(self, "截图保存失败", str(exc))
            return False

    def _save_image_as(self, img: QImage) -> None:
        if self._save_dialog is not None:
            return
        try:
            path = self._default_save_dir() / f"shot_{time.strftime('%Y%m%d_%H%M%S')}.png"
            dialog = QFileDialog(self, "保存截图", str(path), "PNG 图像 (*.png)")
            dialog.setOption(QFileDialog.Option.DontUseNativeDialog, True)
            dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
            dialog.setDefaultSuffix("png")
            self._save_dialog = dialog
            self._set_action_shortcuts_enabled(False)
            self.hide()

            def finished(result):
                files = dialog.selectedFiles()
                self._save_dialog = None
                dialog.deleteLater()
                if self._finished_emitted:
                    return
                self.show()
                self.raise_()
                self.activateWindow()
                self._set_action_shortcuts_enabled(True)
                if result != QFileDialog.DialogCode.Accepted or not files:
                    return
                try:
                    if not img.save(files[0], "PNG"):
                        raise OSError("无法写入图片，请检查保存目录和磁盘空间。")
                except Exception as exc:
                    QMessageBox.warning(self, "截图保存失败", str(exc))
                    return
                self._finish_ok(img)

            dialog.finished.connect(finished)
            dialog.open()
        except Exception as exc:
            if self._save_dialog is not None:
                self._save_dialog.deleteLater()
                self._save_dialog = None
            self.show()
            self._set_action_shortcuts_enabled(True)
            QMessageBox.warning(self, "截图保存失败", str(exc))

    def _on_action(self, act: str) -> None:
        if act == "cancel":
            self.close()
            return
        if act == "reselect":
            # Explicit only — never happens by accident while annotating
            if self.strokes:
                reply = QMessageBox.question(
                    self,
                    "重新框选",
                    "重新框选会清空当前标注，确定吗？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    return
            self._enter_select_mode(clear_strokes=True)
            return
        if act == "undo":
            if self.strokes:
                self.redo_stack.append(self.strokes.pop())
                self._status_hint = f"已撤销 · 剩余 {len(self.strokes)} 笔，可继续标注"
                self.update()
            return
        if act == "redo":
            if self.redo_stack:
                self.strokes.append(self.redo_stack.pop())
                self._status_hint = f"已重做 · 共 {len(self.strokes)} 笔"
                self.update()
            return
        img = self.export_image()
        if img is None or img.isNull():
            if act in ("copy", "save", "pin", "accept"):
                QMessageBox.information(self, "截图", "请先框选有效区域")
            return
        if act == "save":
            self._save_image_as(img)
            return
        if act == "copy":
            try:
                copy_image_to_clipboard(img)
            except Exception:
                pass
            if self.cfg.get("auto_save", False) and not self._auto_save_image(img):
                return
            self._finish_ok(img)
            return
        if act == "pin":
            pm = QPixmap.fromImage(img)
            pin = PinnedShot(pm)
            pin.move(self.desk_geo.x() + self.sel.x() + 20, self.desk_geo.y() + self.sel.y() + 20)
            pin.show()
            self._pinned.append(pin)
            _PINNED_REFS.append(pin)
            self._finish_ok(img)
            return
        if act == "upload":
            self._upload_to_gdrive(img)
            return
        if act == "accept":
            # auto copy + conditional auto save then exit
            try:
                copy_image_to_clipboard(img)
            except Exception:
                pass
            if self.cfg.get("auto_save", True) and not self._auto_save_image(img):
                return
            self._finish_ok(img)
            return

    def _upload_to_gdrive(self, img: QImage) -> None:
        try:
            from gdrive_uploader import (
                GoogleDriveAuthManager,
                GoogleDriveUploadWorker,
                UploadNotificationToast,
            )
        except Exception as exc:
            QMessageBox.warning(self, "Google Drive", f"加载上传模块失败：{exc}")
            return

        gdrive_cfg = self.cfg.get("gdrive", {})
        if not gdrive_cfg and isinstance(self.state, dict):
            gdrive_cfg = self.state.get("screenshot", {}).get("gdrive", {})

        creds = gdrive_cfg.get("credentials") or {}
        if not creds or (not creds.get("refresh_token") and not creds.get("access_token")):
            reply = QMessageBox.question(
                self,
                "Google Drive 尚未授权",
                "您尚未在软件中授权绑定 Google Drive 账号。\n\n是否立即打开设置页面完成 Google 账号授权？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if reply == QMessageBox.StandardButton.Yes:
                self._finish_ok(img)
                if self.host and hasattr(self.host, "show_settings_dialog"):
                    self.host.show_settings_dialog()
            return

        full_state = self.state if isinstance(self.state, dict) else {"screenshot": self.cfg}
        worker = GoogleDriveUploadWorker(img, state=full_state)
        _ACTIVE_WORKERS.append(worker)

        # Show desktop notification popup immediately
        toast = UploadNotificationToast(parent=None)
        toast.show_uploading()

        notify_cb = self.notify_callback

        def _on_success(result: dict) -> None:
            if worker in _ACTIVE_WORKERS:
                _ACTIVE_WORKERS.remove(worker)
            link = result.get("share_url") or result.get("web_view_link", "")
            toast.show_success(link)
            if notify_cb:
                notify_cb(
                    "Google Drive 上传成功",
                    f"截图已成功上传并生成公开预览链接！\n已自动复制到剪贴板：\n{link}",
                    True,
                )

        def _on_failed(err_msg: str) -> None:
            if worker in _ACTIVE_WORKERS:
                _ACTIVE_WORKERS.remove(worker)
            toast.show_error(err_msg)
            if notify_cb:
                notify_cb("Google Drive 上传失败", err_msg, False)

        worker.upload_success.connect(_on_success)
        worker.upload_failed.connect(_on_failed)
        worker.start()

        self._finish_ok(img)

# Keep pinned windows and background upload workers alive
_PINNED_REFS: list[PinnedShot] = []
_ACTIVE_WORKERS: list[Any] = []
_EDITOR_REF: ScreenshotEditor | None = None


def start_screenshot(
    *,
    state: dict | None = None,
    on_done: Callable[[QImage | None], None] | None = None,
    notify_callback: Callable[[str, str, bool], None] | None = None,
    host: Any = None,
) -> ScreenshotEditor | None:
    """Launch the region-selection capture and annotation editor."""
    global _EDITOR_REF
    cfg = {}
    if isinstance(state, dict):
        cfg = state.setdefault("screenshot", {})

    if QApplication.instance() is None:
        if on_done:
            on_done(None)
        return None

    # Break any lingering popup menu or modal mouse capture before screenshotting
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.user32.ReleaseCapture()
        except Exception:
            pass
    try:
        grabber = QWidget.mouseGrabber()
        if grabber is not None:
            grabber.releaseMouse()
        kb_grabber = QWidget.keyboardGrabber()
        if kb_grabber is not None:
            kb_grabber.releaseKeyboard()
        popup = QApplication.activePopupWidget()
        if popup is not None:
            popup.close()
    except Exception:
        pass

    def _run() -> None:
        global _EDITOR_REF
        try:
            background, geometry = capture_virtual_desktop()
            editor = ScreenshotEditor(
                background,
                geometry,
                cfg=cfg,
                state=state,
                notify_callback=notify_callback,
                host=host,
            )
        except Exception as exc:
            if on_done:
                on_done(None)
            QMessageBox.warning(None, "截图失败", str(exc))
            return

        _EDITOR_REF = editor

        def _finished(image):
            global _EDITOR_REF
            if _EDITOR_REF is editor:
                _EDITOR_REF = None
            editor.deleteLater()
            if on_done:
                on_done(image)

        editor.finished.connect(_finished)
        try:
            editor.show()
            editor.raise_()
            editor.activateWindow()
            editor.setFocus()
            if sys.platform == "win32":
                try:
                    import ctypes
                    hwnd = int(editor.winId())
                    user32 = ctypes.windll.user32
                    kernel32 = ctypes.windll.kernel32
                    fg_hwnd = user32.GetForegroundWindow()
                    fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
                    cur_tid = kernel32.GetCurrentThreadId()
                    attached = False
                    if fg_tid and fg_tid != cur_tid:
                        attached = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
                    try:
                        user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)
                        user32.BringWindowToTop(hwnd)
                        user32.SetForegroundWindow(hwnd)
                        user32.SetActiveWindow(hwnd)
                    finally:
                        if attached:
                            user32.AttachThreadInput(fg_tid, cur_tid, False)
                except Exception:
                    pass
        except Exception as exc:
            editor.close()
            if on_done and not editor._finished_emitted:
                on_done(None)
            QMessageBox.warning(None, "截图失败", str(exc))

    QTimer.singleShot(0, _run)
    return None
