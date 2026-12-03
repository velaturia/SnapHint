from __future__ import annotations

import ctypes
from collections.abc import Callable
import math
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QIODevice,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSaveFile,
    QSize,
    Qt,
    QThread,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QContextMenuEvent,
    QCursor,
    QFont,
    QGuiApplication,
    QIcon,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QRegion,
    QScreen,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QFileDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from background_tasks import background_tasks
from hotkey import MOD_CONTROL, MOD_NOREPEAT, MOD_SHIFT, SessionHotkeyFilter
from local_services import prefetch_local_ocr_image
from recorder import get_physical_capture_rect
from ui_motion import (
    AppleSegmentedControl,
    animate_child_slide_in,
    animate_collapsible_panel,
    animate_window_pop_in,
    animations_enabled,
    set_panel_expanded,
    stop_child_motion,
    stop_window_motion,
)
from window_detect import WindowRectDetector

_u32 = ctypes.WinDLL("user32", use_last_error=True)
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_LAYERED = 0x00080000
_WS_EX_NOACTIVATE = 0x08000000
_LWA_ALPHA = 0x00000002
_HWND_TOPMOST = ctypes.c_void_p(-1)
_SWP_NOMOVE = 0x0002
_SWP_NOSIZE = 0x0001
_SWP_NOACTIVATE = 0x0010
_SWP_FRAMECHANGED = 0x0020

_get_win_long = getattr(_u32, "GetWindowLongPtrW", _u32.GetWindowLongW)
_set_win_long = getattr(_u32, "SetWindowLongPtrW", _u32.SetWindowLongW)
_get_win_long.argtypes = [wintypes.HWND, ctypes.c_int]
_get_win_long.restype = ctypes.c_ssize_t
_set_win_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
_set_win_long.restype = ctypes.c_ssize_t

_u32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.COLORREF, wintypes.BYTE, wintypes.DWORD]
_u32.SetLayeredWindowAttributes.restype = wintypes.BOOL

_u32.SetWindowPos.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
_u32.SetWindowPos.restype = wintypes.BOOL

_u32.GetForegroundWindow.argtypes = []
_u32.GetForegroundWindow.restype = wintypes.HWND
_u32.SetForegroundWindow.argtypes = [wintypes.HWND]
_u32.SetForegroundWindow.restype = wintypes.BOOL
_u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_u32.GetWindowRect.restype = wintypes.BOOL
_u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_u32.GetClassNameW.restype = ctypes.c_int
_u32.GetClipCursor.argtypes = [ctypes.POINTER(wintypes.RECT)]
_u32.GetClipCursor.restype = wintypes.BOOL
_u32.ClipCursor.argtypes = [ctypes.POINTER(wintypes.RECT)]
_u32.ClipCursor.restype = wintypes.BOOL
_u32.GetSystemMetrics.argtypes = [ctypes.c_int]
_u32.GetSystemMetrics.restype = ctypes.c_int


class _CURSORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hCursor", wintypes.HANDLE),
        ("ptScreenPos", wintypes.POINT),
    ]


_u32.GetCursorInfo.argtypes = [ctypes.POINTER(_CURSORINFO)]
_u32.GetCursorInfo.restype = wintypes.BOOL

_CURSOR_SHOWING = 0x00000001
_SM_XVIRTUALSCREEN = 76
_SM_YVIRTUALSCREEN = 77
_SM_CXVIRTUALSCREEN = 78
_SM_CYVIRTUALSCREEN = 79


def _release_cursor_clip() -> None:
    """Release any OS cursor confinement (e.g., ClipCursor set by 3D/FPS games)."""
    try:
        _u32.ClipCursor(None)
    except Exception:
        pass


def _is_cursor_confined() -> bool:
    """Return True if the OS cursor is currently clipped to a sub-region of the virtual desktop."""
    try:
        rc = wintypes.RECT()
        if not _u32.GetClipCursor(ctypes.byref(rc)):
            return False
        vx = _u32.GetSystemMetrics(_SM_XVIRTUALSCREEN)
        vy = _u32.GetSystemMetrics(_SM_YVIRTUALSCREEN)
        vw = _u32.GetSystemMetrics(_SM_CXVIRTUALSCREEN)
        vh = _u32.GetSystemMetrics(_SM_CYVIRTUALSCREEN)
        clip_w = rc.right - rc.left
        clip_h = rc.bottom - rc.top
        return (
            clip_w < vw - 4
            or clip_h < vh - 4
            or rc.left > vx + 2
            or rc.top > vy + 2
        )
    except Exception:
        return False


def _detect_game_or_cursor_lock() -> bool:
    """
    Detect whether the foreground app is locking/hiding the cursor (typical in 3D/FPS games).
    When True, CaptureOverlay must take foreground focus so the game receives WM_ACTIVATEAPP(FALSE)
    and stops re-centering/re-clipping the mouse on every frame.
    """
    try:
        if _is_cursor_confined():
            return True
        ci = _CURSORINFO()
        ci.cbSize = ctypes.sizeof(_CURSORINFO)
        if _u32.GetCursorInfo(ctypes.byref(ci)) and not (ci.flags & _CURSOR_SHOWING):
            return True
        fg = _u32.GetForegroundWindow()
        if fg:
            cls_buf = ctypes.create_unicode_buffer(128)
            _u32.GetClassNameW(fg, cls_buf, 128)
            cls_name = cls_buf.value
            if cls_name not in ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
                rc = wintypes.RECT()
                if _u32.GetWindowRect(fg, ctypes.byref(rc)):
                    w = rc.right - rc.left
                    h = rc.bottom - rc.top
                    # Fullscreen or borderless-fullscreen window covering any monitor
                    for s in QGuiApplication.screens():
                        dpr = float(s.devicePixelRatio() or 1.0)
                        sw = int(round(s.geometry().width() * dpr))
                        sh = int(round(s.geometry().height() * dpr))
                        if abs(w - sw) <= 4 and abs(h - sh) <= 4:
                            return True
    except Exception:
        pass
    return False

_HK_ESC = 2101
_HK_ENTER = 2102
_HK_TAB = 2103
_HK_UNDO = 2104
_HK_COPY = 2105
_HK_SAVE = 2106
_HK_ASK = 2107

_SESSION_HOTKEYS: dict[int, tuple[int, int]] = {
    _HK_ESC: (MOD_NOREPEAT, 0x1B),
    _HK_ENTER: (MOD_NOREPEAT, 0x0D),
    _HK_TAB: (MOD_NOREPEAT, 0x09),
    _HK_UNDO: (MOD_CONTROL | MOD_NOREPEAT, ord("Z")),
    _HK_COPY: (MOD_CONTROL | MOD_NOREPEAT, ord("C")),
    _HK_SAVE: (MOD_CONTROL | MOD_NOREPEAT, ord("S")),
    _HK_ASK: (MOD_SHIFT | MOD_NOREPEAT, 0x0D),
}


COLOR_PRESETS = {
    "#FF4D4F": "红色",
    "#FAAD14": "黄色",
    "#07C160": "绿色",
    "#1677FF": "蓝色",
    "#FFFFFF": "白色",
    "#1F1F1F": "黑色",
}

THICKNESS_PRESETS = [2, 4, 7]
MIN_RECORD_PIXELS = 16
SELECTION_STEP = 6
ARROW_STEPS = {
    Qt.Key.Key_Left: QPoint(-1, 0),
    Qt.Key.Key_Right: QPoint(1, 0),
    Qt.Key.Key_Up: QPoint(0, -1),
    Qt.Key.Key_Down: QPoint(0, 1),
}


@dataclass
class Annotation:
    kind: str  # "rect" | "arrow" | "brush" | "mosaic" | "text"
    color: str = "#FF4D4F"
    width: int = 3
    start: QPointF = field(default_factory=QPointF)
    end: QPointF = field(default_factory=QPointF)
    points: list[QPointF] = field(default_factory=list)
    text: str = ""
    brush_path: QPainterPath | None = field(default=None, repr=False, compare=False)
    mosaic_stroke: _MosaicStroke | None = field(default=None, repr=False, compare=False)


@lru_cache(maxsize=96)
def _make_vector_icon(kind: str, color: str, size: int) -> QIcon:
    pixmap = QPixmap(size * 2, size * 2)
    pixmap.setDevicePixelRatio(2.0)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.scale(size / 18.0, size / 18.0)
    ink = QColor(color)
    pen = QPen(ink, 1.45, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)

    def stroke(*points: tuple[float, float]) -> None:
        path = QPainterPath(QPointF(*points[0]))
        for point in points[1:]:
            path.lineTo(*point)
        painter.drawPath(path)

    if kind == "rect":
        painter.drawRoundedRect(QRectF(2.5, 4.1, 13.0, 9.8), 2.2, 2.2)
    elif kind == "arrow":
        stroke((3.6, 14.4), (14.3, 3.7))
        stroke((8.3, 3.7), (14.3, 3.7), (14.3, 9.7))
    elif kind == "brush":
        stroke((7.2, 9.0), (12.8, 3.4))
        tip = QPainterPath(QPointF(12.8, 3.4))
        tip.quadTo(14.0, 2.4, 15.0, 3.5)
        tip.quadTo(16.0, 4.5, 15.0, 5.6)
        tip.lineTo(9.4, 11.2)
        tip.cubicTo(8.7, 14.9, 5.0, 14.8, 2.8, 14.7)
        tip.cubicTo(4.9, 13.6, 3.4, 9.6, 7.2, 9.0)
        tip.lineTo(9.4, 11.2)
        painter.drawPath(tip)
    elif kind == "mosaic":
        painter.setPen(Qt.PenStyle.NoPen)
        for row, weights in enumerate(((255, 215, 125), (215, 125, 215), (125, 215, 255))):
            for column, alpha in enumerate(weights):
                cell = QColor(ink)
                cell.setAlpha(alpha)
                painter.setBrush(cell)
                painter.drawRoundedRect(QRectF(2.6 + column * 4.6, 2.6 + row * 4.6, 3.6, 3.6), 0.75, 0.75)
    elif kind == "text":
        stroke((3.7, 5.7), (3.7, 3.8), (14.3, 3.8), (14.3, 5.7))
        stroke((9.0, 3.8), (9.0, 14.2))
        stroke((6.4, 14.2), (11.6, 14.2))
    elif kind == "undo":
        stroke((6.8, 3.8), (3.2, 7.3), (6.8, 10.7))
        path = QPainterPath(QPointF(3.2, 7.3))
        path.lineTo(10.7, 7.3)
        path.cubicTo(16.3, 7.3, 16.3, 14.1, 10.7, 14.1)
        path.lineTo(8.7, 14.1)
        painter.drawPath(path)
    elif kind == "translate":
        stroke((5.9, 2.3), (5.9, 3.9))
        stroke((2.0, 4.3), (9.8, 4.3))
        path = QPainterPath(QPointF(8.1, 4.3))
        path.quadTo(6.8, 8.3, 2.3, 10.8)
        painter.drawPath(path)
        path = QPainterPath(QPointF(4.1, 6.1))
        path.quadTo(5.7, 8.7, 8.3, 10.0)
        painter.drawPath(path)
        stroke((9.4, 15.6), (12.8, 8.3), (16.1, 15.6))
        stroke((10.6, 13.2), (14.9, 13.2))
    elif kind == "ocr":
        for x, y, dx, dy in ((2.5, 2.5, 1, 1), (15.5, 2.5, -1, 1), (2.5, 15.5, 1, -1), (15.5, 15.5, -1, -1)):
            corner = QPainterPath(QPointF(x, y + dy * 3.6))
            corner.lineTo(x, y + dy * 1.4)
            corner.quadTo(x, y, x + dx * 1.4, y)
            corner.lineTo(x + dx * 3.6, y)
            painter.drawPath(corner)
        stroke((5.8, 6.6), (12.2, 6.6))
        stroke((5.8, 9.0), (12.2, 9.0))
        stroke((5.8, 11.4), (9.6, 11.4))
    elif kind == "ask":
        spark = QPainterPath(QPointF(7.6, 3.4))
        spark.quadTo(8.7, 7.3, 12.8, 8.8)
        spark.quadTo(8.7, 10.1, 7.6, 14.4)
        spark.quadTo(6.5, 10.1, 2.5, 8.8)
        spark.quadTo(6.5, 7.3, 7.6, 3.4)
        spark.closeSubpath()
        painter.drawPath(spark)
        stroke((14.5, 2.8), (14.5, 6.5))
        stroke((12.7, 4.65), (16.3, 4.65))
    elif kind == "record":
        painter.drawEllipse(QRectF(2.6, 2.6, 12.8, 12.8))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#E44A51"))
        painter.drawEllipse(QPointF(9.0, 9.0), 3.35, 3.35)
    elif kind in ("rec_audio_on", "rec_audio_off"):
        speaker = QPainterPath(QPointF(2.5, 6.5))
        speaker.lineTo(5.3, 6.5)
        speaker.lineTo(9.0, 3.8)
        speaker.lineTo(9.0, 14.2)
        speaker.lineTo(5.3, 11.5)
        speaker.lineTo(2.5, 11.5)
        speaker.closeSubpath()
        painter.drawPath(speaker)
        if kind == "rec_audio_on":
            painter.drawArc(QRectF(8.1, 5.8, 5.2, 6.4), -45 * 16, 90 * 16)
            painter.drawArc(QRectF(9.0, 3.3, 7.1, 11.4), -53 * 16, 106 * 16)
        else:
            stroke((12.1, 7.0), (15.9, 11.0))
            stroke((15.9, 7.0), (12.1, 11.0))
    elif kind in ("rec_cursor_on", "rec_cursor_off"):
        cursor = QPainterPath(QPointF(4.6, 2.8))
        for point in ((4.6, 14.4), (7.6, 11.9), (10.0, 15.7), (12.0, 14.5), (9.7, 10.7), (13.5, 10.4)):
            cursor.lineTo(*point)
        cursor.closeSubpath()
        painter.drawPath(cursor)
        if kind == "rec_cursor_off":
            stroke((2.5, 15.6), (15.6, 2.5))
    elif kind == "rec_dot":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(ink)
        painter.drawEllipse(QPointF(9.0, 9.0), 4.5, 4.5)
    elif kind == "save":
        stroke((9.0, 2.5), (9.0, 10.5))
        stroke((5.9, 7.7), (9.0, 10.8), (12.1, 7.7))
        tray = QPainterPath(QPointF(3.2, 11.1))
        tray.lineTo(3.2, 13.3)
        tray.quadTo(3.2, 15.1, 5.0, 15.1)
        tray.lineTo(13.0, 15.1)
        tray.quadTo(14.8, 15.1, 14.8, 13.3)
        tray.lineTo(14.8, 11.1)
        painter.drawPath(tray)
    elif kind == "cancel":
        stroke((4.9, 4.9), (13.1, 13.1))
        stroke((13.1, 4.9), (4.9, 13.1))
    elif kind == "confirm":
        pen.setWidthF(1.95)
        painter.setPen(pen)
        stroke((3.5, 9.1), (7.2, 12.7), (14.5, 5.3))

    painter.end()
    return QIcon(pixmap)


def _draw_arrow(p: QPainter, start: QPointF, end: QPointF, color: QColor, width: float) -> None:
    dx = end.x() - start.x()
    dy = end.y() - start.y()
    length = math.hypot(dx, dy)
    if length < 3:
        return
    angle = math.atan2(dy, dx)
    head_len = max(12.0, width * 4.2)
    head_angle = math.radians(26)

    tip = end
    left = QPointF(
        tip.x() - head_len * math.cos(angle - head_angle),
        tip.y() - head_len * math.sin(angle - head_angle),
    )
    right = QPointF(
        tip.x() - head_len * math.cos(angle + head_angle),
        tip.y() - head_len * math.sin(angle + head_angle),
    )
    shaft_end = QPointF(
        tip.x() - (head_len * 0.72) * math.cos(angle),
        tip.y() - (head_len * 0.72) * math.sin(angle),
    )

    p.setPen(QPen(color, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.drawLine(start, shaft_end)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(color)
    p.drawPolygon(QPolygonF([tip, left, right]))


class _MosaicStroke:
    def __init__(self, brush_size: float) -> None:
        self.block = max(8, int(brush_size * 2.5))
        self.radius = max(10, int(brush_size * 3.5))
        self._processed = 0
        self._cells: dict[tuple[int, int], tuple[int, QColor]] = {}

    def extend(self, points: list[QPointF], image: QImage, dpr: float) -> None:
        step_size = self.block * 0.5
        for index in range(self._processed, len(points)):
            point = points[index]
            if index > 0:
                previous = points[index - 1]
                dx, dy = point.x() - previous.x(), point.y() - previous.y()
                steps = math.ceil(math.hypot(dx, dy) / step_size)
                for step in range(1, steps):
                    fraction = step / steps
                    self._stamp(previous.x() + dx * fraction, previous.y() + dy * fraction, image, dpr)
            self._stamp(point.x(), point.y(), image, dpr)
        self._processed = len(points)

    def _stamp(self, lx: float, ly: float, image: QImage, dpr: float) -> None:
        block, radius = self.block, self.radius
        half = block * 0.5
        gx0, gx1 = math.floor((lx - radius) / block), math.floor((lx + radius) / block)
        gy0, gy1 = math.floor((ly - radius) / block), math.floor((ly + radius) / block)
        for col in range(gx0, gx1 + 1):
            gx = col * block
            for row in range(gy0, gy1 + 1):
                key = (col, row)
                if key in self._cells or math.hypot(gx + half - lx, row * block + half - ly) > radius:
                    continue
                sx = max(0, min(image.width() - 1, int((gx + half) * dpr)))
                sy = max(0, min(image.height() - 1, int((row * block + half) * dpr)))
                self._cells[key] = (len(self._cells), QColor(image.pixel(sx, sy)))

    def draw(self, painter: QPainter, offset: QPointF, clip: QRect | None) -> None:
        block = self.block
        cells = self._cells.items()
        if clip is not None:
            # Include a halo for the half-pixel overlap and antialiasing.
            cols = range(math.floor((clip.left() - 2) / block), math.floor((clip.right() + 2) / block) + 1)
            rows = range(math.floor((clip.top() - 2) / block), math.floor((clip.bottom() + 2) / block) + 1)
            if len(cols) * len(rows) < len(cells):
                visible = (
                    (key, self._cells[key])
                    for row in rows for col in cols
                    if (key := (col, row)) in self._cells
                )
                cells = sorted(visible, key=lambda cell: cell[1][0])
        painter.setPen(Qt.PenStyle.NoPen)
        for (col, row), (_, color) in cells:
            painter.setBrush(color)
            painter.drawRect(QRectF(col * block - offset.x(), row * block - offset.y(), block + 0.5, block + 0.5))


def _render_annotation(
    p: QPainter,
    ann: Annotation,
    source_image: QImage,
    pixel_ratio: float,
    offset: QPointF = QPointF(0, 0),
    clip: QRect | None = None,
) -> None:
    c = QColor(ann.color)
    if ann.kind == "rect":
        p.setPen(QPen(c, ann.width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.SquareCap, Qt.PenJoinStyle.MiterJoin))
        p.setBrush(Qt.BrushStyle.NoBrush)
        rect = QRectF(ann.start - offset, ann.end - offset).normalized()
        p.drawRect(rect)
    elif ann.kind == "arrow":
        _draw_arrow(p, ann.start - offset, ann.end - offset, c, float(ann.width))
    elif ann.kind == "brush":
        if len(ann.points) < 2:
            return
        p.setPen(QPen(c, ann.width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.setBrush(Qt.BrushStyle.NoBrush)
        path = ann.brush_path
        if path is None:
            path = QPainterPath(ann.points[0])
            for point in ann.points[1:]:
                path.lineTo(point)
        p.save()
        p.translate(-offset)
        p.drawPath(path)
        p.restore()
    elif ann.kind == "mosaic":
        if ann.mosaic_stroke is None:
            ann.mosaic_stroke = _MosaicStroke(ann.width)
        ann.mosaic_stroke.extend(ann.points, source_image, pixel_ratio)
        ann.mosaic_stroke.draw(p, offset, clip)
    elif ann.kind == "text":
        if not ann.text.strip():
            return
        font_size = 13 + ann.width * 2
        font = QFont("Microsoft YaHei UI", font_size, QFont.Weight.DemiBold)
        p.setFont(font)
        # Subtle shadow for readability over any background
        shadow = QColor(0, 0, 0, 150) if c.lightness() > 80 else QColor(255, 255, 255, 160)
        pos = ann.start - offset
        p.setPen(shadow)
        p.drawText(pos + QPointF(1, 1), ann.text)
        p.setPen(c)
        p.drawText(pos, ann.text)


class FloatingToolbar(QFrame):
    tool_selected = Signal(str)
    undo_clicked = Signal()
    translate_clicked = Signal()
    ocr_clicked = Signal()
    ask_clicked = Signal()
    ask_custom_requested = Signal()
    record_requested = Signal(str, bool, int, bool)  # (fmt "mp4"|"gif", with_audio, fps, draw_mouse)
    layout_changed = Signal()
    save_clicked = Signal()
    cancel_clicked = Signal()
    confirm_clicked = Signal()
    style_changed = Signal(str, int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("CaptureToolbarContainer")
        self._active_tool = ""
        self._color = next(iter(COLOR_PRESETS))
        self._thickness = THICKNESS_PRESETS[1]

        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(10, 6, 10, 10)
        self._root.setSpacing(8)
        self._stacked = False

        # Keep drawing tools and capture actions in distinct groups.
        self._main_bar = QFrame()
        self._main_bar.setObjectName("MainBar")
        main_shadow = QGraphicsDropShadowEffect(self._main_bar)
        main_shadow.setBlurRadius(12)
        main_shadow.setOffset(0, 1)
        main_shadow.setColor(QColor(16, 32, 55, 21))
        self._main_bar.setGraphicsEffect(main_shadow)

        self._main_layout = QHBoxLayout(self._main_bar)
        self._main_layout.setContentsMargins(10, 7, 10, 7)
        self._main_layout.setSpacing(9)
        self._tools_group = QWidget()
        tool_lay = QHBoxLayout(self._tools_group)
        tool_lay.setContentsMargins(0, 0, 0, 0)
        tool_lay.setSpacing(3)
        self._main_layout.addWidget(self._tools_group)
        self._group_separator = self._make_sep()
        self._main_layout.addWidget(self._group_separator)
        self._actions_group = QWidget()
        action_lay = QHBoxLayout(self._actions_group)
        action_lay.setContentsMargins(0, 0, 0, 0)
        action_lay.setSpacing(3)
        self._main_layout.addWidget(self._actions_group)

        self._tool_buttons: dict[str, QToolButton] = {}
        draw_tools = [
            ("rect", "矩形"),
            ("arrow", "箭头"),
            ("brush", "画笔"),
            ("mosaic", "马赛克"),
            ("text", "文字"),
        ]
        for key, tip in draw_tools:
            btn = self._make_btn(key, tip, checkable=True)
            btn.clicked.connect(lambda checked, k=key: self._on_tool_toggle(k, checked))
            self._tool_buttons[key] = btn
            tool_lay.addWidget(btn)

        tool_lay.addWidget(self._make_sep())

        btn_undo = self._make_btn("undo", "撤销 (Ctrl+Z)")
        btn_undo.clicked.connect(self.undo_clicked)
        tool_lay.addWidget(btn_undo)

        btn_trans = self._make_btn("translate", "翻译（默认谷歌翻译，可一键换 AI）")
        btn_trans.clicked.connect(self.translate_clicked)
        action_lay.addWidget(btn_trans)

        btn_ocr = self._make_btn("ocr", "提取文字（默认本地 OCR，可一键换 AI）")
        btn_ocr.clicked.connect(self.ocr_clicked)
        action_lay.addWidget(btn_ocr)

        btn_ask = self._make_btn("ask", "解惑（自动猜你疑惑的地方并直接讲清 · 右键或 Shift+Enter 输入问题）", color="#2F5E98")
        btn_ask.clicked.connect(self.ask_clicked)
        btn_ask.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        btn_ask.customContextMenuRequested.connect(self._on_ask_context_menu)
        btn_ask.setText("AI 解惑")
        btn_ask.setObjectName("AskToolBtn")
        btn_ask.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        btn_ask.setFixedWidth(94)
        self._btn_ask = btn_ask
        action_lay.addWidget(btn_ask)

        btn_rec = self._make_btn("record", "录屏 / 录 GIF（点击展开录制选项）", checkable=True)
        btn_rec.setObjectName("RecToolBtn")
        btn_rec.clicked.connect(self._on_record_toggle)
        self._btn_rec = btn_rec
        action_lay.addWidget(btn_rec)

        action_lay.addWidget(self._make_sep())

        btn_save = self._make_btn("save", "保存图片 (Ctrl+S)")
        btn_save.clicked.connect(self.save_clicked)
        action_lay.addWidget(btn_save)

        btn_cancel = self._make_btn("cancel", "取消 (Esc)", color="#68717F")
        btn_cancel.clicked.connect(self.cancel_clicked)
        action_lay.addWidget(btn_cancel)

        btn_ok = self._make_btn("confirm", "复制到剪贴板 (Enter)", color="#FFFFFF")
        btn_ok.setObjectName("ConfirmToolBtn")
        btn_ok.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        btn_ok.setFixedSize(56, 36)
        btn_ok.clicked.connect(self.confirm_clicked)
        action_lay.addWidget(btn_ok)

        self._root.addWidget(self._main_bar, 0, Qt.AlignmentFlag.AlignLeft)

        # Compact Apple-style light sub-bar (visible only when a drawing tool is active)
        self._sub_bar = QFrame()
        self._sub_bar.setObjectName("SubBar")
        sub_shadow = QGraphicsDropShadowEffect(self._sub_bar)
        sub_shadow.setBlurRadius(10)
        sub_shadow.setOffset(0, 1)
        sub_shadow.setColor(QColor(16, 32, 55, 19))
        self._sub_bar.setGraphicsEffect(sub_shadow)

        sub_lay = QHBoxLayout(self._sub_bar)
        sub_lay.setContentsMargins(10, 6, 10, 6)
        sub_lay.setSpacing(8)

        self._thick_btns: list[tuple[int, QPushButton]] = []
        for idx, t in enumerate(THICKNESS_PRESETS):
            dot_sz = 7 + idx * 4
            b = QPushButton()
            b.setFixedSize(28, 28)
            b.setCheckable(True)
            b.setChecked(t == self._thickness)
            name = ("细线", "中线", "粗线")[idx]
            b.setToolTip(name)
            b.setAccessibleName(name)
            b.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(
                "QPushButton { border-radius: 14px; border: 1.5px solid transparent; background: transparent; }"
                "QPushButton:hover { background: rgba(0, 0, 0, 12); }"
                "QPushButton:checked { border: 1.5px solid #007AFF; background: rgba(0, 122, 255, 22); }"
                "QPushButton:focus { border: 2px solid #17365F; }"
            )
            pm = QPixmap(44, 44)
            pm.setDevicePixelRatio(2.0)
            pm.fill(Qt.GlobalColor.transparent)
            pt = QPainter(pm)
            pt.setRenderHint(QPainter.RenderHint.Antialiasing)
            pt.setPen(Qt.PenStyle.NoPen)
            pt.setBrush(QColor("#48484A"))
            pt.drawEllipse(QPointF(11, 11), dot_sz / 2, dot_sz / 2)
            pt.end()
            b.setIcon(QIcon(pm))
            b.setIconSize(QSize(22, 22))
            b.clicked.connect(lambda _=False, val=t: self._set_thickness(val))
            self._thick_btns.append((t, b))
            sub_lay.addWidget(b)

        self._color_sep = self._make_sep()
        sub_lay.addWidget(self._color_sep)

        self._color_btns: list[tuple[str, QPushButton]] = []
        for hex_c, name in COLOR_PRESETS.items():
            cb = QPushButton()
            cb.setFixedSize(24, 24)
            cb.setCheckable(True)
            cb.setChecked(hex_c == self._color)
            cb.setToolTip(name)
            cb.setAccessibleName(name)
            cb.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            cb.setCursor(Qt.CursorShape.PointingHandCursor)
            border = "#C7C7CC" if hex_c.upper() == "#FFFFFF" else "rgba(0, 0, 0, 28)"
            cb.setStyleSheet(
                f"QPushButton {{ background: {hex_c}; border-radius: 12px; border: 1.5px solid {border}; }}"
                f"QPushButton:checked {{ border: 2.5px solid #007AFF; }}"
                "QPushButton:focus { border: 3px solid #17365F; }"
            )
            cb.clicked.connect(lambda _=False, hc=hex_c: self._set_color(hc))
            self._color_btns.append((hex_c, cb))
            sub_lay.addWidget(cb)

        self._sub_bar.hide()
        self._root.addWidget(self._sub_bar, 0, Qt.AlignmentFlag.AlignLeft)

        # Apple macOS Control-Center style recording options dock (visible when Record button is toggled)
        self._rec_fmt = "mp4"
        self._rec_fps = 30
        self._rec_audio = True
        self._rec_mouse = True

        self._rec_bar = QFrame()
        self._rec_bar.setObjectName("RecBar")
        rec_shadow = QGraphicsDropShadowEffect(self._rec_bar)
        rec_shadow.setBlurRadius(10)
        rec_shadow.setOffset(0, 1)
        rec_shadow.setColor(QColor(16, 32, 55, 19))
        self._rec_bar.setGraphicsEffect(rec_shadow)

        rec_content = QVBoxLayout(self._rec_bar)
        rec_content.setContentsMargins(10, 8, 10, 8)
        rec_content.setSpacing(5)
        self._rec_layout = QHBoxLayout()
        rec_content.addLayout(self._rec_layout)
        self._rec_layout.setSpacing(10)
        self._rec_format_group = QWidget()
        format_lay = QHBoxLayout(self._rec_format_group)
        format_lay.setContentsMargins(0, 0, 0, 0)
        format_lay.setSpacing(8)
        self._rec_layout.addWidget(self._rec_format_group)
        self._rec_options_group = QWidget()
        options_lay = QHBoxLayout(self._rec_options_group)
        options_lay.setContentsMargins(0, 0, 0, 0)
        options_lay.setSpacing(5)
        self._rec_layout.addWidget(self._rec_options_group)

        def _toggle_pill(label: str, tip: str, checked: bool = True) -> QPushButton:
            b = QPushButton(label)
            b.setObjectName("RecTogglePill")
            b.setToolTip(tip)
            b.setCheckable(True)
            b.setChecked(checked)
            b.setFixedHeight(34)
            b.setIconSize(QSize(14, 14))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            return b

        # Format sliding segmented control: [ MP4 | GIF ]
        self._seg_fmt = AppleSegmentedControl(
            [
                ("MP4", "mp4", "录制高清视频（H.264）"),
                ("GIF", "gif", "录制高清循环动图（两遍调色板）"),
            ],
            initial_index=0,
            height=34,
            font_size=11.5,
            h_padding=10,
        )
        self._seg_fmt.setAccessibleName("录制格式")
        self._seg_fmt.current_changed.connect(lambda _idx, val: self._set_rec_fmt(str(val)))
        format_lay.addWidget(self._seg_fmt)

        # FPS sliding segmented control: [ 30fps | 60fps ] (or [ 15fps | 24fps ] for GIF)
        self._seg_fps = AppleSegmentedControl(
            [
                ("30fps", False, "流畅省体积"),
                ("60fps", True, "丝滑高帧率"),
            ],
            initial_index=0,
            height=34,
            font_size=11.5,
            h_padding=10,
        )
        self._seg_fps.setAccessibleName("录制帧率")
        self._seg_fps.current_changed.connect(lambda _idx, val: self._set_rec_fps_tier(bool(val)))
        format_lay.addWidget(self._seg_fps)

        # Borderless SF-icon toggle pills: 系统声 / 光标
        self._btn_rec_audio = _toggle_pill("声音", "同步录制电脑系统声音（WASAPI 回环）", checked=True)
        self._btn_rec_audio.toggled.connect(self._on_rec_audio_toggled)
        options_lay.addWidget(self._btn_rec_audio)

        self._btn_rec_mouse = _toggle_pill("光标", "画面中显示鼠标指针", checked=True)
        self._btn_rec_mouse.toggled.connect(self._on_rec_mouse_toggled)
        options_lay.addWidget(self._btn_rec_mouse)

        self._rec_audio_sep = self._make_sep()
        options_lay.addWidget(self._rec_audio_sep)

        self._btn_start_rec = QPushButton("开始录制")
        self._btn_start_rec.setObjectName("RecStartBtn")
        self._btn_start_rec.setFixedHeight(34)
        self._btn_start_rec.setIcon(_make_vector_icon("rec_dot", color="#FFFFFF", size=11))
        self._btn_start_rec.setIconSize(QSize(11, 11))
        self._btn_start_rec.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_start_rec.clicked.connect(self._emit_start_record)
        options_lay.addWidget(self._btn_start_rec)
        self._rec_size_hint = QLabel(f"请扩大选区，宽和高都需要至少 {MIN_RECORD_PIXELS} 像素。")
        self._rec_size_hint.setObjectName("RecSizeHint")
        self._rec_size_hint.setWordWrap(True)
        rec_content.addWidget(self._rec_size_hint)
        self.set_recordable(False)

        self._sync_rec_toggle_icons()
        self._rec_bar.hide()
        self._root.addWidget(self._rec_bar, 0, Qt.AlignmentFlag.AlignRight)

        self.setStyleSheet(
            """
            QFrame#CaptureToolbarContainer { background: transparent; }
            QFrame#MainBar {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 rgba(247, 249, 253, 253), stop:1 rgba(252, 253, 255, 253));
                border: 1px solid rgba(44, 63, 89, 30);
                border-radius: 15px;
            }
            QFrame#SubBar {
                background-color: rgba(252, 252, 254, 245);
                border: 1px solid rgba(15, 23, 42, 22);
                border-radius: 13px;
            }
            QFrame#RecBar {
                background-color: rgba(252, 252, 254, 248);
                border: 1px solid rgba(15, 23, 42, 22);
                border-radius: 14px;
            }
            QToolButton {
                background: transparent;
                border: 1px solid transparent;
                border-radius: 9px;
                padding: 5px;
            }
            QToolButton:hover { background: rgba(15, 23, 42, 12); }
            QToolButton:pressed { background: rgba(15, 23, 42, 22); }
            QToolButton#AskToolBtn {
                color: #2F5E98;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
                font-weight: 600;
                background: #EDF3FB;
                border: 1px solid #E3EBF7;
                padding: 0px 8px;
            }
            QToolButton#AskToolBtn:hover { background: #DFECFF; }
            QToolButton#ConfirmToolBtn {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #285FBA, stop:1 #316CC8);
                border: 1px solid #2A60B7;
                border-radius: 10px;
            }
            QToolButton#ConfirmToolBtn:hover { background: #2D68C3; }
            QToolButton#ConfirmToolBtn:pressed { background: #1C4DA5; }
            QToolButton:checked {
                background: rgba(0, 122, 255, 22);
                border: 1px solid rgba(0, 122, 255, 92);
            }
            QToolButton#RecToolBtn:checked {
                background: rgba(255, 59, 48, 18);
                border: 1px solid rgba(255, 59, 48, 76);
            }
            QToolButton:focus, QToolButton#AskToolBtn:focus, QToolButton#RecToolBtn:focus,
            QToolButton#ConfirmToolBtn:focus { border: 2px solid #102849; }
            QPushButton#RecTogglePill {
                background: transparent;
                color: #566274;
                border: 1px solid transparent;
                border-radius: 8px;
                padding: 0px 9px;
                font-family: "Microsoft YaHei UI";
                font-size: 11.5px;
                font-weight: 500;
            }
            QPushButton#RecTogglePill:hover {
                background: rgba(15, 23, 42, 12);
                color: #3A3A3C;
            }
            QPushButton#RecTogglePill:checked {
                background: rgba(0, 122, 255, 20);
                color: #0066D6;
                font-weight: 600;
            }
            QPushButton#RecTogglePill:checked:hover {
                background: rgba(0, 122, 255, 30);
            }
            QPushButton#RecTogglePill:disabled {
                color: #8E8E93;
                background: transparent;
            }
            QLabel#RecSizeHint { color: #4C586B; font-size: 12px; }
            QPushButton#RecStartBtn {
                background: #B82D26;
                color: #FFFFFF;
                border: 1px solid #B82D26;
                border-radius: 14px;
                padding: 0px 13px;
                font-family: "Microsoft YaHei UI";
                font-size: 11.5px;
                font-weight: 600;
            }
            QPushButton#RecStartBtn:hover {
                background: #A52923;
            }
            QPushButton#RecStartBtn:pressed {
                background: #90201A;
            }
            QPushButton#RecStartBtn:disabled { background: #E6EBF2; color: #566274; border-color: #E6EBF2; }
            QPushButton#RecTogglePill:focus, QPushButton#RecStartBtn:focus { border: 2px solid #102849; }
            """
        )

    def _make_btn(self, icon_kind: str, tooltip: str, checkable: bool = False, color: str = "#39475A") -> QToolButton:
        btn = QToolButton()
        btn.setFixedSize(38, 38)
        btn.setIcon(_make_vector_icon(icon_kind, color=color, size=22))
        btn.setIconSize(QSize(22, 22))
        btn.setToolTip(tooltip)
        btn.setAccessibleName(tooltip.split(' (', 1)[0])
        btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        btn.setCheckable(checkable)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        return btn

    def _make_sep(self) -> QFrame:
        sep = QFrame()
        sep.setFixedSize(1, 22)
        sep.setStyleSheet("background: rgba(0, 0, 0, 24);")
        return sep

    def fit_to_width(self, width: int) -> None:
        wide = self._tools_group.sizeHint().width() + self._actions_group.sizeHint().width() + 60
        stacked = width < wide
        if stacked != self._stacked:
            self._stacked = stacked
            direction = QHBoxLayout.Direction.TopToBottom if stacked else QHBoxLayout.Direction.LeftToRight
            self._group_separator.setVisible(not stacked)
            self._main_layout.setDirection(direction)
            self._main_bar.updateGeometry()
        rec_wide = self._rec_format_group.sizeHint().width() + self._rec_options_group.sizeHint().width() + 56
        rec_direction = QHBoxLayout.Direction.TopToBottom if width < rec_wide else QHBoxLayout.Direction.LeftToRight
        if self._rec_layout.direction() != rec_direction:
            self._rec_layout.setDirection(rec_direction)
            self._rec_bar.updateGeometry()

    def set_recordable(self, ready: bool) -> None:
        self._btn_start_rec.setEnabled(ready)
        self._rec_size_hint.setVisible(not ready)
        self._btn_start_rec.setAccessibleDescription("" if ready else self._rec_size_hint.text())

    def set_above_selection(self, above: bool) -> None:
        direction = QVBoxLayout.Direction.BottomToTop if above else QVBoxLayout.Direction.TopToBottom
        if self._root.direction() != direction:
            self._root.setDirection(direction)

    def preferred_open_height(self) -> int:
        return self._main_bar.sizeHint().height() + max(
            self._sub_bar.sizeHint().height(), self._rec_bar.sizeHint().height()
        ) + 28

    def _notify_panel_step(self) -> None:
        self.layout_changed.emit()

    def _on_tool_toggle(self, key: str, checked: bool) -> None:
        self._active_tool = key if checked else ""
        if checked:
            self._btn_rec.setChecked(False)
            set_panel_expanded(self._rec_bar, False)
            for other_key, button in self._tool_buttons.items():
                if other_key != key:
                    button.setChecked(False)
            self._color_sep.setVisible(key != "mosaic")
            for _, button in self._color_btns:
                button.setVisible(key != "mosaic")

        self._set_options_open(self._sub_bar, checked)
        self.tool_selected.emit(self._active_tool)

    def _set_options_open(self, panel: QWidget, expand: bool) -> None:
        if self.isVisible():
            if panel.isHidden() or not expand or panel.maximumHeight() < 16777215:
                animate_collapsible_panel(panel, expand, duration=165 if expand else 130, on_step=self._notify_panel_step)
        else:
            set_panel_expanded(panel, expand)
        self._notify_panel_step()

    def has_open_options(self) -> bool:
        return bool(self._active_tool or self._btn_rec.isChecked())

    def clear_active_tool(self) -> None:
        self._active_tool = ""
        for button in self._tool_buttons.values():
            button.setChecked(False)
        self._btn_rec.setChecked(False)
        set_panel_expanded(self._sub_bar, False)
        set_panel_expanded(self._rec_bar, False)
        self.tool_selected.emit("")

    def _set_thickness(self, val: int) -> None:
        self._thickness = val
        for t, b in self._thick_btns:
            b.setChecked(t == val)
        self.style_changed.emit(self._color, self._thickness)

    def _set_color(self, hex_c: str) -> None:
        self._color = hex_c
        for c, b in self._color_btns:
            b.setChecked(c == hex_c)
        self.style_changed.emit(self._color, self._thickness)

    @property
    def current_color(self) -> str:
        return self._color

    @property
    def current_thickness(self) -> int:
        return self._thickness

    def _on_ask_context_menu(self, _pos) -> None:
        self.ask_custom_requested.emit()

    def _on_record_toggle(self, checked: bool) -> None:
        if checked:
            self._active_tool = ""
            for button in self._tool_buttons.values():
                button.setChecked(False)
            set_panel_expanded(self._sub_bar, False)
            self.tool_selected.emit("")
        set_panel_expanded(self._rec_bar, checked)
        self.layout_changed.emit()

    def _sync_rec_toggle_icons(self) -> None:
        audio_enabled = self._rec_audio and self._rec_fmt == "mp4"
        self._btn_rec_audio.setIcon(
            _make_vector_icon(
                "rec_audio_on" if audio_enabled else "rec_audio_off",
                color="#0066D6" if audio_enabled else "#8E8E93",
                size=14,
            )
        )
        self._btn_rec_mouse.setIcon(
            _make_vector_icon(
                "rec_cursor_on" if self._rec_mouse else "rec_cursor_off",
                color="#0066D6" if self._rec_mouse else "#8E8E93",
                size=14,
            )
        )

    def _on_rec_audio_toggled(self, checked: bool) -> None:
        self._rec_audio = bool(checked)
        self._sync_rec_toggle_icons()

    def _on_rec_mouse_toggled(self, checked: bool) -> None:
        self._rec_mouse = bool(checked)
        self._sync_rec_toggle_icons()

    def _set_rec_fmt(self, fmt: str) -> None:
        self._rec_fmt = "gif" if fmt == "gif" else "mp4"
        is_gif = self._rec_fmt == "gif"
        self._btn_rec_audio.setEnabled(not is_gif)
        self._btn_rec_audio.setToolTip("GIF 不支持声音" if is_gif else "同步录制电脑系统声音（WASAPI 回环）")
        self._sync_rec_toggle_icons()
        high_tier = bool(self._seg_fps.current_value)
        if is_gif:
            self._seg_fps.set_item_text(0, "15fps")
            self._seg_fps.set_item_text(1, "24fps")
            self._rec_fps = 24 if high_tier else 15
        else:
            self._seg_fps.set_item_text(0, "30fps")
            self._seg_fps.set_item_text(1, "60fps")
            self._rec_fps = 60 if high_tier else 30
        self.layout_changed.emit()

    def _set_rec_fps_tier(self, high: bool) -> None:
        if self._rec_fmt == "gif":
            self._rec_fps = 24 if high else 15
        else:
            self._rec_fps = 60 if high else 30

    def _emit_start_record(self) -> None:
        if not self._btn_start_rec.isEnabled():
            return
        with_audio = self._rec_audio if self._rec_fmt == "mp4" else False
        self.record_requested.emit(self._rec_fmt, with_audio, self._rec_fps, self._rec_mouse)

    def set_annotation_hint(self, has_focus: bool) -> None:
        if has_focus:
            self._btn_ask.setToolTip("解惑：直接讲清所标注的区域（右键或 Shift+Enter 输入问题）")
            self._btn_ask.setStyleSheet(
                "QToolButton { background: rgba(0, 122, 255, 18); border: 1px solid rgba(0, 122, 255, 78); border-radius: 8px; padding: 5px; }"
                "QToolButton:hover { background: rgba(0, 122, 255, 30); }"
            )
        else:
            self._btn_ask.setToolTip("解惑（自动猜你疑惑的地方并直接讲清 · 右键或 Shift+Enter 输入问题）")
            self._btn_ask.setStyleSheet("")


class _FloatingTextEdit(QLineEdit):
    """Tiny standalone floating text input so typing works while CaptureOverlay stays WS_EX_NOACTIVATE."""

    cancelled = Signal()

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setPlaceholderText("输入文字，回车确认")
        self.setMinimumWidth(150)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.cancelled.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class InlineAskBar(QFrame):
    """Spotlight-style compact floating prompt bar (standalone tiny Tool window so overlay stays non-activating)."""

    submitted = Signal(str)  # "__ANNOTATE__" or custom question string
    cancelled = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setObjectName("InlineAskBar")
        self._has_focus = False
        self._chips: list[QPushButton] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 4, 8, 10)
        outer.setSpacing(0)

        card = QFrame()
        card.setObjectName("AskCard")
        shadow = QGraphicsDropShadowEffect(card)
        shadow.setBlurRadius(20)
        shadow.setOffset(0, 4)
        shadow.setColor(QColor(0, 0, 0, 44))
        card.setGraphicsEffect(shadow)
        outer.addWidget(card)

        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(8)

        row = QHBoxLayout()
        row.setSpacing(8)
        self._input = QLineEdit()
        self._input.setObjectName("AskInput")
        self._input.setAccessibleName("输入截图问题")
        self._input.setMinimumWidth(320)
        self._input.returnPressed.connect(self._on_submit)
        row.addWidget(self._input, 1)

        self._btn_go = QPushButton("解答")
        self._btn_go.setObjectName("AskGoBtn")
        self._btn_go.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_go.clicked.connect(self._on_submit)
        row.addWidget(self._btn_go)
        lay.addLayout(row)

        self._chip_row = QHBoxLayout()
        self._chip_row.setSpacing(6)
        lay.addLayout(self._chip_row)

        self.setStyleSheet(
            """
            QFrame#InlineAskBar { background: transparent; }
            QFrame#AskCard {
                background-color: rgba(252, 252, 254, 248);
                border: 1px solid rgba(15, 23, 42, 24);
                border-radius: 14px;
            }
            QLineEdit#AskInput {
                background: #F2F2F7;
                border: 1px solid rgba(15, 23, 42, 18);
                border-radius: 9px;
                padding: 7px 11px;
                color: #1D1D1F;
                font-family: "Microsoft YaHei UI";
                font-size: 13px;
            }
            QLineEdit#AskInput:focus {
                background: #FFFFFF;
                border: 1.5px solid #007AFF;
            }
            QPushButton#AskGoBtn {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #1486FF, stop:1 #007AFF);
                color: #FFFFFF;
                border: none;
                border-radius: 9px;
                padding: 7px 16px;
                font-family: "Microsoft YaHei UI";
                font-size: 13px;
                font-weight: 600;
            }
            QPushButton#AskGoBtn:hover {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #0B78F0, stop:1 #0066D6);
            }
            QPushButton#AskGoBtn:pressed { background: #005BBF; }
            QPushButton#AskChip {
                background: #F2F2F7;
                color: #3A3A3C;
                border: 1px solid rgba(15, 23, 42, 14);
                border-radius: 12px;
                padding: 4px 11px;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
            }
            QPushButton#AskChip:hover {
                background: #EAF3FF;
                border-color: rgba(0, 122, 255, 78);
                color: #0066D6;
            }
            QPushButton#AskChipPrimary {
                background: rgba(0, 122, 255, 20);
                color: #0066D6;
                border: 1px solid rgba(0, 122, 255, 90);
                border-radius: 12px;
                padding: 4px 11px;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton#AskChipPrimary:hover {
                background: rgba(0, 122, 255, 34);
            }
            """
        )

    def prepare(self, has_focus_annotations: bool) -> None:
        self._has_focus = has_focus_annotations
        self._input.clear()
        if has_focus_annotations:
            self._input.setPlaceholderText("直接回车解读标注，或补充具体问题…")
        else:
            self._input.setPlaceholderText("输入问题回车解答，或点下方快捷词…")

        while self._chip_row.count():
            item = self._chip_row.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._chips.clear()

        if has_focus_annotations:
            presets = [
                ("解释标注", "__ANNOTATE__", True),
                ("解释报错", "请结合图中标注与上下文，先用一句话说明报错原因，再给可直接执行的解决步骤。", False),
                ("怎么操作", "请结合图中标注位置，直接告诉我应该怎么选或下一步怎么操作，越简明越好。", False),
                ("总结要点", "请用简洁条目总结这张截图的核心信息。", False),
            ]
        else:
            presets = [
                ("解释报错", "请分析这张截图里的报错或提示信息，先用一句话说明原因，再给可直接执行的解决步骤。", False),
                ("看懂此图", "请用最简洁的话说明这张截图的核心内容、重点和结论。", False),
                ("提取代码", "请准确提取图中的代码或命令并用代码块输出，不要多余解释。", False),
                ("总结要点", "请用简洁条目总结这张截图的核心信息。", False),
            ]

        for label, prompt, is_primary in presets:
            b = QPushButton(label)
            b.setObjectName("AskChipPrimary" if is_primary else "AskChip")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, pr=prompt: self.submitted.emit(pr))
            self._chips.append(b)
            self._chip_row.addWidget(b)
        self._chip_row.addStretch(1)
        self.adjustSize()

    def focus_input(self) -> None:
        self._input.setFocus()

    def _on_submit(self) -> None:
        text = self._input.text().strip()
        if text:
            self.submitted.emit(text)
        elif self._has_focus:
            self.submitted.emit("__ANNOTATE__")

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.cancelled.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class _SaveImageWorker(QThread):
    completed = Signal(str)

    def __init__(self, path: Path, image: QImage) -> None:
        super().__init__()
        self._path = path
        self._image = image

    def run(self) -> None:
        output = QSaveFile(str(self._path))
        fmt = "JPEG" if self._path.suffix.lower() in (".jpg", ".jpeg") else "PNG"
        if not output.open(QIODevice.OpenModeFlag.WriteOnly):
            self.completed.emit(output.errorString())
        elif not self._image.save(output, fmt):
            output.cancelWriting()
            self.completed.emit("无法编码截图，请尝试 PNG 或更换保存位置。")
        elif not output.commit():
            self.completed.emit(output.errorString())
        else:
            self.completed.emit("")


class CaptureOverlay(QWidget):
    # (png_bytes, mode "translate"|"ocr"|"annotate"|"ask", global_selection_rect, custom_prompt, has_focus_annotations)
    ai_requested = Signal(QImage, str, QRect, str, bool)
    # (logical_global_rect, physical_rect, fmt "mp4"|"gif", with_audio, fps, draw_mouse)
    record_requested = Signal(QRect, QRect, str, bool, int, bool)
    image_picked = Signal(QImage)
    copied_done = Signal()
    closed = Signal()

    HANDLE_MARGIN = 7

    def __init__(
        self,
        save_dir: str,
        prefetch_ocr: bool = False,
        screen: QScreen | None = None,
        detector: WindowRectDetector | None = None,
        virtual_rect: QRect | None = None,
        session: CaptureSession | None = None,
        take_focus: bool = False,
        parent: QWidget | None = None,
        *,
        take_prepared_toolbar: Callable[[], FloatingToolbar | None] | None = None,
        pick_image_only: bool = False,
    ) -> None:
        super().__init__(parent)
        self._save_dir = save_dir
        self._take_prepared_toolbar = take_prepared_toolbar
        self._pick_image_only = pick_image_only
        self._prefetch_ocr = prefetch_ocr and not pick_image_only
        self._screen = screen
        self._session = session
        self._take_focus = take_focus
        self._allow_activation = take_focus
        self._owns_detector = detector is None
        self._prefetch_timer = QTimer(self)
        self._prefetch_timer.setInterval(280)
        self._prefetch_timer.setSingleShot(True)
        self._prefetch_timer.timeout.connect(self._prefetch_ocr_now)
        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName("截图选区")
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.CrossCursor)

        if screen is not None:
            # Per-screen native-DPI mode: each monitor gets its own overlay at its exact
            # physical DPI so mixed-DPI setups never stretch, blur, or clip secondary screens.
            srect = screen.geometry()
            vrect = virtual_rect if virtual_rect is not None else QRect(srect)
            self._screen_rect = QRect(srect)
            self._virtual_rect = QRect(vrect)
            self._origin_global = srect.topLeft()
            self._detector_offset = srect.topLeft() - vrect.topLeft()

            self._detector = detector if detector is not None else WindowRectDetector([screen], srect)
            self._detector.enriched.connect(self._on_detector_enriched)

            self._bg_pixmap = screen.grabWindow(0)
            self._dpr = max(0.5, float(self._bg_pixmap.devicePixelRatio() or screen.devicePixelRatio() or 1.0))
            self._bg_image = QImage()
            geom = srect
        else:
            # Standalone fallback (kept for single-overlay callers/tests)
            screens = QGuiApplication.screens()
            vrect = QRect()
            max_dpr = 1.0
            for s in screens:
                vrect = vrect.united(s.geometry())
                max_dpr = max(max_dpr, float(s.devicePixelRatio()))

            self._screen_rect = QRect(vrect)
            self._virtual_rect = QRect(vrect)
            self._origin_global = vrect.topLeft()
            self._detector_offset = QPoint(0, 0)

            self._detector = detector if detector is not None else WindowRectDetector(screens, vrect)
            self._detector.enriched.connect(self._on_detector_enriched)

            self._dpr = max_dpr
            self._bg_image = QImage(
                int(round(vrect.width() * max_dpr)),
                int(round(vrect.height() * max_dpr)),
                QImage.Format.Format_RGB32,
            )
            self._bg_image.setDevicePixelRatio(max_dpr)
            self._bg_image.fill(Qt.GlobalColor.black)

            painter = QPainter(self._bg_image)
            for s in screens:
                shot = s.grabWindow(0)
                g = s.geometry()
                target = QRect(g.x() - vrect.x(), g.y() - vrect.y(), g.width(), g.height())
                painter.drawPixmap(target, shot)
            painter.end()
            geom = vrect

            self._bg_pixmap = QPixmap.fromImage(self._bg_image)
        if not self._bg_pixmap.isNull() and self._bg_pixmap.devicePixelRatio() != self._dpr:
            self._bg_pixmap.setDevicePixelRatio(self._dpr)

        self.setGeometry(geom)

        self._selection = QRect()
        self._rendered_crop: tuple[QRect, tuple[Annotation, ...], QImage] | None = None
        self._hover_candidates: list[QRect] = []
        self._hover_index = 0
        self._hover_rect = QRect()
        self._hover_display_rect = QRectF()
        self._hover_anim: QVariantAnimation | None = None
        self._pressed_hover_rect = QRect()

        self._state = "idle"  # idle | pending_click | selecting | moving | resizing | drawing
        self._drag_origin = QPoint()
        self._orig_selection = QRect()
        self._resize_edges = ""

        self._active_tool = ""
        self._color = next(iter(COLOR_PRESETS))
        self._thickness = THICKNESS_PRESETS[1]
        self._annotations: list[Annotation] = []
        self._ann_version = 0
        self._ann_layer: QPixmap | None = None
        self._ann_layer_key: tuple[int, int, int, int, int] | None = None
        self._current_ann: Annotation | None = None

        self._text_input: QLineEdit | None = None
        self._text_pos = QPointF()

        self._toolbar_widget: FloatingToolbar | None = None
        self._ask_bar: InlineAskBar | None = None
        self._restore_ask_after_save = False
        self._filter_installed = False
        if self._session is None:
            self._session_hotkeys = SessionHotkeyFilter(self)
            self._session_hotkeys.activated.connect(self.handle_session_hotkey)

    @property
    def _toolbar(self) -> FloatingToolbar:
        if self._toolbar_widget is None:
            toolbar = self._take_prepared_toolbar() if self._take_prepared_toolbar is not None else None
            if toolbar is None:
                toolbar = FloatingToolbar(self)
            else:
                toolbar.setParent(self)
            self._toolbar_widget = toolbar
            toolbar.hide()
            toolbar.tool_selected.connect(self._on_tool_selected)
            toolbar.style_changed.connect(self._on_style_changed)
            toolbar.undo_clicked.connect(self._undo)
            toolbar.translate_clicked.connect(lambda: self._emit_ai("translate"))
            toolbar.ocr_clicked.connect(lambda: self._emit_ai("ocr"))
            toolbar.ask_clicked.connect(self._on_quick_explain)
            toolbar.ask_custom_requested.connect(self._open_inline_ask)
            toolbar.record_requested.connect(self._emit_record)
            toolbar.layout_changed.connect(self._position_toolbar)
            toolbar.save_clicked.connect(self._save_image)
            toolbar.cancel_clicked.connect(self._cancel)
            toolbar.confirm_clicked.connect(self._copy_and_close)
        return self._toolbar_widget

    def _ask_open(self) -> bool:
        return self._ask_bar is not None and self._ask_bar.isVisible()

    def _apply_non_fullscreen_win32_style(self) -> None:
        """Prevent Windows DWM / Wallpaper Engine / desktop pets from treating overlay as a fullscreen app."""
        try:
            hwnd = int(self.winId())
            ex_style = _get_win_long(hwnd, _GWL_EXSTYLE)
            ex_style |= _WS_EX_TOOLWINDOW | _WS_EX_LAYERED
            if self._allow_activation:
                ex_style &= ~_WS_EX_NOACTIVATE
            else:
                ex_style |= _WS_EX_NOACTIVATE
            _set_win_long(hwnd, _GWL_EXSTYLE, ex_style)
            # 254/255 alpha is visually identical and GPU-composited, while opting out of opaque fullscreen detection
            _u32.SetLayeredWindowAttributes(hwnd, 0, 254, _LWA_ALPHA)
            swp_flags = _SWP_NOMOVE | _SWP_NOSIZE | _SWP_FRAMECHANGED
            if not self._allow_activation:
                swp_flags |= _SWP_NOACTIVATE
            _u32.SetWindowPos(
                hwnd,
                _HWND_TOPMOST,
                0,
                0,
                0,
                0,
                swp_flags,
            )
        except Exception:
            pass

    def _activate_keyboard(self) -> None:
        if not self._allow_activation:
            self._allow_activation = True
            self._apply_non_fullscreen_win32_style()
        self.raise_()
        self.activateWindow()
        self.setFocus()
        _u32.SetForegroundWindow(int(self.winId()))
        self._arm_session_hotkeys()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange and self.isActiveWindow() and self.has_selection():
            self._disarm_session_hotkeys()

    def _arm_session_hotkeys(self) -> None:
        if self._session is not None:
            self._session.arm_hotkeys()
            return
        if self.isActiveWindow() and self.has_selection():
            self._disarm_session_hotkeys()
            return
        app = QApplication.instance()
        if app is not None and not self._filter_installed:
            app.installNativeEventFilter(self._session_hotkeys)
            self._filter_installed = True
        self._session_hotkeys.register_bindings(_SESSION_HOTKEYS)

    def _disarm_session_hotkeys(self) -> None:
        if self._session is not None:
            self._session.disarm_hotkeys()
            return
        self._session_hotkeys.unregister_all()

    def _remove_session_hotkey_filter(self) -> None:
        if self._session is not None:
            return
        self._session_hotkeys.unregister_all()
        app = QApplication.instance()
        if app is not None and self._filter_installed:
            app.removeNativeEventFilter(self._session_hotkeys)
            self._filter_installed = False

    def handle_session_hotkey(self, hid: int) -> None:
        if hid == _HK_ESC:
            self._handle_escape()
        elif self._state != "idle":
            return
        elif hid == _HK_ASK:
            self._open_inline_ask()
        elif hid == _HK_ENTER:
            if self.has_selection():
                self._copy_and_close()
            else:
                self._select_hovered_area()
        elif hid == _HK_TAB:
            if self.has_selection():
                self._activate_keyboard()
                if self.isActiveWindow():
                    self.focusNextPrevChild(True)
            else:
                self._cycle_hover_level(True)
        elif hid == _HK_UNDO:
            self._undo()
        elif hid == _HK_COPY:
            if not self._selection.isNull():
                self._copy_and_close()
        elif hid == _HK_SAVE:
            if not self._selection.isNull():
                self._save_image()

    def start(self) -> None:
        cursor_global = QCursor.pos()
        if self._screen is None or self._screen_rect.contains(cursor_global):
            self._update_hover(cursor_global - self._origin_global)
        self._apply_non_fullscreen_win32_style()
        self.show()
        self._apply_non_fullscreen_win32_style()
        if self._take_focus and (self._screen is None or self._screen_rect.contains(cursor_global)):
            self._activate_keyboard()
            _release_cursor_clip()
        if self._session is None:
            self._arm_session_hotkeys()
            self._detector.start_uia_enrichment(cursor_global - self._virtual_rect.topLeft())

    def _on_detector_enriched(self) -> None:
        if self.isVisible() and self._state == "idle" and self._selection.isNull():
            cursor_global = QCursor.pos()
            if self._screen is None or self._screen_rect.contains(cursor_global):
                self._update_hover(cursor_global - self._origin_global, preserve_level=self._hover_index > 0)

    def _repaint_rects(self, *rects: QRect) -> None:
        """Schedule a minimal dirty-rect repaint covering changed selection/hover regions + badge/handles."""
        dirty = QRect()
        for r in rects:
            if not r.isNull() and r.width() > 0 and r.height() > 0:
                padded = r.adjusted(-16, -34, 140, 16)
                dirty = padded if dirty.isNull() else dirty.united(padded)
        if dirty.isNull():
            self.update()
        else:
            self.update(dirty.intersected(self.rect()))

    def _stop_hover_anim(self) -> None:
        if self._hover_anim is not None:
            self._hover_anim.stop()

    def _set_hover_target(self, target: QRect) -> None:
        if target == self._hover_rect:
            return
        old_disp = self._hover_display_rect.toAlignedRect() if not self._hover_display_rect.isNull() else self._hover_rect
        self._hover_rect = QRect(target)
        self._stop_hover_anim()

        if target.isNull() or target.width() < 2 or target.height() < 2:
            self._hover_display_rect = QRectF()
            self._repaint_rects(old_disp)
            return

        if self._hover_display_rect.isNull() or not self.isVisible() or not animations_enabled():
            self._hover_display_rect = QRectF(target)
            self._repaint_rects(old_disp, target)
            return

        start_rf = QRectF(self._hover_display_rect)
        end_rf = QRectF(target)
        if self._hover_anim is None:
            self._hover_anim = QVariantAnimation(self)
            self._hover_anim.setDuration(145)
            self._hover_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            self._hover_anim.valueChanged.connect(self._on_hover_motion)
        self._hover_anim.blockSignals(True)
        self._hover_anim.setStartValue(start_rf)
        self._hover_anim.setEndValue(end_rf)
        self._hover_anim.blockSignals(False)
        self._hover_anim.start()

    def _on_hover_motion(self, value: QRectF) -> None:
        previous = self._hover_display_rect.toAlignedRect()
        self._hover_display_rect = QRectF(value)
        self._repaint_rects(previous, value.toAlignedRect())

    def clear_hover(self) -> None:
        if not self._hover_rect.isNull() or not self._hover_display_rect.isNull() or self._hover_candidates:
            old_rect = self._hover_display_rect.toAlignedRect() if not self._hover_display_rect.isNull() else self._hover_rect
            self._stop_hover_anim()
            self._hover_candidates = []
            self._hover_index = 0
            self._hover_rect = QRect()
            self._hover_display_rect = QRectF()
            self._repaint_rects(old_rect)

    def clear_selection(self) -> None:
        self._prefetch_timer.stop()
        old_sel = self._selection
        self._selection = QRect()
        self._close_inline_ask(restore_focus=False)
        self._cancel_text_input(restore_focus=False)
        self._state = "idle"
        self._annotations.clear()
        self._current_ann = None
        self._ann_version += 1
        if self._toolbar_widget is not None:
            self._toolbar_widget.clear_active_tool()
            self._toolbar_widget.hide()
            self._toolbar_widget.set_annotation_hint(False)
        if not old_sel.isNull():
            self._repaint_rects(old_sel)

    def _local_candidates_at(self, pos: QPoint) -> list[QRect]:
        raw = self._detector.candidates_at(pos + self._detector_offset)
        if self._detector_offset.isNull() and self._screen is None:
            return raw
        bounds = self.rect()
        out: list[QRect] = []
        for cr in raw:
            lr = cr.translated(-self._detector_offset).intersected(bounds)
            if lr.width() < 24 or lr.height() < 24:
                continue
            if not any(
                abs(lr.left() - e.left()) <= 7
                and abs(lr.top() - e.top()) <= 7
                and abs(lr.right() - e.right()) <= 7
                and abs(lr.bottom() - e.bottom()) <= 7
                for e in out
            ):
                out.append(lr)
        return out

    def _update_hover(self, pos: QPoint, *, preserve_level: bool = False) -> None:
        if not self._selection.isNull():
            return
        if self._session is not None:
            self._session.notify_hover(self)
        cands = self._local_candidates_at(pos)
        if cands != self._hover_candidates:
            self._hover_candidates = cands
            self._hover_index = cands.index(self._hover_rect) if preserve_level and self._hover_rect in cands else 0
        new_rect = QRect(cands[self._hover_index]) if cands else QRect()
        if new_rect != self._hover_rect:
            self._set_hover_target(new_rect)

    def _step_hover_level(self, delta: int) -> None:
        if not self._selection.isNull() or len(self._hover_candidates) <= 1:
            return
        new_idx = max(0, min(len(self._hover_candidates) - 1, self._hover_index + delta))
        if new_idx != self._hover_index:
            self._hover_index = new_idx
            self._set_hover_target(QRect(self._hover_candidates[self._hover_index]))

    def _cycle_hover_level(self, forward: bool) -> None:
        if len(self._hover_candidates) > 1:
            step = 1 if forward else -1
            self._hover_index = (self._hover_index + step) % len(self._hover_candidates)
            self._set_hover_target(QRect(self._hover_candidates[self._hover_index]))

    def _select_hovered_area(self) -> None:
        if self._session is not None:
            self._session.notify_selection_started(self)
        region = self._hover_rect if not self._hover_rect.isNull() else self.rect()
        self._accept_selection(region)

    def _accept_selection(self, region: QRect) -> None:
        self._detector.stop_enrichment()
        self._stop_hover_anim()
        self._selection = QRect(region)
        self._hover_rect = QRect()
        self._hover_display_rect = QRectF()
        self._reposition_toolbar(animate=True)
        self._activate_keyboard()
        self.update()

    def _adjust_selection(self, direction: QPoint, modifiers: Qt.KeyboardModifier) -> None:
        old = self._selection
        step = 1 if modifiers & Qt.KeyboardModifier.ControlModifier else SELECTION_STEP
        delta = direction * step
        updated = QRect(old)
        if modifiers & Qt.KeyboardModifier.ShiftModifier:
            updated.setRight(max(old.left() + 5, min(self.rect().right(), old.right() + delta.x())))
            updated.setBottom(max(old.top() + 5, min(self.rect().bottom(), old.bottom() + delta.y())))
        else:
            updated.translate(delta)
            updated.moveLeft(max(0, min(updated.left(), self.width() - updated.width())))
            updated.moveTop(max(0, min(updated.top(), self.height() - updated.height())))
        if updated != old:
            self._selection = updated
            self._reposition_toolbar()
            self._repaint_rects(old, updated)

    def _has_focus_annotations(self) -> bool:
        return any(a.kind in ("rect", "arrow", "brush", "text") for a in self._annotations)

    def _sync_annotation_hint(self) -> None:
        self._ann_version += 1
        if self._toolbar_widget is not None:
            self._toolbar_widget.set_annotation_hint(self._has_focus_annotations())
        self._schedule_ocr_prefetch()

    def _schedule_ocr_prefetch(self) -> None:
        if self._prefetch_ocr:
            self._prefetch_timer.start()

    def _prefetch_ocr_now(self) -> None:
        if (
            not self._prefetch_ocr
            or not self.isVisible()
            or self._state != "idle"
            or self._text_input is not None
            or self._selection.isNull()
            or self._selection.width() < 6
            or self._selection.height() < 6
        ):
            return
        img = self._render_cropped_image(commit_text=False)
        if img is not None:
            prefetch_local_ocr_image(img)

    def _on_quick_explain(self) -> None:
        self._commit_text_input()
        if self._selection.isNull():
            return
        mode = "annotate" if self._has_focus_annotations() else "explain"
        self._emit_ai(mode, "")

    def _open_inline_ask(self) -> None:
        self._commit_text_input()
        if self._selection.isNull():
            return
        self._disarm_session_hotkeys()
        if self._ask_bar is None:
            self._ask_bar = InlineAskBar()
            self._ask_bar.submitted.connect(self._on_inline_ask_submitted)
            self._ask_bar.cancelled.connect(self._close_inline_ask)
        if not self._ask_open():
            self._ask_bar.prepare(self._has_focus_annotations())
            self._position_toolbar()
            self._position_ask_bar()
            self._ask_bar.show()
            animate_window_pop_in(self._ask_bar, dy=4, duration=145, start_opacity=0.75)
        self._ask_bar.raise_()
        self._ask_bar.activateWindow()
        self._ask_bar.focus_input()

    def _close_inline_ask(self, *, restore_focus: bool = True) -> None:
        if self._ask_open():
            stop_window_motion(self._ask_bar)
            self._ask_bar.hide()
            if restore_focus and self.isVisible():
                self._activate_keyboard()

    def _position_ask_bar(self) -> None:
        self._ask_bar.adjustSize()
        aw = self._ask_bar.width()
        ah = self._ask_bar.height()
        tb = self._toolbar.geometry()

        if self._screen is not None:
            bounds = self.rect()
        else:
            screen = QGuiApplication.screenAt(self._selection.center() + self._origin_global)
            bounds = (
                QRect(
                    screen.geometry().x() - self._origin_global.x(),
                    screen.geometry().y() - self._origin_global.y(),
                    screen.geometry().width(),
                    screen.geometry().height(),
                )
                if screen
                else self.rect()
            )

        x = tb.right() - aw + 1
        y = tb.bottom() + 6
        if y + ah > bounds.bottom() - 6:
            y = tb.top() - ah - 6
        x = max(bounds.left() + 6, min(x, bounds.right() - aw - 6))
        y = max(bounds.top() + 6, min(y, bounds.bottom() - ah - 6))
        global_pt = self._origin_global + QPoint(int(x), int(y))
        self._ask_bar.move(global_pt)

    def _on_inline_ask_submitted(self, prompt: str) -> None:
        self._ask_bar.hide()
        if prompt == "__ANNOTATE__":
            self._emit_ai("annotate", "")
        else:
            self._emit_ai("ask", prompt)

    def _on_tool_selected(self, tool: str) -> None:
        self._commit_text_input()
        self._close_inline_ask()
        self._active_tool = tool
        self._reposition_toolbar()
        if tool:
            self.setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)

    def _on_style_changed(self, color: str, thickness: int) -> None:
        self._color = color
        self._thickness = thickness
        if self._text_input is not None:
            self._apply_text_input_style()

    def _apply_text_input_style(self) -> None:
        if self._text_input is None:
            return
        fs = 13 + self._thickness * 2
        self._text_input.setFont(QFont("Microsoft YaHei UI", fs, QFont.Weight.DemiBold))
        self._text_input.setStyleSheet(
            f"QLineEdit {{ color: {self._color}; background: rgba(20, 22, 28, 175); "
            f"border: 1px dashed rgba(255,255,255,140); border-radius: 4px; padding: 2px 6px; }}"
        )

    def _cancel_text_input(self, *, restore_focus: bool = True) -> None:
        if self._text_input is None:
            return
        self._text_input.close()
        self._text_input.deleteLater()
        self._text_input = None
        if restore_focus and self.isVisible():
            self._activate_keyboard()
        self._repaint_rects(self._selection)

    def _commit_text_input(self) -> None:
        if self._text_input is None:
            return
        txt = self._text_input.text().strip()
        if txt:
            fm = self._text_input.fontMetrics()
            baseline_pt = QPointF(self._text_pos.x() + 6, self._text_pos.y() + fm.ascent() + 3)
            self._annotations.append(
                Annotation(
                    kind="text",
                    color=self._color,
                    width=self._thickness,
                    start=baseline_pt,
                    text=txt,
                )
            )
        self._text_input.close()
        self._text_input.deleteLater()
        self._text_input = None
        if self.isVisible() and not self._ask_open():
            self._activate_keyboard()
        self._sync_annotation_hint()
        self._repaint_rects(self._selection)

    def _undo(self) -> None:
        self._commit_text_input()
        if self._annotations:
            self._annotations.pop()
            self._sync_annotation_hint()
            self.update()

    def _hit_test_edges(self, pos: QPoint) -> str:
        if self._selection.isNull():
            return ""
        r = self._selection
        m = self.HANDLE_MARGIN
        if not r.adjusted(-m, -m, m, m).contains(pos):
            return ""
        edges = ""
        if abs(pos.y() - r.top()) <= m:
            edges += "t"
        elif abs(pos.y() - r.bottom()) <= m:
            edges += "b"
        if abs(pos.x() - r.left()) <= m:
            edges += "l"
        elif abs(pos.x() - r.right()) <= m:
            edges += "r"
        return edges

    def _cursor_for_edges(self, edges: str) -> Qt.CursorShape:
        if edges in ("tl", "br"):
            return Qt.CursorShape.SizeFDiagCursor
        if edges in ("tr", "bl"):
            return Qt.CursorShape.SizeBDiagCursor
        if edges in ("l", "r"):
            return Qt.CursorShape.SizeHorCursor
        if edges in ("t", "b"):
            return Qt.CursorShape.SizeVerCursor
        return Qt.CursorShape.ArrowCursor

    def _position_toolbar(self, *, animate: bool = False) -> None:
        r = self._selection
        if r.width() < 6 or r.height() < 6 or self._state != "idle":
            if self._toolbar_widget is not None:
                self._toolbar_widget.hide()
            return
        bounds = self.rect()
        if self._screen is None:
            screen = QGuiApplication.screenAt(r.center() + self._origin_global)
            if screen:
                bounds = screen.geometry().translated(-self._origin_global)
        self._toolbar.fit_to_width(bounds.width() - 16)
        self._toolbar.set_recordable(self._selection_is_recordable())
        room_below = bounds.bottom() - r.bottom()
        room_above = r.top() - bounds.top()
        above = room_below < self._toolbar.preferred_open_height() + 12 and room_above > room_below
        self._toolbar.set_above_selection(above)
        self._toolbar.layout().activate()
        self._toolbar.adjustSize()
        width, height = self._toolbar.width(), self._toolbar.height()

        x = max(bounds.left() + 8, min(r.right() - width + 10, bounds.right() - width - 7))
        y = r.top() - height - 4 if above else r.bottom() + 4
        y = max(bounds.top() + 6, min(y, bounds.bottom() - height - 5))

        stop_child_motion(self._toolbar)
        was_visible = self._toolbar.isVisible()
        self._toolbar.move(x, y)
        self._toolbar.show()
        if not was_visible:
            self._toolbar.raise_()
            slide = -6 if above else 6
            if animate and bounds.contains(QRect(x, y + slide, width, height)):
                animate_child_slide_in(self._toolbar, dy=slide, duration=150)

    def _reposition_toolbar(self, *, animate: bool = False) -> None:
        self._position_toolbar(animate=animate)
        self._schedule_ocr_prefetch()

    def _source_image(self) -> QImage:
        if self._bg_image.isNull() and not self._bg_pixmap.isNull():
            image = self._bg_pixmap.toImage()
            if image.format() != QImage.Format.Format_RGB32:
                image = image.convertToFormat(QImage.Format.Format_RGB32)
            self._bg_image = image
        return self._bg_image

    def _render_cropped_image(self, commit_text: bool = True) -> QImage | None:
        if commit_text:
            self._commit_text_input()
        r = self._selection.normalized().intersected(self.rect())
        if r.width() < 2 or r.height() < 2:
            return None

        annotations = tuple(self._annotations)
        cached = self._rendered_crop
        if cached is not None and cached[0] == r and cached[1] == annotations:
            return cached[2]
        source = self._source_image()
        dpr = self._dpr
        x0, y0 = round(r.x() * dpr), round(r.y() * dpr)
        x1 = round((r.x() + r.width()) * dpr)
        y1 = round((r.y() + r.height()) * dpr)
        src_rect = QRect(x0, y0, x1 - x0, y1 - y0).intersected(source.rect())
        if src_rect.width() < 2 or src_rect.height() < 2:
            return None
        cropped = source.copy(src_rect)
        cropped.setDevicePixelRatio(dpr)

        if self._annotations:
            p = QPainter(cropped)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            offset = QPointF(r.topLeft())
            for ann in self._annotations:
                _render_annotation(p, ann, source, dpr, offset=offset, clip=r)
            p.end()

        self._rendered_crop = (r, annotations, cropped)
        return cropped

    def contains_global_point(self, point: QPoint) -> bool:
        return self._screen_rect.contains(point)

    def has_selection(self) -> bool:
        return not self._selection.isNull()

    def is_idle(self) -> bool:
        return self._state == "idle" and not self.has_selection()

    def has_keyboard_input(self) -> bool:
        return self._ask_open() or self._text_input is not None

    def suspend(self) -> None:
        self._prefetch_timer.stop()
        self._stop_hover_anim()
        if self._ask_open():
            stop_window_motion(self._ask_bar)
            self._ask_bar.hide()
        self.hide()

    def _finish_hide(self) -> None:
        if self._session is not None:
            self._session.hide_all()
        else:
            self._disarm_session_hotkeys()
            self.suspend()

    def _finish_close(self) -> None:
        if self._session is not None:
            self._session.close_all()
        else:
            self.close()

    def _copy_and_close(self) -> None:
        self._finish_hide()
        img = self._render_cropped_image()
        if img is not None:
            QApplication.clipboard().setImage(img)
            self.copied_done.emit()
        self._finish_close()

    def _save_image(self) -> None:
        img = self._render_cropped_image()
        if img is None:
            return
        default_name = f"SnapHint_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
        default_path = str(Path(self._save_dir) / default_name)
        self._restore_ask_after_save = self._ask_open()
        self._finish_hide()
        path, selected_filter = QFileDialog.getSaveFileName(
            None,
            "保存截图",
            default_path,
            "PNG 图片 (*.png);;JPEG 图片 (*.jpg)",
        )
        if not path:
            self._restore_after_save()
            return
        target = Path(path)
        if target.suffix.lower() not in (".png", ".jpg", ".jpeg"):
            suffix = ".jpg" if selected_filter.startswith("JPEG") else ".png"
            target = target.with_name(target.name + suffix)
            if target.exists() and QMessageBox.question(
                None,
                "替换现有截图？",
                f"“{target.name}”已存在。要用当前截图替换它吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            ) != QMessageBox.StandardButton.Yes:
                self._restore_after_save()
                return
        worker = _SaveImageWorker(target, img)
        worker.completed.connect(self._on_image_saved)
        background_tasks().start(worker)

    def _on_image_saved(self, error: str) -> None:
        if error:
            QMessageBox.warning(
                None, "截图保存失败", f"{error}\n\n可换一个保存位置，或关闭占用文件的程序后重试。"
            )
            self._restore_after_save()
        else:
            self._finish_close()

    def _restore_after_save(self) -> None:
        overlays = self._session.overlays if self._session is not None else [self]
        if self not in overlays:
            return
        for overlay in overlays:
            overlay.show()
        self.raise_()
        if self._restore_ask_after_save and self._ask_bar is not None:
            self._position_ask_bar()
            self._ask_bar.show()
            self._ask_bar.raise_()
            self._ask_bar.activateWindow()
            self._ask_bar.focus_input()
        else:
            self._activate_keyboard()
        self._restore_ask_after_save = False
        if self._session is not None:
            self._session.resume_cursor_guard()

    def _emit_ai(self, mode: str, custom_prompt: str = "") -> None:
        img = self._render_cropped_image()
        if img is None:
            return
        has_focus = self._has_focus_annotations()
        global_rect = QRect(
            self._selection.topLeft() + self._origin_global,
            self._selection.size(),
        )
        self._finish_hide()
        self.ai_requested.emit(img, mode, global_rect, custom_prompt, has_focus)
        self._finish_close()

    def _emit_picked_image(self) -> None:
        img = self._render_cropped_image()
        if img is None:
            return
        self._finish_hide()
        self.image_picked.emit(img)
        self._finish_close()

    def _emit_record(self, fmt: str, with_audio: bool, fps: int, draw_mouse: bool) -> None:
        if not self._selection_is_recordable():
            return
        self._commit_text_input()
        logical_global_rect = QRect(
            self._selection.topLeft() + self._origin_global,
            self._selection.size(),
        )
        screen = self._screen or QGuiApplication.screenAt(logical_global_rect.center())
        local_for_screen = (
            QRect(self._selection)
            if self._screen is not None
            else QRect(
                logical_global_rect.topLeft() - (screen.geometry().topLeft() if screen else QPoint(0, 0)),
                logical_global_rect.size(),
            )
        )
        physical_rect = get_physical_capture_rect(screen, local_for_screen)
        self._finish_hide()
        self.record_requested.emit(logical_global_rect, physical_rect, fmt, with_audio, fps, draw_mouse)
        self._finish_close()

    def _cancel(self) -> None:
        self._finish_hide()
        self._finish_close()

    def closeEvent(self, event) -> None:  # type: ignore[override]
        self._prefetch_timer.stop()
        self._stop_hover_anim()
        self._remove_session_hotkey_filter()
        if self._owns_detector:
            self._detector.stop_enrichment()
        if self._ask_bar is not None:
            self._ask_bar.close()
            self._ask_bar.deleteLater()
        if self._text_input is not None:
            self._text_input.close()
            self._text_input.deleteLater()
            self._text_input = None
        self._rendered_crop = None
        self._ann_layer = None
        self._annotations.clear()
        self._current_ann = None
        self._bg_pixmap = QPixmap()
        self._bg_image = QImage()
        self.closed.emit()
        super().closeEvent(event)

    def leaveEvent(self, event) -> None:  # type: ignore[override]
        if self._state == "idle" and self._selection.isNull():
            self.clear_hover()
        super().leaveEvent(event)

    def _discard_current_drawing(self) -> None:
        self._current_ann = None
        self._state = "idle"
        self._repaint_rects(self._selection)

    def _handle_escape(self) -> None:
        if self._state == "drawing":
            self._discard_current_drawing()
            if self._toolbar_widget is not None:
                self._toolbar.clear_active_tool()
                self._position_toolbar()
        elif self._ask_open():
            self._close_inline_ask()
        elif self._text_input is not None:
            self._cancel_text_input()
        elif self._toolbar_widget is not None and self._toolbar_widget.has_open_options():
            self._toolbar.clear_active_tool()
            self._position_toolbar()
            self.setFocus()
        else:
            self._cancel()

    def focusNextPrevChild(self, forward: bool) -> bool:
        if not self.has_selection():
            self._cycle_hover_level(forward)
            return True
        return super().focusNextPrevChild(forward)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self._text_input is not None:
            if event.key() == Qt.Key.Key_Escape:
                self._cancel_text_input()
                event.accept()
                return
            super().keyPressEvent(event)
            return

        key = event.key()
        modifiers = event.modifiers()
        if key == Qt.Key.Key_Escape:
            self._handle_escape()
        elif self._state != "idle":
            return
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self._pick_image_only:
                if not self.has_selection():
                    self._select_hovered_area()
                if self.has_selection():
                    self._emit_picked_image()
            elif not self.has_selection():
                self._select_hovered_area()
            elif modifiers & Qt.KeyboardModifier.ShiftModifier:
                self._open_inline_ask()
            else:
                focused = self.focusWidget()
                if isinstance(focused, QAbstractButton) and focused.isEnabled():
                    focused.click()
                else:
                    self._copy_and_close()
        elif key in ARROW_STEPS and self.hasFocus() and self.has_selection():
            self._adjust_selection(ARROW_STEPS[key], modifiers)
        elif modifiers & Qt.KeyboardModifier.ControlModifier:
            if key == Qt.Key.Key_Z:
                self._undo()
            elif key == Qt.Key.Key_C and self.has_selection():
                self._copy_and_close()
            elif key == Qt.Key.Key_S and self.has_selection():
                self._save_image()
            else:
                super().keyPressEvent(event)
        else:
            super().keyPressEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if self._state == "idle" and self._selection.isNull() and len(self._hover_candidates) > 1:
            dy = event.angleDelta().y()
            if dy > 0:
                self._step_hover_level(1)
            elif dy < 0:
                self._step_hover_level(-1)
            event.accept()
            return
        super().wheelEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and not self._active_tool
            and self._selection.contains(event.position().toPoint())
        ):
            self._copy_and_close()

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        if event.reason() != QContextMenuEvent.Reason.Mouse:
            super().contextMenuEvent(event)
            return

        # Windows sends this on release. Keep the overlay in place for the full right click.
        event.accept()
        if self._ask_open():
            self._close_inline_ask()
        elif self._text_input is not None:
            self._commit_text_input()
        elif self._active_tool:
            if self._state == "drawing":
                self._discard_current_drawing()
            self._toolbar.clear_active_tool()
        else:
            self._cancel()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.position().toPoint()

        if self._ask_open():
            self._close_inline_ask()

        if self._text_input is not None:
            self._commit_text_input()

        # If a drawing tool is active and click is inside selection, draw!
        if self._active_tool and self._selection.contains(pos):
            if self._active_tool == "text":
                self._disarm_session_hotkeys()
                self._text_pos = QPointF(pos)
                le = _FloatingTextEdit()
                global_pos = self._origin_global + QPoint(pos.x(), pos.y() - 4)
                le.move(global_pos)
                self._text_input = le
                self._apply_text_input_style()
                le.returnPressed.connect(self._commit_text_input)
                le.cancelled.connect(self._cancel_text_input)
                le.show()
                le.raise_()
                le.activateWindow()
                le.setFocus()
                return

            self._state = "drawing"
            pt = QPointF(pos)
            self._current_ann = Annotation(
                kind=self._active_tool,
                color=self._color,
                width=self._thickness,
                start=pt,
                end=pt,
                points=[pt],
                brush_path=QPainterPath(pt) if self._active_tool == "brush" else None,
            )
            pad = max(14, self._thickness * 6)
            self.update(QRect(pos, QSize(1, 1)).adjusted(-pad, -pad, pad, pad).intersected(self._selection))
            return

        # Resize existing selection
        edges = self._hit_test_edges(pos)
        if edges:
            self._state = "resizing"
            self._resize_edges = edges
            self._drag_origin = pos
            self._orig_selection = QRect(self._selection)
            if self._toolbar_widget is not None:
                self._toolbar_widget.hide()
            return

        # Move existing selection
        if not self._selection.isNull() and self._selection.contains(pos):
            self._state = "moving"
            self._drag_origin = pos
            self._orig_selection = QRect(self._selection)
            if self._toolbar_widget is not None:
                self._toolbar_widget.hide()
            return

        # New selection (or click-to-snap hovered window when no selection yet)
        if self._session is not None:
            self._session.notify_selection_started(self)
        self._annotations.clear()
        self._sync_annotation_hint()
        if self._toolbar_widget is not None:
            self._toolbar_widget.clear_active_tool()
            self._toolbar_widget.hide()
        self._drag_origin = pos

        if self._selection.isNull() and not self._hover_rect.isNull():
            self._state = "pending_click"
            self._pressed_hover_rect = QRect(self._hover_rect)
        else:
            self._state = "selecting"
            self._stop_hover_anim()
            self._hover_rect = QRect()
            self._hover_display_rect = QRectF()
            self._selection = QRect(pos, QSize(1, 1))
        self.update()

    def _update_selection_drag(self, pos: QPoint) -> None:
        if self._state == "pending_click":
            if (pos - self._drag_origin).manhattanLength() >= 5:
                self._detector.stop_enrichment()
                self._state = "selecting"
                old_hover = self._hover_display_rect.toAlignedRect() if not self._hover_display_rect.isNull() else self._hover_rect
                self._stop_hover_anim()
                self._hover_rect = QRect()
                self._hover_display_rect = QRectF()
                self._selection = QRect(self._drag_origin, pos).normalized().intersected(self.rect())
                self._repaint_rects(old_hover, self._selection)
        elif self._state == "selecting":
            old_sel = self._selection
            self._selection = QRect(self._drag_origin, pos).normalized().intersected(self.rect())
            self._repaint_rects(old_sel, self._selection)
        elif self._state == "moving":
            old_sel = self._selection
            delta = pos - self._drag_origin
            r = self._orig_selection.translated(delta)
            # Clamp inside overlay
            if r.left() < 0:
                r.moveLeft(0)
            if r.top() < 0:
                r.moveTop(0)
            if r.right() > self.width() - 1:
                r.moveRight(self.width() - 1)
            if r.bottom() > self.height() - 1:
                r.moveBottom(self.height() - 1)
            self._selection = r
            self._repaint_rects(old_sel, self._selection)
        elif self._state == "resizing":
            old_sel = self._selection
            r = QRect(self._orig_selection)
            if "l" in self._resize_edges:
                r.setLeft(max(0, min(pos.x(), r.right() - 8)))
            if "r" in self._resize_edges:
                r.setRight(min(self.width() - 1, max(pos.x(), r.left() + 8)))
            if "t" in self._resize_edges:
                r.setTop(max(0, min(pos.y(), r.bottom() - 8)))
            if "b" in self._resize_edges:
                r.setBottom(min(self.height() - 1, max(pos.y(), r.top() + 8)))
            self._selection = r.normalized()
            self._repaint_rects(old_sel, self._selection)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position().toPoint()
        if self._state in ("pending_click", "selecting", "moving", "resizing"):
            self._update_selection_drag(pos)
        elif self._state == "drawing" and self._current_ann is not None:
            self._update_drawing(self._current_ann, pos)
        else:
            if self._selection.isNull():
                self.setCursor(Qt.CursorShape.CrossCursor)
                self._update_hover(pos)
            elif self._active_tool:
                self.setCursor(Qt.CursorShape.CrossCursor)
            else:
                edges = self._hit_test_edges(pos)
                if edges:
                    self.setCursor(self._cursor_for_edges(edges))
                elif self._selection.contains(pos):
                    self.setCursor(Qt.CursorShape.SizeAllCursor)
                else:
                    self.setCursor(Qt.CursorShape.CrossCursor)

    def _update_drawing(self, ann: Annotation, pos: QPoint) -> None:
        clamped = QPointF(
            max(self._selection.left(), min(pos.x(), self._selection.right())),
            max(self._selection.top(), min(pos.y(), self._selection.bottom())),
        )
        previous = ann.end
        if ann.kind in ("brush", "mosaic"):
            last = ann.points[-1]
            if abs(clamped.x() - last.x()) + abs(clamped.y() - last.y()) < 2.0:
                return
            ann.points.append(clamped)
            if ann.brush_path is not None:
                ann.brush_path.lineTo(clamped)
            dirty = QRectF(last, clamped).normalized()
            pad = max(14, ann.width * 6)
        else:
            if previous == clamped:
                return
            left = min(ann.start.x(), previous.x(), clamped.x())
            top = min(ann.start.y(), previous.y(), clamped.y())
            right = max(ann.start.x(), previous.x(), clamped.x())
            bottom = max(ann.start.y(), previous.y(), clamped.y())
            dirty = QRectF(QPointF(left, top), QPointF(right, bottom))
            pad = max(14, ann.width * 5)
        ann.end = clamped
        dirty = dirty.adjusted(-pad, -pad, pad, pad).toAlignedRect()
        self.update(dirty.intersected(self._selection))

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        if self._state in ("pending_click", "selecting", "moving", "resizing"):
            self._update_selection_drag(event.position().toPoint())
        if self._state == "pending_click":
            self._state = "idle"
            if self._pressed_hover_rect.width() >= 6 and self._pressed_hover_rect.height() >= 6:
                if self._pick_image_only:
                    self._selection = QRect(self._pressed_hover_rect)
                    self._emit_picked_image()
                else:
                    self._accept_selection(self._pressed_hover_rect)
            else:
                self.update()
        elif self._state in ("selecting", "moving", "resizing"):
            new_selection = self._state == "selecting"
            self._state = "idle"
            if self._selection.width() >= 6 and self._selection.height() >= 6:
                if self._pick_image_only:
                    self._emit_picked_image()
                else:
                    self._reposition_toolbar(animate=new_selection)
                    self._activate_keyboard()
                    self._repaint_rects(self._selection)
            else:
                old_sel = self._selection
                self._selection = QRect()
                if self._toolbar_widget is not None:
                    self._toolbar_widget.hide()
                self._arm_session_hotkeys()
                self._update_hover(event.position().toPoint())
                self._repaint_rects(old_sel, self._hover_rect)
        elif self._state == "drawing":
            ann = self._current_ann
            if ann is not None:
                # The platform can coalesce the final move into the release event.
                self._update_drawing(ann, event.position().toPoint())
                if ann.kind == "mosaic" or (
                    ann.kind == "brush" and len(ann.points) > 1
                    or ann.kind == "arrow" and ann.start != ann.end
                    or ann.kind == "rect" and ann.start.x() != ann.end.x() and ann.start.y() != ann.end.y()
                ):
                    self._annotations.append(ann)
                    self._sync_annotation_hint()
            self._discard_current_drawing()

    def _selection_pixel_size(self, r: QRect) -> tuple[int, int]:
        pw = round((r.right() + 1) * self._dpr) - round(r.left() * self._dpr)
        ph = round((r.bottom() + 1) * self._dpr) - round(r.top() * self._dpr)
        return pw, ph

    def _selection_is_recordable(self) -> bool:
        return self.has_selection() and min(self._selection_pixel_size(self._selection)) >= MIN_RECORD_PIXELS

    def _draw_size_badge(self, p: QPainter, r: QRect) -> None:
        pw, ph = self._selection_pixel_size(r)
        label = f"{pw} × {ph}"
        p.setFont(QFont("Segoe UI", 9, QFont.Weight.DemiBold))
        fm = p.fontMetrics()
        bw = fm.horizontalAdvance(label) + 16
        bh = fm.height() + 6
        bx = max(6, min(r.left(), self.width() - bw - 6))
        by = r.top() - bh - 6
        if by < 6:
            by = r.top() + 6
        pill = QRectF(bx, by, bw, bh)
        rad = bh * 0.5
        p.setPen(QPen(QColor(255, 255, 255, 38), 1.0))
        p.setBrush(QColor(28, 28, 30, 214))
        p.drawRoundedRect(pill, rad, rad)
        p.setPen(QColor("#F5F5F7"))
        p.drawText(pill, Qt.AlignmentFlag.AlignCenter, label)

    def _get_ann_layer(self, r: QRect) -> QPixmap:
        key = (self._ann_version, r.x(), r.y(), r.width(), r.height())
        if self._ann_layer is None or self._ann_layer_key != key:
            pm = QPixmap(
                max(1, int(round(r.width() * self._dpr))),
                max(1, int(round(r.height() * self._dpr))),
            )
            pm.setDevicePixelRatio(self._dpr)
            pm.fill(Qt.GlobalColor.transparent)
            lp = QPainter(pm)
            lp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            off = QPointF(r.topLeft())
            for ann in self._annotations:
                source = self._source_image() if ann.kind == "mosaic" else self._bg_image
                _render_annotation(lp, ann, source, self._dpr, offset=off, clip=r)
            lp.end()
            self._ann_layer = pm
            self._ann_layer_key = key
        return self._ann_layer

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        dirty = event.rect()
        p.setClipRect(dirty)

        selecting = self._selection.width() >= 2 and self._selection.height() >= 2
        hover = self._hover_display_rect if not self._hover_display_rect.isNull() else QRectF(self._hover_rect)
        clear_rect = self._selection if selecting else hover.toAlignedRect()
        p.drawPixmap(0, 0, self._bg_pixmap)
        if clear_rect.width() >= 2 and clear_rect.height() >= 2:
            p.save()
            p.setClipRegion(QRegion(dirty).subtracted(QRegion(clear_rect)))
            p.fillRect(dirty, QColor(0, 0, 0, 118))
            p.restore()
        else:
            p.fillRect(dirty, QColor(0, 0, 0, 118))

        if not selecting:
            hrf = hover
            hr = clear_rect
            if hr.width() >= 2 and hr.height() >= 2:
                p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                p.setBrush(Qt.BrushStyle.NoBrush)
                # Apple soft outer glow + crisp Apple Blue focus border
                p.setPen(QPen(QColor(0, 122, 255, 68), 4.6))
                p.drawRoundedRect(hrf.adjusted(1.0, 1.0, -1.0, -1.0), 3.0, 3.0)
                p.setPen(QPen(QColor(0, 122, 255, 238), 2.0))
                p.drawRoundedRect(hrf.adjusted(1.0, 1.0, -1.0, -1.0), 2.0, 2.0)
                self._draw_size_badge(p, hr)
            p.end()
            return

        r = self._selection

        # 2. Paint only the annotations intersecting the dirty selection area
        bright_clip = r.intersected(dirty)
        if not bright_clip.isEmpty():
            p.save()
            p.setClipRect(bright_clip)
            if self._annotations:
                p.drawPixmap(r.topLeft(), self._get_ann_layer(r))
            if self._current_ann is not None:
                p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                ann = self._current_ann
                source = self._source_image() if ann.kind == "mosaic" else self._bg_image
                _render_annotation(p, ann, source, self._dpr, clip=bright_clip)
            p.restore()

        # 3. Refined Apple-style selection frame (subtle white inner hairline + Apple Blue / Indigo outer frame)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        border_color = QColor("#007AFF") if not self._active_tool else QColor("#5856D6")
        rf = QRectF(r)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 195), 2.4))
        p.drawRect(rf)
        p.setPen(QPen(border_color, 1.6))
        p.drawRect(rf)

        if not self._active_tool:
            hs = 4.0
            pts = [
                r.topLeft(),
                r.topRight(),
                r.bottomLeft(),
                r.bottomRight(),
                QPoint(r.center().x(), r.top()),
                QPoint(r.center().x(), r.bottom()),
                QPoint(r.left(), r.center().y()),
                QPoint(r.right(), r.center().y()),
            ]
            for pt in pts:
                pf = QPointF(pt)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(15, 23, 42, 48))
                p.drawEllipse(pf + QPointF(0.0, 1.0), hs + 0.6, hs + 0.6)
                p.setPen(QPen(border_color, 1.5))
                p.setBrush(QColor("#FFFFFF"))
                p.drawEllipse(pf, hs, hs)

        # 4. Tiny minimal W x H badge
        self._draw_size_badge(p, r)

        p.end()


class CaptureSession(QObject):
    """Coordinates one native-DPI CaptureOverlay per monitor so mixed-DPI multi-screen setups stay pixel-exact."""

    ai_requested = Signal(QImage, str, QRect, str, bool)
    record_requested = Signal(QRect, QRect, str, bool, int, bool)
    image_picked = Signal(QImage)
    copied_done = Signal()
    closed = Signal()

    def __init__(
        self, save_dir: str, prefetch_ocr: bool = False, parent: QObject | None = None,
        *,
        take_prepared_toolbar: Callable[[], FloatingToolbar | None] | None = None,
        pick_image_only: bool = False,
    ) -> None:
        super().__init__(parent)
        self._save_dir = save_dir
        self._prefetch_ocr = prefetch_ocr and not pick_image_only
        self._pick_image_only = pick_image_only
        self._screens = QGuiApplication.screens()
        vrect = QRect()
        for s in self._screens:
            vrect = vrect.united(s.geometry())
        self._virtual_rect = vrect

        # Snapshot all visible windows ONCE before any overlay appears
        self._detector = WindowRectDetector(self._screens, vrect)
        # Detect game cursor lock / fullscreen BEFORE stealing focus (screens are grabbed first!)
        self._take_focus = _detect_game_or_cursor_lock()
        self._unclip_timer: QTimer | None = None
        self._overlays: list[CaptureOverlay] = []
        self._closed_emitted = False
        self._enrichment_pending = QTimer(self)
        self._enrichment_pending.setSingleShot(True)
        self._enrichment_pending.timeout.connect(self._start_enrichment)

        for s in self._screens:
            ov = CaptureOverlay(
                save_dir=save_dir,
                prefetch_ocr=prefetch_ocr,
                screen=s,
                detector=self._detector,
                virtual_rect=vrect,
                session=self,
                take_focus=self._take_focus,
                take_prepared_toolbar=take_prepared_toolbar,
                pick_image_only=pick_image_only,
            )
            ov.ai_requested.connect(self.ai_requested)
            ov.record_requested.connect(self.record_requested)
            ov.image_picked.connect(self.image_picked)
            ov.copied_done.connect(self.copied_done)
            self._overlays.append(ov)

        self._session_hotkeys = SessionHotkeyFilter(self)
        self._session_hotkeys.activated.connect(self._on_session_hotkey)
        self._filter_installed = False

    @property
    def overlays(self) -> list[CaptureOverlay]:
        return list(self._overlays)

    def start(self) -> None:
        _release_cursor_clip()
        for ov in self._overlays:
            ov.start()
        if self._take_focus:
            # Ensure the overlay under the cursor holds foreground focus so 3D/FPS games stop re-centering the mouse
            cpos = QCursor.pos()
            active_ov = next((ov for ov in self._overlays if ov.contains_global_point(cpos)), None)
            if active_ov is None and self._overlays:
                active_ov = self._overlays[0]
            if active_ov is not None:
                active_ov._activate_keyboard()
            _release_cursor_clip()
            # Keep cursor unclipped if the game finishes one last frame during focus transition
            self._unclip_timer = QTimer(self)
            self._unclip_timer.setInterval(120)
            self._unclip_timer.timeout.connect(self._guard_cursor_unclip)
            self._unclip_timer.start()
            QTimer.singleShot(35, self, self._guard_cursor_unclip)
        self.arm_hotkeys()
        self._enrichment_pending.start(35)

    def _start_enrichment(self) -> None:
        if all(ov.is_idle() for ov in self._overlays):
            self._detector.start_uia_enrichment(QCursor.pos() - self._virtual_rect.topLeft())

    def resume_cursor_guard(self) -> None:
        if self._unclip_timer is not None:
            self._unclip_timer.start()

    def _guard_cursor_unclip(self) -> None:
        if not self._closed_emitted and any(ov.isVisible() for ov in self._overlays) and _is_cursor_confined():
            _release_cursor_clip()

    def arm_hotkeys(self) -> None:
        if any(ov.isActiveWindow() and ov.has_selection() for ov in self._overlays):
            self.disarm_hotkeys()
            return
        app = QApplication.instance()
        if app is not None and not self._filter_installed:
            app.installNativeEventFilter(self._session_hotkeys)
            self._filter_installed = True
        self._session_hotkeys.register_bindings(_SESSION_HOTKEYS)

    def disarm_hotkeys(self) -> None:
        self._session_hotkeys.unregister_all()

    def _remove_hotkey_filter(self) -> None:
        self._session_hotkeys.unregister_all()
        app = QApplication.instance()
        if app is not None and self._filter_installed:
            app.removeNativeEventFilter(self._session_hotkeys)
            self._filter_installed = False

    def notify_hover(self, owner: CaptureOverlay) -> None:
        for ov in self._overlays:
            if ov is not owner:
                ov.clear_hover()

    def notify_selection_started(self, owner: CaptureOverlay) -> None:
        for ov in self._overlays:
            if ov is not owner:
                ov.clear_hover()
                ov.clear_selection()

    def _target_overlay_for_hotkey(self, hid: int) -> CaptureOverlay | None:
        for ov in self._overlays:
            if ov.has_keyboard_input():
                return ov
        for ov in self._overlays:
            if ov.has_selection():
                return ov
        cpos = QCursor.pos()
        for ov in self._overlays:
            if ov.contains_global_point(cpos):
                return ov
        return self._overlays[0] if self._overlays else None

    def _on_session_hotkey(self, hid: int) -> None:
        target = self._target_overlay_for_hotkey(hid)
        if target is not None:
            target.handle_session_hotkey(hid)

    def hide_all(self) -> None:
        self._enrichment_pending.stop()
        if self._unclip_timer is not None:
            self._unclip_timer.stop()
        self.disarm_hotkeys()
        self._detector.stop_enrichment()
        for ov in self._overlays:
            ov.suspend()

    def close_all(self) -> None:
        if self._closed_emitted:
            return
        self._closed_emitted = True
        self._enrichment_pending.stop()
        if self._unclip_timer is not None:
            self._unclip_timer.stop()
            self._unclip_timer = None
        self._remove_hotkey_filter()
        self._detector.stop_enrichment()
        overlays = list(self._overlays)
        self._overlays.clear()
        for ov in overlays:
            ov.close()
        self.closed.emit()
