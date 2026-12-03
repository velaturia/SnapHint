from __future__ import annotations

import ctypes
import math
from functools import lru_cache
from typing import Callable

from PySide6.QtCore import (
    Property,
    QAbstractAnimation,
    QEasingCurve,
    QParallelAnimationGroup,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractButton,
    QFrame,
    QHBoxLayout,
    QPushButton,
    QWidget,
)

# ── Shared Apple Light Visual Tokens & Reusable Menu QSS ─────────────────────

APPLE_BLUE = "#007AFF"
APPLE_BLUE_HOVER = "#0066D6"
APPLE_RED = "#FF3B30"
APPLE_GREEN = "#34C759"
APPLE_AMBER = "#FF9F0A"

APPLE_MENU_QSS = """
QMenu {
    background-color: rgba(255, 255, 255, 248);
    color: #1D1D1F;
    border: 1px solid rgba(15, 23, 42, 24);
    border-radius: 12px;
    padding: 5px;
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 12px;
}
QMenu::item {
    padding: 6px 16px;
    border-radius: 7px;
    margin: 1px 0px;
}
QMenu::item:selected {
    background-color: #175EB8;
    color: #FFFFFF;
}
QMenu::separator {
    height: 1px;
    background: rgba(15, 23, 42, 16);
    margin: 4px 10px;
}
"""


@lru_cache(maxsize=1)
def close_button_icon() -> QIcon:
    canvas = QPixmap(32, 32)
    canvas.setDevicePixelRatio(2.0)
    canvas.fill(Qt.GlobalColor.transparent)
    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QPen(QColor("#626C7C"), 1.65, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    painter.drawLine(QPointF(4.5, 4.5), QPointF(11.5, 11.5))
    painter.drawLine(QPointF(11.5, 4.5), QPointF(4.5, 11.5))
    painter.end()
    return QIcon(canvas)


class FloatingSurface(QWidget):
    """Paint window chrome separately from the frequently changing card contents."""

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        card = self._card
        bounds = QRectF(card.geometry())
        radius = 18.0
        if bounds.adjusted(radius, radius, -radius, -radius).contains(QRectF(event.rect())):
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        shell = QPainterPath()
        shell.addRect(QRectF(self.rect()))
        shell.addRoundedRect(bounds, radius, radius)
        painter.setClipPath(shell)
        painter.setPen(Qt.PenStyle.NoPen)
        for spread, alpha in ((10, 3), (8, 4), (6, 6), (4, 9), (2, 13), (0, 17)):
            shadow = bounds.adjusted(-spread, -spread, spread, spread).translated(0, 4)
            painter.setBrush(QColor(22, 31, 47, alpha))
            painter.drawRoundedRect(shadow, radius + spread, radius + spread)
        painter.end()


# ── Windows 11 DWM Native Rounded Chrome (for standard titled dialogs) ───────

def apply_win11_light_chrome(widget: QWidget, caption_hex: str = "#F5F5F7") -> None:
    """Apply subtle Win11 rounded corners and matching light titlebar on titled dialogs."""
    try:
        hwnd = int(widget.winId())
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20 -> 0 (light)
        dark_val = ctypes.c_int(0)
        dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark_val), ctypes.sizeof(dark_val))
        # DWMWA_WINDOW_CORNER_PREFERENCE = 33 -> DWMWCP_ROUND (2)
        corner_pref = ctypes.c_int(2)
        dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(corner_pref), ctypes.sizeof(corner_pref))
        # DWMWA_CAPTION_COLOR = 35 -> COLORREF (0x00BBGGRR)
        c = QColor(caption_hex)
        colorref = ctypes.c_uint32((c.blue() << 16) | (c.green() << 8) | c.red())
        dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(colorref), ctypes.sizeof(colorref))
    except Exception:
        pass


# ── Window Entrance / Exit Micro-Animations ──────────────────────────────────

def animations_enabled() -> bool:
    # Windows Settings → Accessibility → Visual effects → Animation effects.
    enabled = ctypes.c_int(1)
    try:
        ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(enabled), 0)
    except (AttributeError, OSError):
        pass
    return bool(enabled.value)


def stop_window_motion(widget: QWidget) -> None:
    """Stop any running pop-in / fade-out animation attached to widget."""
    anim = getattr(widget, "_apple_win_anim", None)
    if anim is not None:
        setattr(widget, "_apple_win_anim", None)
        try:
            if anim.state() == QAbstractAnimation.State.Running:
                anim.stop()
            anim.deleteLater()
        except RuntimeError:
            pass


def animate_window_pop_in(
    widget: QWidget,
    *,
    dy: int = 10,
    duration: int = 220,
    start_opacity: float = 0.0,
    end_opacity: float = 1.0,
    use_spring: bool = False,
    target_pos: QPoint | None = None,
) -> None:
    """
    Apple-style subtle rise + fade entrance for floating windows and cards.
    Uses top-level windowOpacity + pos so child QGraphicsDropShadowEffect is never disturbed.
    """
    stop_window_motion(widget)
    final_pos = QPoint(target_pos) if target_pos is not None else QPoint(widget.pos())
    if not animations_enabled():
        widget.move(final_pos)
        widget.setWindowOpacity(end_opacity)
        return
    start_pos = QPoint(final_pos.x(), final_pos.y() + dy)

    widget.setWindowOpacity(start_opacity)
    if dy != 0:
        widget.move(start_pos)

    group = QParallelAnimationGroup(widget)

    op_anim = QPropertyAnimation(widget, b"windowOpacity", group)
    op_anim.setDuration(max(80, int(duration * 0.85)))
    op_anim.setStartValue(start_opacity)
    op_anim.setEndValue(end_opacity)
    op_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
    group.addAnimation(op_anim)

    if dy != 0:
        pos_anim = QPropertyAnimation(widget, b"pos", group)
        pos_anim.setDuration(duration)
        pos_anim.setStartValue(start_pos)
        pos_anim.setEndValue(final_pos)
        if use_spring:
            curve = QEasingCurve(QEasingCurve.Type.OutBack)
            curve.setOvershoot(0.85)
            pos_anim.setEasingCurve(curve)
        else:
            pos_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        group.addAnimation(pos_anim)

    def _cleanup() -> None:
        try:
            widget.setWindowOpacity(end_opacity)
            if getattr(widget, "_apple_win_anim", None) is group:
                setattr(widget, "_apple_win_anim", None)
            group.deleteLater()
        except RuntimeError:
            pass

    group.finished.connect(_cleanup)
    setattr(widget, "_apple_win_anim", group)
    group.start()


def animate_window_fade_out(
    widget: QWidget,
    *,
    dy: int = 6,
    duration: int = 135,
    on_done: Callable[[], None] | None = None,
) -> None:
    """Apple-style quick soft fade-out for floating bars and popovers."""
    stop_window_motion(widget)
    if not widget.isVisible():
        if on_done:
            on_done()
        return
    if not animations_enabled():
        widget.hide()
        widget.setWindowOpacity(1.0)
        if on_done:
            on_done()
        return

    cur_pos = QPoint(widget.pos())
    end_pos = QPoint(cur_pos.x(), cur_pos.y() + dy)
    cur_op = float(widget.windowOpacity())

    group = QParallelAnimationGroup(widget)

    op_anim = QPropertyAnimation(widget, b"windowOpacity", group)
    op_anim.setDuration(duration)
    op_anim.setStartValue(cur_op)
    op_anim.setEndValue(0.0)
    op_anim.setEasingCurve(QEasingCurve.Type.InOutCubic)
    group.addAnimation(op_anim)

    if dy != 0:
        pos_anim = QPropertyAnimation(widget, b"pos", group)
        pos_anim.setDuration(duration)
        pos_anim.setStartValue(cur_pos)
        pos_anim.setEndValue(end_pos)
        pos_anim.setEasingCurve(QEasingCurve.Type.InCubic)
        group.addAnimation(pos_anim)

    def _finish() -> None:
        try:
            if getattr(widget, "_apple_win_anim", None) is group:
                setattr(widget, "_apple_win_anim", None)
            widget.hide()
            widget.setWindowOpacity(1.0)
            widget.move(cur_pos)
            group.deleteLater()
        except RuntimeError:
            pass
        if on_done:
            on_done()

    group.finished.connect(_finish)
    setattr(widget, "_apple_win_anim", group)
    group.start()


def stop_child_motion(widget: QWidget) -> None:
    old = getattr(widget, "_apple_child_anim", None)
    if old is not None:
        setattr(widget, "_apple_child_anim", None)
        old.stop()
        old.deleteLater()


def animate_child_slide_in(widget: QWidget, *, dy: int = 8, duration: int = 190) -> None:
    """Give a manually positioned child a short entrance."""
    stop_child_motion(widget)
    if not animations_enabled():
        return
    final_pos = QPoint(widget.pos())
    start_pos = QPoint(final_pos.x(), final_pos.y() + dy)
    widget.move(start_pos)

    anim = QPropertyAnimation(widget, b"pos", widget)
    anim.setDuration(duration)
    anim.setStartValue(start_pos)
    anim.setEndValue(final_pos)
    curve = QEasingCurve(QEasingCurve.Type.OutCubic)
    anim.setEasingCurve(curve)

    def _done() -> None:
        try:
            if getattr(widget, "_apple_child_anim", None) is anim:
                setattr(widget, "_apple_child_anim", None)
            anim.deleteLater()
        except RuntimeError:
            pass

    anim.finished.connect(_done)
    setattr(widget, "_apple_child_anim", anim)
    anim.start()


# ── Smooth Collapsible Panel (for Edit Panel / Expandable Sub-Bars) ──────────

def set_panel_expanded(panel: QWidget, expand: bool) -> None:
    _stop_panel_motion(panel)
    panel.setVisible(expand)
    panel.setMaximumHeight(16777215)


def _stop_panel_motion(panel: QWidget) -> None:
    old = getattr(panel, "_apple_collapse_anim", None)
    if old is not None:
        setattr(panel, "_apple_collapse_anim", None)
        old.stop()
        old.deleteLater()


def animate_collapsible_panel(
    panel: QWidget,
    expand: bool,
    *,
    duration: int = 200,
    on_step: Callable[[], None] | None = None,
) -> None:
    """Animate from the current height so a new click can reverse the motion."""
    _stop_panel_motion(panel)
    if not animations_enabled():
        set_panel_expanded(panel, expand)
        if on_step:
            on_step()
        return

    if expand:
        start_h = panel.height() if panel.isVisible() else 0
        panel.setMaximumHeight(16777215)
        panel.show()
        if panel.layout() is not None:
            panel.layout().activate()
        target_h = max(1, panel.sizeHint().height())
        start_h = min(max(0, start_h), target_h)
        panel.setMaximumHeight(start_h)
        end_h = target_h
    else:
        if panel.isHidden():
            return
        start_h = max(1, panel.height())
        panel.setMaximumHeight(start_h)
        end_h = 0

    anim = QVariantAnimation(panel)
    anim.setDuration(duration)
    anim.setStartValue(int(start_h))
    anim.setEndValue(int(end_h))
    anim.setEasingCurve(QEasingCurve.Type.OutCubic if expand else QEasingCurve.Type.InOutCubic)

    def _on_val(val) -> None:
        try:
            panel.setMaximumHeight(max(0, int(val)))
            if on_step:
                on_step()
        except RuntimeError:
            pass

    def _on_fin() -> None:
        try:
            if getattr(panel, "_apple_collapse_anim", None) is anim:
                setattr(panel, "_apple_collapse_anim", None)
            if expand:
                panel.setMaximumHeight(16777215)
            else:
                panel.hide()
                panel.setMaximumHeight(16777215)
            anim.deleteLater()
            if on_step:
                on_step()
        except RuntimeError:
            pass

    anim.valueChanged.connect(_on_val)
    anim.finished.connect(_on_fin)
    setattr(panel, "_apple_collapse_anim", anim)
    anim.start()


# ── Apple macOS/iOS Sliding Segmented Control ────────────────────────────────

class AppleSegmentedControl(QFrame):
    """
    True Apple-style segmented control with a smooth spring-sliding elevated white thumb pill.
    Drop-in replacement for button-row segmented tracks.
    """

    current_changed = Signal(int, object)  # (index, value)

    def __init__(
        self,
        items: list[tuple[str, object, str]],  # [(label, value, tooltip), ...]
        *,
        initial_index: int = 0,
        height: int = 30,
        font_size: float = 11.5,
        h_padding: int = 11,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._items: list[tuple[str, object, str]] = list(items)
        self._index = max(0, min(len(self._items) - 1, initial_index)) if self._items else 0
        self._hover_idx = -1
        self._height = height
        self._font_size = font_size
        self._h_padding = h_padding
        self._pad = 2.5
        self._thumb_x = 0.0
        self._thumb_w = 0.0
        self._thumb_ready = False
        if self._items:
            self.setAccessibleDescription(self._items[self._index][0])
        self._anim: QParallelAnimationGroup | None = None

        self.setFixedHeight(height)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._recalc_segments()

    def _make_font(self, bold: bool = False) -> QFont:
        f = QFont("Segoe UI")
        f.setFamilies(["Segoe UI", "Microsoft YaHei UI"])
        f.setPixelSize(int(round(self._font_size)))
        f.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Medium)
        return f

    def _recalc_segments(self) -> None:
        fm = QFontMetrics(self._make_font(bold=True))
        widths: list[int] = []
        for label, _val, _tip in self._items:
            widths.append(max(34, fm.horizontalAdvance(label) + self._h_padding * 2))
        if self._anim is not None:
            self._anim.stop()
            self._anim.deleteLater()
            self._anim = None
        self._seg_widths = widths
        total_w = int(sum(widths) + self._pad * 2 + 2)
        self.setFixedWidth(max(60, total_w))
        self._snap_thumb()
        self.update()

    def _segment_rect(self, idx: int) -> QRectF:
        x = self._pad + 1.0
        for i in range(idx):
            x += self._seg_widths[i]
        w = float(self._seg_widths[idx]) if 0 <= idx < len(self._seg_widths) else 36.0
        return QRectF(x, self._pad, w, self.height() - self._pad * 2)

    def _snap_thumb(self) -> None:
        if not self._items:
            return
        r = self._segment_rect(self._index)
        self._thumb_x = r.left()
        self._thumb_w = r.width()
        self._thumb_ready = True

    def _get_thumb_x(self) -> float:
        return self._thumb_x

    def _set_thumb_x(self, v: float) -> None:
        self._thumb_x = float(v)
        self.update()

    thumbX = Property(float, _get_thumb_x, _set_thumb_x)

    def _get_thumb_w(self) -> float:
        return self._thumb_w

    def _set_thumb_w(self, v: float) -> None:
        self._thumb_w = float(v)
        self.update()

    thumbW = Property(float, _get_thumb_w, _set_thumb_w)

    @property
    def current_index(self) -> int:
        return self._index

    @property
    def current_value(self) -> object:
        return self._items[self._index][1] if self._items else None

    def set_item_text(self, idx: int, label: str, tooltip: str | None = None) -> None:
        if not (0 <= idx < len(self._items)):
            return
        _old_lbl, val, old_tip = self._items[idx]
        self._items[idx] = (label, val, old_tip if tooltip is None else tooltip)
        self._recalc_segments()

    def set_current_index(self, idx: int, *, animate: bool = True, emit: bool = False) -> None:
        if not self._items:
            return
        idx = max(0, min(len(self._items) - 1, idx))
        changed = idx != self._index
        self._index = idx
        self.setAccessibleDescription(self._items[idx][0])
        target = self._segment_rect(idx)

        if self._anim is not None:
            old_anim = self._anim
            self._anim = None
            try:
                if old_anim.state() == QAbstractAnimation.State.Running:
                    old_anim.stop()
                old_anim.deleteLater()
            except RuntimeError:
                pass

        if animate and changed and self.isVisible() and self._thumb_ready and animations_enabled():
            group = QParallelAnimationGroup(self)
            ax = QPropertyAnimation(self, b"thumbX", group)
            ax.setDuration(165)
            ax.setStartValue(self._thumb_x)
            ax.setEndValue(target.left())
            ax.setEasingCurve(QEasingCurve.Type.OutCubic)

            aw = QPropertyAnimation(self, b"thumbW", group)
            aw.setDuration(165)
            aw.setStartValue(self._thumb_w)
            aw.setEndValue(target.width())
            aw.setEasingCurve(QEasingCurve.Type.OutCubic)

            group.addAnimation(ax)
            group.addAnimation(aw)
            self._anim = group
            group.start()
        else:
            self._thumb_x = target.left()
            self._thumb_w = target.width()
            self._thumb_ready = True
            self.update()

        if emit and changed:
            self.current_changed.emit(self._index, self._items[self._index][1])

    def set_current_value(self, value: object, *, animate: bool = True, emit: bool = False) -> None:
        for i, (_lbl, val, _tip) in enumerate(self._items):
            if val == value or (
                isinstance(val, float) and isinstance(value, (int, float)) and abs(val - float(value)) < 0.01
            ):
                self.set_current_index(i, animate=animate, emit=emit)
                return

    def _hit_index(self, pos: QPointF) -> int:
        for i in range(len(self._items)):
            if self._segment_rect(i).contains(pos):
                return i
        return -1

    def mouseMoveEvent(self, event) -> None:  # type: ignore[override]
        idx = self._hit_index(event.position())
        if idx != self._hover_idx:
            self._hover_idx = idx
            if 0 <= idx < len(self._items):
                self.setToolTip(self._items[idx][2])
            else:
                self.setToolTip("")
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # type: ignore[override]
        if self._hover_idx != -1:
            self._hover_idx = -1
            self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        if event.button() == Qt.MouseButton.LeftButton and self.isEnabled():
            idx = self._hit_index(event.position())
            if idx >= 0:
                if idx != self._index:
                    self.set_current_index(idx, animate=True, emit=True)
                event.accept()
                return
        super().mousePressEvent(event)

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        self.update()

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if key == Qt.Key.Key_Left:
            target = self._index - 1
        elif key == Qt.Key.Key_Right:
            target = self._index + 1
        elif key == Qt.Key.Key_Home:
            target = 0
        elif key == Qt.Key.Key_End:
            target = len(self._items) - 1
        else:
            super().keyPressEvent(event)
            return
        self.set_current_index(target, emit=True)
        event.accept()

    def paintEvent(self, _event) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = min(9.0, rect.height() * 0.34)

        # Recessed Apple translucent track
        p.setPen(QPen(QColor(15, 23, 42, 14), 1.0))
        p.setBrush(QColor(118, 118, 128, 28 if self.isEnabled() else 16))
        p.drawRoundedRect(rect, radius, radius)

        # Subtle hover pill behind non-selected hovered segment
        if self.isEnabled() and 0 <= self._hover_idx < len(self._items) and self._hover_idx != self._index:
            hr = self._segment_rect(self._hover_idx)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 255, 255, 95))
            p.drawRoundedRect(hr, max(5.0, radius - 2.0), max(5.0, radius - 2.0))

        # Elevated sliding white thumb with soft Apple shadow
        if self._items and self._thumb_w > 1.0:
            tr = QRectF(self._thumb_x, self._pad, self._thumb_w, self.height() - self._pad * 2)
            tr_rad = max(5.5, radius - 2.0)

            # Soft drop shadow under thumb
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(15, 23, 42, 18))
            p.drawRoundedRect(tr.translated(0.0, 1.2), tr_rad, tr_rad)
            p.setBrush(QColor(15, 23, 42, 10))
            p.drawRoundedRect(tr.adjusted(-0.5, 0.5, 0.5, 1.8), tr_rad + 0.5, tr_rad + 0.5)

            # Pure white ceramic thumb + hairline border
            p.setBrush(QColor(255, 255, 255, 255 if self.isEnabled() else 210))
            p.setPen(QPen(QColor(15, 23, 42, 18), 0.9))
            p.drawRoundedRect(tr.adjusted(0.4, 0.4, -0.4, -0.4), tr_rad, tr_rad)

        # Labels
        for i, (label, _val, _tip) in enumerate(self._items):
            sr = self._segment_rect(i)
            active = i == self._index
            p.setFont(self._make_font(bold=active))
            if not self.isEnabled():
                col = QColor("#AEAEB2")
            elif active:
                col = QColor("#1D1D1F")
            elif i == self._hover_idx:
                col = QColor("#1D1D1F")
            else:
                col = QColor("#6E6E73")
            p.setPen(col)
            p.drawText(sr, Qt.AlignmentFlag.AlignCenter, label)

        if self.hasFocus():
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(APPLE_BLUE), 1.5))
            p.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)
        p.end()


# ── Apple iOS / macOS Sliding Toggle Switch ──────────────────────────────────

class AppleToggleSwitch(QAbstractButton):
    """Smooth iOS/macOS style pill toggle switch with animated thumb and color blend."""

    def __init__(self, text: str = "", checked: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setText(text)
        self.setCheckable(True)
        self.setChecked(checked)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._knob_pos = 1.0 if checked else 0.0
        self._anim: QPropertyAnimation | None = None
        self._track_w = 38
        self._track_h = 22
        self.toggled.connect(self._on_toggled)
        self.setMinimumHeight(26)

    def sizeHint(self) -> QSize:  # type: ignore[override]
        fm = self.fontMetrics()
        tw = fm.horizontalAdvance(self.text()) if self.text() else 0
        extra = (10 + tw) if tw > 0 else 0
        return QSize(self._track_w + extra + 4, max(26, fm.height() + 6))

    def _get_knob_pos(self) -> float:
        return self._knob_pos

    def _set_knob_pos(self, v: float) -> None:
        self._knob_pos = float(v)
        self.update()

    knobPos = Property(float, _get_knob_pos, _set_knob_pos)

    def _on_toggled(self, checked: bool) -> None:
        if self._anim is not None:
            old = self._anim
            self._anim = None
            try:
                if old.state() == QAbstractAnimation.State.Running:
                    old.stop()
                old.deleteLater()
            except RuntimeError:
                pass
        if not animations_enabled():
            self._set_knob_pos(1.0 if checked else 0.0)
            return
        anim = QPropertyAnimation(self, b"knobPos", self)
        anim.setDuration(190)
        anim.setStartValue(self._knob_pos)
        anim.setEndValue(1.0 if checked else 0.0)
        curve = QEasingCurve(QEasingCurve.Type.OutBack)
        curve.setOvershoot(0.45)
        anim.setEasingCurve(curve)
        self._anim = anim
        anim.start()

    def paintEvent(self, _event) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        t = max(0.0, min(1.0, self._knob_pos))
        tw, th = float(self._track_w), float(self._track_h)
        ty = (self.height() - th) * 0.5
        track_rect = QRectF(1.0, ty, tw, th)

        # Interpolate track color from macOS neutral gray to Apple Green (#34C759)
        r = int(209 + (52 - 209) * t)
        g = int(213 + (199 - 213) * t)
        b = int(219 + (89 - 219) * t)
        track_col = QColor(r, g, b)

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(track_col)
        p.drawRoundedRect(track_rect, th * 0.5, th * 0.5)

        # Subtle inner shadow ring on track
        p.setPen(QPen(QColor(0, 0, 0, 14), 0.8))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(track_rect.adjusted(0.4, 0.4, -0.4, -0.4), th * 0.5, th * 0.5)

        # Elevated white circular knob
        pad = 2.0
        knob_d = th - pad * 2.0
        kx = track_rect.left() + pad + (tw - knob_d - pad * 2.0) * t
        ky = track_rect.top() + pad
        knob_rect = QRectF(kx, ky, knob_d, knob_d)

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(15, 23, 42, 34))
        p.drawEllipse(knob_rect.translated(0.0, 1.1))
        p.setBrush(QColor("#FFFFFF"))
        p.drawEllipse(knob_rect)

        if self.hasFocus():
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor("#17365F"), 1.5))
            p.drawRoundedRect(track_rect.adjusted(0.8, -1.0, 1.0, 1.0), th / 2, th / 2)

        # Optional label text to the right
        if self.text():
            p.setPen(QColor("#1D1D1F") if self.isEnabled() else QColor("#8E8E93"))
            p.setFont(self.font())
            text_rect = QRectF(tw + 10.0, 0.0, max(10.0, self.width() - tw - 10.0), float(self.height()))
            p.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.text())

        p.end()


# ── Apple Live Recording Breathing Pulse Dot ─────────────────────────────────

class ApplePulseDot(QWidget):
    """Breathing recording indicator that redraws only while visible."""

    def __init__(self, size: int = 16, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._mode = "recording"  # "recording" | "paused" | "processing"
        self._phase = 0.0
        self.setFixedSize(size, size)
        self._timer = QTimer(self)
        self._timer.setInterval(32)
        self._timer.timeout.connect(self._tick)

    def set_mode(self, mode: str) -> None:
        if self._mode == mode:
            return
        self._mode = mode
        self._sync_timer()
        self.update()

    def _sync_timer(self) -> None:
        if self.isVisible() and self._mode != "paused" and animations_enabled():
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()
            self._phase = 0.0

    def _tick(self) -> None:
        step = 0.11 if self._mode == "processing" else 0.084
        self._phase = (self._phase + step) % math.tau
        self.update()

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        self._sync_timer()

    def hideEvent(self, event) -> None:  # type: ignore[override]
        self._timer.stop()
        super().hideEvent(event)

    def paintEvent(self, _event) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx = self.width() * 0.5
        cy = self.height() * 0.5
        p.setPen(Qt.PenStyle.NoPen)

        if self._mode == "paused":
            p.setBrush(QColor(255, 159, 10, 48))
            p.drawEllipse(QPointF(cx, cy), 6.5, 6.5)
            p.setBrush(QColor(APPLE_AMBER))
            p.drawEllipse(QPointF(cx, cy), 4.2, 4.2)
        elif self._mode == "processing":
            pulse = 0.5 + 0.5 * math.sin(self._phase)
            halo_r = 4.6 + pulse * 2.8
            p.setBrush(QColor(0, 122, 255, int(75 - pulse * 48)))
            p.drawEllipse(QPointF(cx, cy), halo_r, halo_r)
            p.setBrush(QColor(APPLE_BLUE))
            p.drawEllipse(QPointF(cx, cy), 4.0, 4.0)
        else:
            # Smooth continuous breathing pulse
            pulse = 0.5 + 0.5 * math.sin(self._phase)
            halo_r = 4.5 + pulse * 3.1
            p.setBrush(QColor(255, 59, 48, int(88 - pulse * 62)))
            p.drawEllipse(QPointF(cx, cy), halo_r, halo_r)
            core_r = 3.9 + 0.35 * math.sin(self._phase)
            p.setBrush(QColor(APPLE_RED))
            p.drawEllipse(QPointF(cx, cy), core_r, core_r)

        p.end()
