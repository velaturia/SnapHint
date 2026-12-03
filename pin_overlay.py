from __future__ import annotations

import html
import math
import statistics
from typing import Any

from local_services import _clean_ocr_line
from ui_motion import (
    APPLE_MENU_QSS,
    animate_window_fade_out,
    animate_window_pop_in,
    animations_enabled,
    close_button_icon,
    stop_window_motion,
)

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QCursor,
    QDesktopServices,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QKeySequence,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRegion,
    QShortcut,
    QTextLayout,
    QTextOption,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

_SHADOW_L = 14
_SHADOW_T = 10
_SHADOW_R = 14
_SHADOW_B = 18
_CARD_RADIUS = 10.0


def _build_text_layout(
    text: str,
    font: QFont,
    max_width: float,
    line_mult: float = 1.34,
) -> tuple[QTextLayout, float, int]:
    """Lay out wrapped text with comfortable airy leading for multi-line reading."""
    clean = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\u2028")
    tl = QTextLayout(clean, font)
    opt = QTextOption(Qt.AlignmentFlag.AlignLeft)
    opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    tl.setTextOption(opt)

    fm = QFontMetricsF(font)
    base_h = max(1.0, fm.height())
    y = 0.0
    line_count = 0
    tl.beginLayout()
    while True:
        line = tl.createLine()
        if not line.isValid():
            break
        line.setLineWidth(max(18.0, max_width))
        line.setPosition(QPointF(0.0, y))
        line_count += 1
        y += line.height() * line_mult
    tl.endLayout()
    if line_count == 0:
        return tl, base_h, 0
    # Subtract the trailing extra leading after the last line so vertical height is exact
    total_h = y - base_h * max(0.0, line_mult - 1.0)
    return tl, max(base_h, total_h), line_count


class _FloatingHoverBar(QWidget):
    """Detached light glass pill toolbar floating below/above PinnedShotWindow so text is never obscured."""

    hover_changed = Signal(bool)

    def __init__(self, owner: QWidget, pinned: bool = True) -> None:
        super().__init__(owner)
        self._pinned = pinned
        self._hiding = False
        self._target_pos: QPoint | None = None
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._apply_flags()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 6, 10, 12)
        outer.setSpacing(0)

        self.pill = QFrame()
        self.pill.setObjectName("PinHoverBar")
        shadow = QGraphicsDropShadowEffect(self.pill)
        shadow.setBlurRadius(18)
        shadow.setOffset(0, 4)
        shadow.setColor(QColor(15, 23, 42, 42))
        self.pill.setGraphicsEffect(shadow)
        outer.addWidget(self.pill)

        self.pill_layout = QHBoxLayout(self.pill)
        self.pill_layout.setContentsMargins(9, 6, 9, 6)
        self.pill_layout.setSpacing(4)

        self.setStyleSheet(
            """
            QFrame#PinHoverBar {
                background-color: rgba(252, 252, 254, 246);
                border: 1px solid rgba(15, 23, 42, 24);
                border-radius: 13px;
            }
            QPushButton#PinMiniBtn {
                background: transparent;
                color: #3A3A3C;
                border: none;
                border-radius: 8px;
                padding: 4px 9px;
                font-family: "Microsoft YaHei UI";
                font-size: 11.5px;
                font-weight: 500;
            }
            QPushButton#PinMiniBtn:hover {
                background: rgba(15, 23, 42, 12);
                color: #1D1D1F;
            }
            QPushButton#PinMiniBtn:pressed {
                background: rgba(15, 23, 42, 20);
            }
            QPushButton#PinMiniBtn:checked {
                background: rgba(0, 122, 255, 17);
                color: #0066D6;
                font-weight: 600;
            }
            QPushButton#PinMiniBtn:checked:hover {
                background: rgba(0, 122, 255, 29);
            }
            QPushButton#PinMiniAccent {
                background: rgba(0, 122, 255, 18);
                color: #0066D6;
                border: 1px solid rgba(0, 122, 255, 68);
                border-radius: 8px;
                padding: 4px 9px;
                font-family: "Microsoft YaHei UI";
                font-size: 11.5px;
                font-weight: 600;
            }
            QPushButton#PinMiniAccent:hover {
                background: #007AFF;
                border-color: #007AFF;
                color: #FFFFFF;
            }
            QPushButton#PinMiniClose {
                background: #EEF0F4;
                color: #30343B;
                border: none;
                border-radius: 8px;
                padding: 4px 8px;
                font-family: "Segoe UI", "Microsoft YaHei UI";
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton#PinMiniClose:hover {
                background: #FCE7E6;
                color: #C62E26;
            }
            QPushButton#PinMiniClose:pressed {
                background: #F7D9D7;
            }
            """
        )

    def show_animated(self, target_pos: QPoint) -> None:
        if self.isVisible() and not self._hiding:
            if self._target_pos != target_pos:
                self.snap_to(target_pos)
            return

        already_visible = self.isVisible()
        start_opacity = max(0.35, self.windowOpacity()) if already_visible else 0.65
        self._hiding = False
        self._target_pos = QPoint(target_pos)
        self.move(target_pos)
        self.show()
        self.raise_()
        animate_window_pop_in(self, dy=0, duration=140, start_opacity=start_opacity)

    def snap_to(self, target_pos: QPoint) -> None:
        self._target_pos = QPoint(target_pos)
        self.move(target_pos)

    def hide_animated(self) -> None:
        if not self.isVisible() or self._hiding:
            return
        self._hiding = True
        animate_window_fade_out(self, dy=0, duration=115, on_done=self._clear_position)

    def _clear_position(self) -> None:
        self._hiding = False
        self._target_pos = None

    def hide_immediate(self) -> None:
        stop_window_motion(self)
        self.setWindowOpacity(1.0)
        self._clear_position()
        self.hide()

    def _apply_flags(self) -> None:
        flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
        if self._pinned:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)

    def set_always_on_top(self, pinned: bool) -> None:
        if self._pinned == pinned:
            return
        was_vis = self.isVisible()
        pos = self.pos()
        self._pinned = pinned
        self._apply_flags()
        self.move(pos)
        if was_vis:
            self.show()

    def enterEvent(self, event) -> None:  # type: ignore[override]
        self.hover_changed.emit(True)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # type: ignore[override]
        self.hover_changed.emit(False)
        super().leaveEvent(event)


def _sample_block_colors(img: QImage, x: float, y: float, w: float, h: float) -> tuple[QColor, QColor, QColor]:
    """Sample median background color around a block's perimeter for native-looking in-place cover."""
    if img.isNull() or img.width() < 2 or img.height() < 2:
        return QColor(20, 22, 28, 242), QColor("#F3F5F8"), QColor(255, 255, 255, 32)

    iw, ih = img.width(), img.height()
    px0 = max(0, min(iw - 1, int(round(x * iw))))
    py0 = max(0, min(ih - 1, int(round(y * ih))))
    px1 = min(iw - 1, max(px0, int(round((x + w) * iw))))
    py1 = min(ih - 1, max(py0, int(round((y + h) * ih))))

    top_y = max(0, py0 - 2)
    bot_y = min(ih - 1, py1 + 2)
    left_x = max(0, px0 - 2)
    right_x = min(iw - 1, px1 + 2)

    rs: list[int] = []
    gs: list[int] = []
    bs: list[int] = []

    def _add(sx: int, sy: int) -> None:
        c = QColor(img.pixel(sx, sy))
        rs.append(c.red())
        gs.append(c.green())
        bs.append(c.blue())

    steps_x = 8
    for i in range(steps_x + 1):
        sx = int(px0 + (px1 - px0) * (i / steps_x))
        _add(sx, top_y)
        _add(sx, bot_y)

    steps_y = 4
    for i in range(1, steps_y):
        sy = int(py0 + (py1 - py0) * (i / steps_y))
        _add(left_x, sy)
        _add(right_x, sy)

    mr = int(statistics.median(rs))
    mg = int(statistics.median(gs))
    mb = int(statistics.median(bs))
    bg = QColor(mr, mg, mb, 255)
    lum = 0.299 * mr + 0.587 * mg + 0.114 * mb
    if lum < 138:
        fg = QColor("#F2F4F8")
        border = QColor(0, 0, 0, 0)
    else:
        fg = QColor("#20242A")
        border = QColor(0, 0, 0, 0)
    return bg, fg, border


class PinnedShotWindow(QWidget):
    """In-place pinned screenshot supporting scan loading, spatial translation, hover bar, and frosted fallback."""

    dismiss_requested = Signal()
    hide_requested = Signal()
    closed = Signal()
    always_on_top_changed = Signal(bool)
    overlay_toggled = Signal(bool)
    visibility_changed = Signal(bool)
    expand_card_requested = Signal()
    escalate_ai_requested = Signal()
    copy_translation_requested = Signal()

    def __init__(
        self,
        screenshot: QImage,
        anchor_rect: QRect,
        allow_overlay: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._anchor_rect = QRect(anchor_rect)
        self._allow_overlay = allow_overlay
        self._overlay_active = False
        self._overlay_html = ""
        self._pinned = True
        self._drag_offset: QPoint | None = None
        self._drag_start_global: QPoint | None = None
        self._is_dragging = False
        self._spatial_blocks: list[dict[str, Any]] = []
        self._spatial_version = 0
        self._layout_cache_key: tuple[int, int, int] | None = None
        self._laid_out_blocks: list[dict[str, Any]] = []
        self._hovered_block_idx = -1
        self._hovered_window = False
        self._hovered_bar = False
        self._allow_hover_bar = False
        self._show_ai_escalate_btn = True
        self._did_entrance = False
        self._overlay_alpha = 0.0
        self._overlay_fade_anim = QVariantAnimation(self)
        self._overlay_fade_anim.setDuration(175)
        self._overlay_fade_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._overlay_fade_anim.valueChanged.connect(self._on_overlay_alpha_tick)

        # Live Text (in-place OCR box-selection) state
        self._ocr_mode = False
        self._ocr_tokens: list[dict[str, Any]] = []
        self._ocr_version = 0
        self._ocr_layout_key: tuple[int, int, int] | None = None
        self._selected_token_indices: set[int] = set()
        self._hovered_token_idx = -1
        self._marquee_start: QPointF | None = None
        self._marquee_end: QPointF | None = None
        self._is_selecting_text = False

        # Smooth hover bridge between card and external floating bar
        self._hover_hide_timer = QTimer(self)
        self._hover_hide_timer.setSingleShot(True)
        self._hover_hide_timer.setInterval(190)
        self._hover_hide_timer.timeout.connect(self._on_hover_hide_timeout)

        # In-place scan loading animation state
        self._loading = False
        self._loading_text = "翻译中…"
        self._scan_phase = 0.0
        self._scan_timer = QTimer(self)
        self._scan_timer.setInterval(32)
        self._scan_timer.timeout.connect(self._on_scan_tick)

        self._toast_timer = QTimer(self)
        self._toast_timer.setSingleShot(True)
        self._toast_timer.timeout.connect(self._hide_toast)

        self._orig_image = QImage(screenshot)
        self._orig_image.setDevicePixelRatio(1.0)
        self._pixmap = QPixmap.fromImage(self._orig_image) if not self._orig_image.isNull() else QPixmap()

        # Determine display size: 1:1 pixel-exact in-place for normal regions (outer shadow pads expand outward)
        screen = QGuiApplication.screenAt(anchor_rect.center()) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()
        self._is_huge = (
            anchor_rect.width() > avail.width() * 0.78
            and anchor_rect.height() > avail.height() * 0.78
        )

        if self._is_huge:
            max_w = int(avail.width() * 0.46)
            max_h = int(avail.height() * 0.68)
            scaled_sz = self._pixmap.size().scaled(QSize(max_w, max_h), Qt.AspectRatioMode.KeepAspectRatio)
            disp_w = max(1, scaled_sz.width())
            disp_h = max(1, scaled_sz.height())
            cx = avail.left() + 24
            cy = avail.center().y() - disp_h // 2
            self._display_rect = QRect(cx, cy, disp_w, disp_h)
        else:
            disp_w = max(1, anchor_rect.width())
            disp_h = max(1, anchor_rect.height())
            cx = max(avail.left(), min(anchor_rect.x(), avail.right() - disp_w))
            cy = max(avail.top(), min(anchor_rect.y(), avail.bottom() - disp_h))
            self._display_rect = QRect(cx, cy, disp_w, disp_h)

        self._zoom_reference = self._orig_image.size() if not self._orig_image.isNull() else self._display_rect.size()
        self._zoom = max(disp_w, disp_h) / max(self._zoom_reference.width(), self._zoom_reference.height())
        self._pin_opacity = 1.0
        self._apply_window_flags()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setGeometry(
            self._display_rect.x() - _SHADOW_L,
            self._display_rect.y() - _SHADOW_T,
            self._display_rect.width() + _SHADOW_L + _SHADOW_R,
            self._display_rect.height() + _SHADOW_T + _SHADOW_B,
        )
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self._default_tooltip = (
            "按住可拖动 · 空格切换原图/译文 · Esc 或滚轮中键关闭"
            if allow_overlay
            else "按住可拖动 · Esc 关闭"
        )
        self._default_tooltip += " · 滚轮缩放 · Ctrl+滚轮调透明度"
        self.setToolTip(self._default_tooltip)

        self._build_overlay_ui()
        self._close_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._close_shortcut.setAutoRepeat(False)
        self._close_shortcut.activated.connect(self.dismiss_requested)
        if allow_overlay:
            self._overlay_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Space), self)
            self._overlay_shortcut.setAutoRepeat(False)
            self._overlay_shortcut.activated.connect(self.toggle_overlay)

    def _content_rect(self) -> QRect:
        return QRect(
            _SHADOW_L,
            _SHADOW_T,
            max(1, self.width() - _SHADOW_L - _SHADOW_R),
            max(1, self.height() - _SHADOW_T - _SHADOW_B),
        )

    def content_global_rect(self) -> QRect:
        cr = self._content_rect()
        return QRect(self.mapToGlobal(cr.topLeft()), cr.size())

    @property
    def is_huge_capture(self) -> bool:
        return self._is_huge

    @property
    def overlay_active(self) -> bool:
        return self._overlay_active

    def _apply_window_flags(self) -> None:
        if self._pinned:
            flags = (
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowStaysOnTopHint
            )
        else:
            flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Window
        self.setWindowFlags(flags)

    def set_always_on_top(self, pinned: bool) -> None:
        if self._pinned == pinned:
            return
        was_visible = self.isVisible()
        bar_was_visible = self._hover_bar.isVisible()
        pos = self.pos()
        self._pinned = pinned
        self._btn_bar_pin.setChecked(pinned)
        self._btn_bar_pin.setText("已置顶" if pinned else "置顶")
        self._btn_bar_pin.setToolTip("已置顶，点击取消置顶" if pinned else "置顶翻译，切换到其他应用时也可参考")
        self._apply_window_flags()
        self._hover_bar.set_always_on_top(pinned)
        self.move(pos)
        if was_visible:
            self.show()
            if bar_was_visible:
                cursor = QCursor.pos()
                self._hovered_window = self.frameGeometry().contains(cursor)
                self._hovered_bar = self._hover_bar.frameGeometry().contains(cursor)
                self._sync_overlay_widgets()
        self.always_on_top_changed.emit(pinned)

    def _build_overlay_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(_SHADOW_L, _SHADOW_T, _SHADOW_R, _SHADOW_B)
        lay.setSpacing(0)

        # Light frosted glass translation overlay (fallback when no spatial blocks)
        self._overlay_frame = QFrame(self)
        self._overlay_frame.setObjectName("TransOverlay")
        olay = QVBoxLayout(self._overlay_frame)
        olay.setContentsMargins(12, 9, 12, 9)
        olay.setSpacing(6)

        top_bar = QHBoxLayout()
        top_bar.setSpacing(6)
        badge = QLabel("译文覆盖")
        badge.setStyleSheet(
            "color: #0066D6; background: rgba(0, 122, 255, 20); border-radius: 5px; "
            "padding: 2px 7px; font-family: 'Microsoft YaHei UI'; font-size: 11px; font-weight: 600;"
        )
        top_bar.addWidget(badge)
        top_bar.addStretch(1)

        btn_peek = QPushButton("看原图 (空格)")
        btn_peek.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_peek.setStyleSheet(
            "QPushButton { background: rgba(15, 23, 42, 10); color: #3A3A3C; border: 1px solid rgba(15, 23, 42, 22); "
            "border-radius: 6px; padding: 2px 9px; font-family: 'Microsoft YaHei UI'; font-size: 11px; }"
            "QPushButton:hover { background: rgba(15, 23, 42, 20); color: #1D1D1F; }"
        )
        btn_peek.clicked.connect(lambda: self.set_overlay_active(False))
        top_bar.addWidget(btn_peek)
        olay.addLayout(top_bar)

        self._overlay_browser = QTextBrowser()
        self._overlay_browser.setOpenLinks(False)
        self._overlay_browser.anchorClicked.connect(
            lambda url: QDesktopServices.openUrl(url) if url.scheme() in ("http", "https") and url.host() else None
        )
        self._overlay_browser.viewport().installEventFilter(self)
        self._overlay_browser.setStyleSheet(
            """
            QTextBrowser {
                background: transparent;
                border: none;
                color: #1D1D1F;
                selection-background-color: #CCE4FF;
                selection-color: #1D1D1F;
                font-family: "Microsoft YaHei UI";
                font-size: 13px;
            }
            QScrollBar:vertical { background: transparent; width: 6px; }
            QScrollBar::handle:vertical { background: rgba(15, 23, 42, 34); border-radius: 3px; min-height: 20px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
            """
        )
        olay.addWidget(self._overlay_browser, 1)

        self._overlay_frame.setStyleSheet(
            "QFrame#TransOverlay { background-color: rgba(252, 252, 254, 244); border-radius: 8px; }"
        )
        self._overlay_frame.hide()
        lay.addWidget(self._overlay_frame, 1)

        # Detached external floating light pill toolbar (floats BELOW/ABOVE card so text is never covered)
        self._hover_bar = _FloatingHoverBar(self, pinned=self._pinned)
        self._hover_bar.hover_changed.connect(self._on_bar_hover_changed)
        hlay = self._hover_bar.pill_layout

        def _mini_btn(label: str, tip: str, obj_name: str = "PinMiniBtn") -> QPushButton:
            b = QPushButton(label)
            b.setObjectName(obj_name)
            b.setToolTip(tip)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            return b

        self._btn_bar_toggle = _mini_btn("原图", "切回原图 / 原位译文 (空格)")
        self._btn_bar_toggle.clicked.connect(self.toggle_overlay)
        hlay.addWidget(self._btn_bar_toggle)

        self._btn_bar_select_all = _mini_btn("全选", "选中并复制全部文字 (Ctrl+A)")
        self._btn_bar_select_all.clicked.connect(self.select_all_ocr_text)
        self._btn_bar_select_all.hide()
        hlay.addWidget(self._btn_bar_select_all)

        self._btn_bar_copy = _mini_btn("复制", "复制当前文字")
        self._btn_bar_copy.clicked.connect(self._on_bar_copy_clicked)
        hlay.addWidget(self._btn_bar_copy)

        self._btn_bar_ai = _mini_btn("AI精译", "改用 AI 模型结合上下文精处理", obj_name="PinMiniAccent")
        self._btn_bar_ai.clicked.connect(self.escalate_ai_requested)
        hlay.addWidget(self._btn_bar_ai)

        self._btn_bar_expand = _mini_btn("展开", "展开详情卡片 / 查看原文与追问")
        self._btn_bar_expand.clicked.connect(self.expand_card_requested)
        hlay.addWidget(self._btn_bar_expand)

        self._btn_bar_pin = _mini_btn("已置顶", "已置顶，点击取消置顶")
        self._btn_bar_pin.setCheckable(True)
        self._btn_bar_pin.setChecked(self._pinned)
        self._btn_bar_pin.setMinimumSize(62, 34)
        self._btn_bar_pin.setVisible(self._allow_overlay)
        self._btn_bar_pin.clicked.connect(self.set_always_on_top)
        hlay.addWidget(self._btn_bar_pin)

        close_tip = "关闭翻译（Esc 或在译文上点滚轮中键）" if self._allow_overlay else "关闭 (Esc)"
        self._btn_bar_close = _mini_btn("关闭", close_tip, obj_name="PinMiniClose")
        self._btn_bar_close.setAccessibleName("关闭结果")
        self._btn_bar_close.setIcon(close_button_icon())
        self._btn_bar_close.setIconSize(QSize(13, 13))
        self._btn_bar_close.setMinimumSize(70, 34)
        self._btn_bar_close.clicked.connect(self.dismiss_requested)
        hlay.addWidget(self._btn_bar_close)
        self._hover_bar.hide()

        # Transient light toast pill for copy confirmation or status notes
        self._toast_lbl = QLabel("", self)
        self._toast_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        toast_shadow = QGraphicsDropShadowEffect(self._toast_lbl)
        toast_shadow.setBlurRadius(12)
        toast_shadow.setOffset(0, 2)
        toast_shadow.setColor(QColor(15, 23, 42, 34))
        self._toast_lbl.setGraphicsEffect(toast_shadow)
        self._toast_lbl.setStyleSheet(
            "background: rgba(255, 255, 255, 248); color: #059669; "
            "border: 1px solid rgba(5, 150, 105, 85); border-radius: 10px; "
            "padding: 4px 12px; font-family: 'Microsoft YaHei UI'; font-size: 11.5px; font-weight: 600;"
        )
        self._toast_lbl.hide()

    def set_loading(self, active: bool, status_text: str = "翻译中…") -> None:
        self._loading = active
        if status_text:
            self._loading_text = status_text
        if active and self.isVisible() and animations_enabled():
            if not self._scan_timer.isActive():
                self._scan_phase = 0.0
                self._scan_timer.start()
        else:
            self._scan_timer.stop()
        self._sync_overlay_widgets()
        self.update()

    def _scan_beam(self, rect: QRect) -> tuple[float, float]:
        height = max(36.0, min(98.0, rect.height() * 0.34))
        head = rect.top() - height + (rect.height() + height * 1.45) * self._scan_phase
        return head, height

    def _on_scan_tick(self) -> None:
        content = self._content_rect()
        old_y, height = self._scan_beam(content)
        self._scan_phase = (self._scan_phase + 0.027) % 1.0
        new_y, _ = self._scan_beam(content)
        region = QRegion()
        for head in (old_y, new_y):
            rect = QRect(content.x(), math.floor(head - height) - 2, content.width(), math.ceil(height) + 6)
            region += rect.intersected(content)
        self.update(region)

    def show_toast(self, text: str, duration_ms: int = 1600) -> None:
        self._toast_lbl.setText(text)
        self._toast_lbl.adjustSize()
        cr = self._content_rect()
        tx = cr.left() + max(6, (cr.width() - self._toast_lbl.width()) // 2)
        ty = cr.top() + max(6, cr.height() - self._toast_lbl.height() - 10)
        self._toast_lbl.move(tx, ty)
        if not self._toast_lbl.isVisible():
            self._toast_lbl.show()
            self._toast_lbl.raise_()
        self._toast_timer.start(duration_ms)

    def _hide_toast(self) -> None:
        self._toast_lbl.hide()

    def set_hover_bar_enabled(self, enabled: bool) -> None:
        self._allow_hover_bar = enabled
        self._sync_overlay_widgets()

    def set_ai_escalate_visible(self, visible: bool) -> None:
        self._show_ai_escalate_btn = visible
        self._btn_bar_ai.setVisible(visible)
        if self._hover_bar.isVisible():
            self._position_hover_bar()

    def _on_bar_hover_changed(self, inside: bool) -> None:
        self._hovered_bar = inside
        if inside:
            self._hover_hide_timer.stop()
            self._sync_overlay_widgets()
        else:
            self._hover_hide_timer.start()

    def _on_hover_hide_timeout(self) -> None:
        cur = QCursor.pos()
        in_card = self.isVisible() and self.frameGeometry().contains(cur)
        in_bar = self._hover_bar.isVisible() and self._hover_bar.frameGeometry().contains(cur)
        if not in_card and not in_bar:
            self._hovered_window = False
            self._hovered_bar = False
            self._sync_overlay_widgets()
            self.update()

    def _compute_hover_bar_pos(self) -> QPoint:
        if self._ocr_mode:
            self._btn_bar_toggle.setVisible(False)
            self._btn_bar_select_all.setVisible(True)
            self._btn_bar_copy.setText("复制选中" if self._selected_token_indices else "复制全部")
            self._btn_bar_copy.setVisible(True)
            self._btn_bar_ai.setText("AI精提")
            self._btn_bar_ai.setVisible(self._show_ai_escalate_btn)
        else:
            self._btn_bar_select_all.setVisible(False)
            self._btn_bar_ai.setText("AI精译")
            self._btn_bar_ai.setVisible(self._show_ai_escalate_btn)
            self._btn_bar_toggle.setText("原图" if self._overlay_active else "译文")
            has_translation = bool(self._spatial_blocks or self._overlay_html)
            self._btn_bar_toggle.setVisible(has_translation)
            self._btn_bar_copy.setText("复制")
            self._btn_bar_copy.setVisible(has_translation)
        self._hover_bar.adjustSize()

        cg = self.content_global_rect()
        screen = QGuiApplication.screenAt(cg.center()) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()
        bw = self._hover_bar.width()
        bh = self._hover_bar.height()

        # Float cleanly BELOW the card edge (6px visual gap; outer top margin of _hover_bar is 6px)
        bx = cg.center().x() - bw // 2
        by = cg.bottom() + 2
        if by + bh - 8 > avail.bottom():
            # Not enough room below -> float neatly ABOVE the card edge
            by = cg.top() - bh + 4
        bx = max(avail.left() + 2, min(bx, avail.right() - bw - 2))
        by = max(avail.top() + 2, min(by, avail.bottom() - bh - 2))
        return QPoint(bx, by)

    def _position_hover_bar(self) -> None:
        self._hover_bar.snap_to(self._compute_hover_bar_pos())

    @property
    def has_spatial_blocks(self) -> bool:
        return bool(self._spatial_blocks)

    def set_translated_blocks(self, blocks: list[Any]) -> None:
        """Install spatially-located translated blocks for true in-place rendering."""
        prepared: list[dict[str, Any]] = []
        for blk in blocks:
            if not getattr(blk, "translated_text", "").strip():
                continue
            bg, fg, border = _sample_block_colors(self._orig_image, blk.x, blk.y, blk.w, blk.h)
            prepared.append({"block": blk, "bg": bg, "fg": fg, "border": border})
        self._spatial_blocks = prepared
        self._spatial_version += 1
        self._layout_cache_key = None
        self._hovered_block_idx = -1
        if prepared:
            self._allow_hover_bar = True
        self._sync_overlay_widgets()
        self.update()

    # ── In-place Live Text (OCR box-selection) ──────────────────────────

    @property
    def ocr_select_active(self) -> bool:
        return self._ocr_mode

    def set_ocr_lines(self, lines: list[Any], enable_select: bool = True) -> None:
        """Enable Apple Live Text-style direct box selection over recognized OCR words."""
        tokens: list[dict[str, Any]] = []
        if enable_select and lines:
            for li, line in enumerate(lines):
                words = getattr(line, "words", None) or []
                if words:
                    for wi, w in enumerate(words):
                        txt = str(getattr(w, "text", "") or "").strip()
                        if not txt:
                            continue
                        tokens.append(
                            {
                                "line_idx": li,
                                "word_idx": wi,
                                "text": txt,
                                "nx": float(w.x),
                                "ny": float(w.y),
                                "nw": float(w.w),
                                "nh": float(w.h),
                                "rect": QRectF(),
                            }
                        )
                else:
                    txt = str(getattr(line, "text", "") or "").strip()
                    if txt:
                        tokens.append(
                            {
                                "line_idx": li,
                                "word_idx": 0,
                                "text": txt,
                                "nx": float(line.x),
                                "ny": float(line.y),
                                "nw": float(line.w),
                                "nh": float(line.h),
                                "rect": QRectF(),
                            }
                        )

        self._ocr_tokens = tokens
        self._ocr_mode = bool(enable_select and tokens)
        self._ocr_version += 1
        self._ocr_layout_key = None
        self._selected_token_indices.clear()
        self._hovered_token_idx = -1
        self._marquee_start = None
        self._marquee_end = None
        self._is_selecting_text = False
        if self._ocr_mode:
            self._allow_hover_bar = True
            self._default_tooltip = "直接拖动框选文字即可复制 · 双击选整行 · Ctrl+A 全选 · Alt+拖动移动 · Esc 关闭"
        else:
            self._default_tooltip = (
                "按住可拖动 · 空格切换原图/译文 · Esc 或滚轮中键关闭"
                if self._allow_overlay
                else "按住可拖动 · Esc 关闭"
            )
            self.setCursor(Qt.CursorShape.ArrowCursor)
        self.setToolTip(self._default_tooltip)
        self._sync_overlay_widgets()
        self.update()

    def _compute_ocr_token_rects(self) -> list[dict[str, Any]]:
        cr = self._content_rect()
        w = max(1, cr.width())
        h = max(1, cr.height())
        key = (w, h, self._ocr_version)
        if self._ocr_layout_key == key:
            return self._ocr_tokens
        ox = float(cr.left())
        oy = float(cr.top())
        W = float(w)
        H = float(h)
        for tok in self._ocr_tokens:
            tok["rect"] = QRectF(
                ox + tok["nx"] * W,
                oy + tok["ny"] * H,
                max(3.0, tok["nw"] * W),
                max(6.0, tok["nh"] * H),
            )
        self._ocr_layout_key = key
        return self._ocr_tokens

    def _hit_ocr_token(self, pt: QPointF) -> int:
        if not self._ocr_mode:
            return -1
        tokens = self._compute_ocr_token_rects()
        for idx, tok in enumerate(tokens):
            if tok["rect"].adjusted(-2.0, -2.0, 2.0, 2.0).contains(pt):
                return idx
        return -1

    def selected_ocr_text(self) -> str:
        """Assemble selected OCR tokens in clean reading order (no artificial CJK spaces)."""
        if not self._selected_token_indices or not self._ocr_tokens:
            return ""
        by_line: dict[int, list[dict[str, Any]]] = {}
        for idx in self._selected_token_indices:
            if 0 <= idx < len(self._ocr_tokens):
                tok = self._ocr_tokens[idx]
                by_line.setdefault(tok["line_idx"], []).append(tok)
        out_lines: list[str] = []
        for li in sorted(by_line.keys()):
            line_toks = sorted(by_line[li], key=lambda t: (t["word_idx"], t["nx"]))
            raw_line = " ".join(t["text"] for t in line_toks)
            cleaned = _clean_ocr_line(raw_line)
            if cleaned:
                out_lines.append(cleaned)
        return "\n".join(out_lines).strip()

    def copy_selected_ocr_text(self, toast_prefix: str = "已复制选中") -> bool:
        text = self.selected_ocr_text()
        if not text:
            return False
        QApplication.clipboard().setText(text)
        self._hover_bar.hide()
        n = len(text.replace("\n", ""))
        label = f"{toast_prefix} ({n}字) ✓" if n <= 999 else f"{toast_prefix} ✓"
        self.show_toast(label, 1450)
        return True

    def select_all_ocr_text(self) -> None:
        if not self._ocr_mode or not self._ocr_tokens:
            return
        self._selected_token_indices = set(range(len(self._ocr_tokens)))
        self.update()
        self.copy_selected_ocr_text("已全选并复制")
        self._sync_overlay_widgets()

    def _on_bar_copy_clicked(self) -> None:
        if self._ocr_mode and self._selected_token_indices:
            self.copy_selected_ocr_text("已复制选中")
        else:
            self.copy_translation_requested.emit()

    def _sync_overlay_widgets(self) -> None:
        if self._loading or not self.isVisible():
            self._overlay_frame.hide()
            self._hover_bar.hide_immediate()
            return
        self._overlay_frame.setVisible(self._overlay_active and not self._spatial_blocks)
        show_bar = (
            (self._allow_hover_bar or self._allow_overlay)
            and (self._hovered_window or self._hovered_bar)
            and not self._is_dragging
            and not self._is_selecting_text
        )
        if show_bar:
            target = self._compute_hover_bar_pos()
            self._hover_bar.show_animated(target)
        else:
            if self._is_dragging or self._is_selecting_text:
                self._hover_bar.hide_immediate()
            else:
                self._hover_bar.hide_animated()

    def _compute_spatial_layout(self) -> list[dict[str, Any]]:
        cr = self._content_rect()
        w = max(1, cr.width())
        h = max(1, cr.height())
        key = (w, h, self._spatial_version)
        if self._layout_cache_key == key:
            return self._laid_out_blocks

        ox = float(cr.left())
        oy = float(cr.top())
        W = float(w)
        H = float(h)
        bounds = QRectF(ox, oy, W, H)
        sources = [
            QRectF(ox + item["block"].x * W, oy + item["block"].y * H,
                   item["block"].w * W, item["block"].h * H).intersected(bounds)
            for item in self._spatial_blocks
        ]

        laid: list[dict[str, Any]] = []
        for index, item in enumerate(self._spatial_blocks):
            blk = item["block"]
            source = sources[index]
            if source.isEmpty():
                continue
            bw, bh = source.width(), source.height()
            line_px = max(10.0, (blk.avg_line_h or blk.h) * H)
            pad_x = max(4.0, line_px * 0.24)
            pad_y = max(2.5, line_px * 0.18)
            limits = QRectF(bounds)
            for other in sources:
                if other is source or other.isEmpty():
                    continue
                shared_h = min(source.bottom(), other.bottom()) - max(source.top(), other.top())
                if shared_h >= min(bh, other.height()) * 0.4:
                    if other.center().x() > source.center().x() and other.left() >= source.right() - 2:
                        limits.setRight(min(limits.right(), (source.right() + other.left()) / 2 - 1))
                    elif other.center().x() < source.center().x() and other.right() <= source.left() + 2:
                        limits.setLeft(max(limits.left(), (source.left() + other.right()) / 2 + 1))
            rect = source.adjusted(-pad_x, -pad_y, pad_x, pad_y).intersected(limits)
            if rect.isEmpty():
                continue

            text = blk.translated_text
            # WinRT word bounds measure tight English ink height (~75% of CSS font size), so match 1.08x
            # with a comfortable 13px floor for normal UI/email body text.
            min_px = 11.0 if line_px < 11.5 else 12.5
            px = max(min_px, min(28.0, line_px * 1.08))

            # Single-line UI labels/buttons: allow horizontal expansion before shrinking
            if blk.line_count == 1:
                probe_font = QFont("Microsoft YaHei UI")
                probe_font.setPixelSize(int(round(px)))
                fm = QFontMetricsF(probe_font)
                one_line_w = fm.horizontalAdvance(text) + 12.0
                if one_line_w > rect.width() and rect.height() < line_px * 2.1:
                    max_extra = min(bw * 0.55 + 48.0, limits.right() - rect.right())
                    if max_extra > 0:
                        rect.setWidth(min(one_line_w, rect.width() + max_extra))

            # Microsoft YaHei UI's fontMetrics.height() already includes ~1.3x native leading,
            # so 1.08x multiplier gives a comfortable ~1.40x CSS line-height without crushing font size.
            line_mult = 1.0 if blk.line_count == 1 else 1.08
            chosen_font = QFont("Microsoft YaHei UI")
            chosen_tl: QTextLayout | None = None
            measured_h = 0.0
            n_lines = 1
            cur_px = px
            while cur_px >= min_px:
                chosen_font.setPixelSize(int(round(cur_px)))
                inner_w = max(18.0, rect.width() - 8.0)
                tl, mh, nl = _build_text_layout(text, chosen_font, inner_w, line_mult=line_mult)
                chosen_tl, measured_h, n_lines = tl, mh, nl
                if measured_h <= rect.height() - 2.0:
                    break
                cur_px -= 0.5

            # Prefer gentle vertical expansion over shrinking readable body text below min_px
            if measured_h > rect.height() - 2.0:
                max_h = min(bounds.bottom() - rect.top(), max(rect.height(), bh * 1.65 + 24.0))
                if max_h > rect.height():
                    rect.setHeight(min(max_h, measured_h + 6.0))
                # Only shrink below min_px if even expanded height can't hold it
                if measured_h > rect.height() - 2.0:
                    while cur_px >= 10.0:
                        chosen_font.setPixelSize(int(round(cur_px)))
                        inner_w = max(18.0, rect.width() - 8.0)
                        tl, mh, nl = _build_text_layout(text, chosen_font, inner_w, line_mult=1.02)
                        chosen_tl, measured_h, n_lines = tl, mh, nl
                        if measured_h <= rect.height() - 2.0:
                            break
                        cur_px -= 0.5

            if blk.line_count == 1 and measured_h > rect.height() - 2:
                fm = QFontMetricsF(chosen_font)
                available_width = max(1, int(rect.width() - 8))
                elided = fm.elidedText(" ".join(text.split()), Qt.TextElideMode.ElideRight, available_width)
                chosen_tl, measured_h, n_lines = _build_text_layout(
                    elided, chosen_font, available_width, line_mult=1.0,
                )

            laid.append(
                {
                    "rect": rect,
                    "source": source,
                    "font": QFont(chosen_font),
                    "layout": chosen_tl,
                    "text_h": measured_h,
                    "single_line": (blk.line_count == 1 and n_lines <= 1),
                    "bg": item["bg"],
                    "fg": item["fg"],
                    "border": item["border"],
                    "block": blk,
                    "px": chosen_font.pixelSize(),
                }
            )

        # Anti-overlap guard: keep vertically adjacent email paragraphs cleanly separated
        laid.sort(key=lambda it: (it["rect"].top(), it["rect"].left()))
        for i in range(len(laid)):
            ri = laid[i]["rect"]
            min_next_top: float | None = None
            for j in range(i + 1, len(laid)):
                rj = laid[j]["rect"]
                if rj.top() >= ri.bottom() + 2.0:
                    break
                source, following = laid[i]["source"], laid[j]["source"]
                different_rows = following.top() >= source.bottom() - 2.0
                if different_rows and min(ri.right(), rj.right()) > max(ri.left(), rj.left()):
                    min_next_top = rj.top()
                    break
            if min_next_top is not None and ri.bottom() > min_next_top - 2.0:
                avail_h = max(1.0, (min_next_top - 2.0) - ri.top())
                ri.setHeight(avail_h)
                # Re-fit font slightly tighter so text doesn't clip after clamping
                blk = laid[i]["block"]
                cur_px = laid[i]["px"]
                f = QFont("Microsoft YaHei UI")
                inner_w = max(18.0, ri.width() - 8.0)
                tl = laid[i]["layout"]
                mh = laid[i]["text_h"]
                nl = 1
                while cur_px >= 10.5:
                    f.setPixelSize(int(round(cur_px)))
                    tl, mh, nl = _build_text_layout(blk.translated_text, f, inner_w, line_mult=1.02)
                    if mh <= avail_h - 2.0:
                        break
                    cur_px -= 0.5
                laid[i]["font"] = f
                laid[i]["layout"] = tl
                laid[i]["text_h"] = mh
                laid[i]["single_line"] = (blk.line_count == 1 and nl <= 1)

        self._laid_out_blocks = laid
        self._layout_cache_key = key
        return laid

    def _hit_spatial_block(self, pos: QPoint) -> int:
        if not (self._overlay_active and self._spatial_blocks):
            return -1
        pt = pos.toPointF()
        for idx in range(len(self._laid_out_blocks) - 1, -1, -1):
            if self._laid_out_blocks[idx]["rect"].contains(pt):
                return idx
        return -1

    def _copy_block_text(self, text: str) -> None:
        if not text:
            return
        QApplication.clipboard().setText(text)
        self._hover_bar.hide()
        self.show_toast("已复制该段✓", 1400)

    def set_overlay_html(self, body_html: str) -> None:
        self._overlay_html = body_html
        doc = (
            "<html><head><style>"
            "body { color: #1D1D1F; font-family: 'Microsoft YaHei UI', sans-serif; font-size: 13.5px; line-height: 1.7; margin: 0; }"
            "p { margin: 3px 0 7px 0; }"
            "code { background: #F2F3F7; padding: 1px 4px; border-radius: 3px; font-family: Consolas, monospace; font-size: 12px; color: #C7254E; }"
            "pre { background: #F5F6FA; border: 1px solid #E5E7EB; padding: 7px; border-radius: 6px; font-family: Consolas, monospace; font-size: 12px; color: #1F2937; white-space: pre-wrap; }"
            "</style></head><body>"
            f"{body_html or '<span style=\"color:#8E8E93;\">正在生成译文…</span>'}"
            "</body></html>"
        )
        self._overlay_browser.setHtml(doc)

    def set_overlay_plain_text(self, text: str) -> None:
        escaped = html.escape(text).replace("\n", "<br>")
        self.set_overlay_html(f"<div>{escaped}</div>")

    def _animate_overlay_alpha(self, target: float) -> None:
        anim = self._overlay_fade_anim
        anim.stop()
        if not self.isVisible() or not self._spatial_blocks or not animations_enabled():
            self._on_overlay_alpha_tick(target)
            return
        anim.setStartValue(self._overlay_alpha)
        anim.setEndValue(target)
        anim.start()

    def _on_overlay_alpha_tick(self, val) -> None:
        self._overlay_alpha = float(val)
        self.update()

    def set_overlay_active(self, active: bool) -> None:
        if not self._allow_overlay:
            return
        if self._overlay_active == active:
            self._sync_overlay_widgets()
            return
        self._overlay_active = active
        self._hovered_block_idx = -1
        self._sync_overlay_widgets()
        if active and not self.isVisible():
            self.show()
        self.overlay_toggled.emit(active)
        self._animate_overlay_alpha(1.0 if active else 0.0)

    def toggle_overlay(self) -> None:
        self.set_overlay_active(not self._overlay_active)

    def copy_image(self) -> None:
        if not self._orig_image.isNull():
            QApplication.clipboard().setImage(self._orig_image)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        cr = self._content_rect()
        crf = QRectF(cr)

        # 1. Silky multi-pass soft floating drop shadow (no harsh boxy edges)
        p.setPen(Qt.PenStyle.NoPen)
        for spread, dy, alpha in (
            (10.0, 4.0, 6),
            (7.5, 3.0, 9),
            (5.0, 2.5, 13),
            (3.0, 1.5, 17),
            (1.5, 1.0, 20),
        ):
            p.setBrush(QColor(15, 23, 42, alpha))
            sr = crf.adjusted(-spread, -spread * 0.6 + dy, spread, spread * 0.8 + dy)
            p.drawRoundedRect(sr, _CARD_RADIUS + spread * 0.4, _CARD_RADIUS + spread * 0.4)

        # 2. Clipped rounded card surface (screenshot + scan beam + spatial translated text)
        clip_path = QPainterPath()
        clip_path.addRoundedRect(crf, _CARD_RADIUS, _CARD_RADIUS)
        p.save()
        p.setClipPath(clip_path)

        p.fillRect(cr, QColor("#FFFFFF"))
        if not self._pixmap.isNull():
            p.drawPixmap(cr, self._pixmap)

        if self._loading:
            # Apple Intelligence inspired soft cool veil + luminous blue-cyan scan sweep
            p.fillRect(cr, QColor(240, 246, 255, 28))
            if self._scan_timer.isActive():
                y_head, beam_h = self._scan_beam(cr)
                grad = QLinearGradient(0.0, y_head - beam_h, 0.0, y_head)
                grad.setColorAt(0.0, QColor(90, 200, 250, 0))
                grad.setColorAt(0.65, QColor(0, 122, 255, 42))
                grad.setColorAt(0.95, QColor(0, 122, 255, 130))
                grad.setColorAt(1.0, QColor(90, 200, 250, 195))
                p.fillRect(QRectF(float(cr.left()), y_head - beam_h, float(cr.width()), beam_h), grad)
                p.setPen(QPen(QColor(0, 122, 255, 215), 1.8))
                p.drawLine(QPoint(cr.left(), int(y_head)), QPoint(cr.right(), int(y_head)))

            # Compact light frosted status pill near bottom center
            pill_txt = f"{self._loading_text}  (Esc)"
            font = QFont("Microsoft YaHei UI", 9, QFont.Weight.DemiBold)
            p.setFont(font)
            fm = QFontMetricsF(font)
            pw = fm.horizontalAdvance(pill_txt) + 22.0
            ph = fm.height() + 10.0
            px = cr.left() + max(6.0, (cr.width() - pw) * 0.5)
            py = cr.top() + max(6.0, cr.height() - ph - 8.0)
            p.setPen(QPen(QColor(0, 122, 255, 86), 1.0))
            p.setBrush(QColor(255, 255, 255, 246))
            p.drawRoundedRect(QRectF(px, py, pw, ph), ph * 0.5, ph * 0.5)
            p.setPen(QColor("#0066D6"))
            p.drawText(QRectF(px, py, pw, ph), Qt.AlignmentFlag.AlignCenter, pill_txt)
        elif self._spatial_blocks and (self._overlay_active or self._overlay_alpha > 0.01):
            alpha_val = max(0.0, min(1.0, self._overlay_alpha))
            p.save()
            p.setOpacity(alpha_val)
            laid = self._compute_spatial_layout()
            for idx, item in enumerate(laid):
                r = item["rect"]
                p.setBrush(item["bg"])
                if idx == self._hovered_block_idx:
                    p.setPen(QPen(QColor(0, 122, 255, 155), 1.2))
                elif item["border"].alpha() > 0:
                    p.setPen(QPen(item["border"], 1.0))
                else:
                    p.setPen(Qt.PenStyle.NoPen)
                p.drawRoundedRect(r, 4.0, 4.0)

                tl: QTextLayout | None = item.get("layout")
                p.setPen(item["fg"])
                if tl is not None:
                    p.save()
                    p.setClipRect(r.adjusted(2.0, 1.0, -2.0, -1.0))
                    tx = r.left() + 4.0
                    if item.get("single_line"):
                        ty = r.top() + max(1.0, (r.height() - item["text_h"]) * 0.5)
                    else:
                        ty = r.top() + 2.0
                    tl.draw(p, QPointF(tx, ty))
                    p.restore()
                else:
                    p.setFont(item["font"])
                    p.drawText(r.adjusted(4.0, 1.0, -4.0, -1.0), Qt.TextFlag.TextWordWrap, item["block"].translated_text)
            p.restore()
        elif self._ocr_mode and self._ocr_tokens:
            tokens = self._compute_ocr_token_rects()
            # Subtle Live Text hover tint on hovered line (when not actively dragging marquee)
            if (
                not self._is_selecting_text
                and 0 <= self._hovered_token_idx < len(tokens)
            ):
                hov_li = tokens[self._hovered_token_idx]["line_idx"]
                line_rects = [t["rect"] for t in tokens if t["line_idx"] == hov_li]
                if line_rects:
                    u = QRectF(line_rects[0])
                    for rr in line_rects[1:]:
                        u = u.united(rr)
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(QColor(0, 122, 255, 18))
                    p.drawRoundedRect(u.adjusted(-2.5, -1.5, 2.5, 1.5), 3.5, 3.5)

            # Merge consecutive selected tokens on the same line into silky continuous Apple-blue highlights
            if self._selected_token_indices:
                by_line: dict[int, list[QRectF]] = {}
                for idx in sorted(self._selected_token_indices):
                    if 0 <= idx < len(tokens):
                        tok = tokens[idx]
                        by_line.setdefault(tok["line_idx"], []).append(tok["rect"])
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(0, 122, 255, 78))
                for line_rects in by_line.values():
                    line_rects.sort(key=lambda rr: rr.left())
                    merged: list[QRectF] = []
                    for rr in line_rects:
                        if merged and rr.left() - merged[-1].right() <= max(18.0, rr.height() * 1.15):
                            merged[-1] = merged[-1].united(rr)
                        else:
                            merged.append(QRectF(rr))
                    for mr in merged:
                        p.drawRoundedRect(mr.adjusted(-1.5, -1.0, 1.5, 1.0), 3.0, 3.0)

            # Live rubber-band marquee while box-selecting
            if self._is_selecting_text and self._marquee_start is not None and self._marquee_end is not None:
                mrect = QRectF(self._marquee_start, self._marquee_end).normalized()
                p.setBrush(QColor(0, 122, 255, 22))
                p.setPen(QPen(QColor(0, 122, 255, 150), 1.2))
                p.drawRoundedRect(mrect, 3.0, 3.0)

        p.restore()

        # 3. Refined 1px hairline border (calm neutral while reading; soft tint on hover/loading/original)
        if self._loading:
            border_pen = QPen(QColor(0, 122, 255, 130), 1.3)
        elif self._hovered_window or self._hovered_bar:
            border_pen = QPen(QColor(0, 122, 255, 92), 1.2)
        elif not self._overlay_active and self._allow_overlay:
            border_pen = QPen(QColor(7, 193, 96, 118), 1.2)
        else:
            border_pen = QPen(QColor(15, 23, 42, 34), 1.0)
        p.setPen(border_pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(crf.adjusted(0.5, 0.5, -0.5, -0.5), _CARD_RADIUS, _CARD_RADIUS)
        p.end()

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        self._layout_cache_key = None
        self._ocr_layout_key = None
        if hasattr(self, "_hover_bar") and self._hover_bar.isVisible():
            self._position_hover_bar()
        super().resizeEvent(event)

    def moveEvent(self, event) -> None:  # type: ignore[override]
        if hasattr(self, "_hover_bar") and self._hover_bar.isVisible():
            self._position_hover_bar()
        super().moveEvent(event)

    def enterEvent(self, event) -> None:  # type: ignore[override]
        self._hover_hide_timer.stop()
        self._hovered_window = True
        self._sync_overlay_widgets()
        self.update()
        super().enterEvent(event)

    def closeEvent(self, event) -> None:  # type: ignore[override]
        stop_window_motion(self)
        self._scan_timer.stop()
        self._toast_timer.stop()
        self._hover_hide_timer.stop()
        self._overlay_fade_anim.stop()
        if hasattr(self, "_hover_bar"):
            self._hover_bar.hide_immediate()
        super().closeEvent(event)
        if event.isAccepted():
            self.closed.emit()

    def showEvent(self, event) -> None:  # type: ignore[override]
        self.visibility_changed.emit(True)
        super().showEvent(event)
        if self._loading and not self._scan_timer.isActive() and animations_enabled():
            self._scan_timer.start()
        if not self._did_entrance:
            self._did_entrance = True
            # Keep 1:1 in-place coordinates exact (dy=0) while adding a soft Apple settle fade
            animate_window_pop_in(self, dy=0, duration=145, start_opacity=0.82)

    def hideEvent(self, event) -> None:  # type: ignore[override]
        self._hover_hide_timer.stop()
        self._scan_timer.stop()
        self._hovered_window = False
        self._hovered_bar = False
        if hasattr(self, "_hover_bar"):
            self._hover_bar.hide_immediate()
        self.visibility_changed.emit(False)
        super().hideEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self._ocr_mode and (event.modifiers() & Qt.KeyboardModifier.ControlModifier):
            if event.key() == Qt.Key.Key_A:
                self.select_all_ocr_text()
                event.accept()
                return
            if event.key() == Qt.Key.Key_C:
                if self._selected_token_indices:
                    self.copy_selected_ocr_text("已复制选中")
                else:
                    self.copy_translation_requested.emit()
                event.accept()
                return
            super().keyPressEvent(event)
        else:
            super().keyPressEvent(event)

    def _handle_middle_click(self, event: QMouseEvent) -> bool:
        if not self._allow_overlay or event.button() != Qt.MouseButton.MiddleButton:
            return False
        event.accept()
        if event.type() == QEvent.Type.MouseButtonRelease:
            self.dismiss_requested.emit()
        return True

    def eventFilter(self, watched, event) -> bool:  # type: ignore[override]
        if event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
            if self._handle_middle_click(event):
                return True
        if event.type() == QEvent.Type.Wheel and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.wheelEvent(event)
            return event.isAccepted()
        return super().eventFilter(watched, event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.angleDelta().y() / 120
        if not delta:
            event.ignore()
            return
        stop_window_motion(self)
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self._pin_opacity = max(0.25, min(1.0, self._pin_opacity + delta * 0.08))
        else:
            screen = QGuiApplication.screenAt(self.content_global_rect().center()) or self.screen()
            avail = screen.availableGeometry()
            reference = self._zoom_reference
            pad_width, pad_height = _SHADOW_L + _SHADOW_R, _SHADOW_T + _SHADOW_B
            fit = min((avail.width() - pad_width) / reference.width(),
                      (avail.height() - pad_height) / reference.height())
            floor = min(1.0, 42 / max(reference.width(), reference.height()))
            factor = 1.12 ** max(-100.0, min(100.0, delta))
            self._zoom = min(fit, max(floor, self._zoom * factor))
            width = max(1, round(reference.width() * self._zoom)) + pad_width
            height = max(1, round(reference.height() * self._zoom)) + pad_height
            center = self.geometry().center()
            x = max(avail.left(), min(center.x() - width // 2, avail.right() - width + 1))
            y = max(avail.top(), min(center.y() - height // 2, avail.bottom() - height + 1))
            self.setGeometry(x, y, width, height)
        self.setWindowOpacity(self._pin_opacity)
        event.accept()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self._handle_middle_click(event):
            return
        if event.button() == Qt.MouseButton.LeftButton:
            gpos = event.globalPosition().toPoint()
            if self._ocr_mode and not (event.modifiers() & Qt.KeyboardModifier.AltModifier):
                self._marquee_start = event.position()
                self._marquee_end = event.position()
                self._is_selecting_text = False
                self._drag_offset = None
                self._drag_start_global = None
                self._is_dragging = False
            else:
                self._drag_start_global = gpos
                self._drag_offset = gpos - self.frameGeometry().topLeft()
                self._is_dragging = False
        elif event.button() == Qt.MouseButton.RightButton:
            self._show_context_menu(event.globalPosition().toPoint())
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._marquee_start is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            pos = event.position()
            if not self._is_selecting_text:
                if (pos - self._marquee_start).manhattanLength() >= 3:
                    self._is_selecting_text = True
                    self._hover_bar.hide_immediate()
            if self._is_selecting_text:
                self._marquee_end = pos
                mrect = QRectF(self._marquee_start, self._marquee_end).normalized().adjusted(-1.5, -1.5, 1.5, 1.5)
                tokens = self._compute_ocr_token_rects()
                self._selected_token_indices = {
                    idx for idx, tok in enumerate(tokens) if tok["rect"].intersects(mrect)
                }
                self.update()
            super().mouseMoveEvent(event)
            return

        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            gpos = event.globalPosition().toPoint()
            if not self._is_dragging and self._drag_start_global is not None:
                if (gpos - self._drag_start_global).manhattanLength() >= 6:
                    self._is_dragging = True
                    self.setCursor(Qt.CursorShape.ClosedHandCursor)
                    self._hover_bar.hide_immediate()
            if self._is_dragging:
                self.move(gpos - self._drag_offset)
        elif self._ocr_mode:
            pt = event.position()
            hit_tok = self._hit_ocr_token(pt)
            if hit_tok != self._hovered_token_idx:
                self._hovered_token_idx = hit_tok
                self.update()
            if hit_tok >= 0:
                self.setCursor(Qt.CursorShape.IBeamCursor)
            elif self._content_rect().contains(pt.toPoint()):
                self.setCursor(Qt.CursorShape.CrossCursor)
            else:
                self.setCursor(Qt.CursorShape.ArrowCursor)
        else:
            hit = self._hit_spatial_block(event.position().toPoint())
            if hit != self._hovered_block_idx:
                self._hovered_block_idx = hit
                if hit >= 0:
                    src = self._laid_out_blocks[hit]["block"].source_text
                    self.setToolTip(f"原文：{src}\n（双击复制此段译文 · 空格切回原图）")
                else:
                    self.setToolTip(self._default_tooltip)
                self.update()
        super().mouseMoveEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            if self._ocr_mode:
                hit_tok = self._hit_ocr_token(event.position())
                if hit_tok >= 0:
                    target_li = self._ocr_tokens[hit_tok]["line_idx"]
                    self._selected_token_indices = {
                        idx for idx, tok in enumerate(self._ocr_tokens) if tok["line_idx"] == target_li
                    }
                    self.update()
                    self.copy_selected_ocr_text("已复制整行")
                    self._sync_overlay_widgets()
                    event.accept()
                    return
            hit = self._hit_spatial_block(event.position().toPoint())
            if hit >= 0:
                self._copy_block_text(self._laid_out_blocks[hit]["block"].translated_text)
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def leaveEvent(self, event) -> None:  # type: ignore[override]
        if self._hovered_block_idx != -1:
            self._hovered_block_idx = -1
            self.setToolTip(self._default_tooltip)
            self.update()
        if self._hovered_token_idx != -1:
            self._hovered_token_idx = -1
            self.update()
        self._hover_hide_timer.start()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._handle_middle_click(event):
            return
        if self._marquee_start is not None:
            was_selecting = self._is_selecting_text
            self._marquee_start = None
            self._marquee_end = None
            self._is_selecting_text = False
            if was_selecting:
                if self._selected_token_indices:
                    self.copy_selected_ocr_text("已复制选中")
                self.update()
                self._sync_overlay_widgets()
            elif self._selected_token_indices:
                self._selected_token_indices.clear()
                self.update()
                self._sync_overlay_widgets()
            super().mouseReleaseEvent(event)
            return

        was_dragging = self._is_dragging
        self._drag_offset = None
        self._drag_start_global = None
        self._is_dragging = False
        self.setCursor(Qt.CursorShape.ArrowCursor)
        if was_dragging:
            self._sync_overlay_widgets()
        super().mouseReleaseEvent(event)

    def _show_context_menu(self, global_pos: QPoint) -> None:
        menu = QMenu(self)
        menu.setStyleSheet(APPLE_MENU_QSS)
        local_pos = self.mapFromGlobal(global_pos)
        if self._ocr_mode:
            if self._selected_token_indices:
                act_sel = QAction("复制选中文字 (Ctrl+C)", menu)
                act_sel.triggered.connect(lambda: self.copy_selected_ocr_text("已复制选中"))
                menu.addAction(act_sel)
            act_all_cp = QAction("复制全部文字", menu)
            act_all_cp.triggered.connect(self.copy_translation_requested)
            menu.addAction(act_all_cp)
            act_sel_all = QAction("全选文字 (Ctrl+A)", menu)
            act_sel_all.triggered.connect(self.select_all_ocr_text)
            menu.addAction(act_sel_all)
            menu.addSeparator()
            if self._show_ai_escalate_btn:
                act_ai_ocr = QAction("用 AI 精提", menu)
                act_ai_ocr.triggered.connect(self.escalate_ai_requested)
                menu.addAction(act_ai_ocr)
            act_exp = QAction("展开详情 / 追问", menu)
            act_exp.triggered.connect(self.expand_card_requested)
            menu.addAction(act_exp)
            menu.addSeparator()
        else:
            hit = self._hit_spatial_block(local_pos)
            if hit >= 0:
                blk_text = self._laid_out_blocks[hit]["block"].translated_text
                act_blk = QAction("复制此段译文", menu)
                act_blk.triggered.connect(lambda _=False, t=blk_text: self._copy_block_text(t))
                menu.addAction(act_blk)
                menu.addSeparator()

        act_copy = QAction("复制截图", menu)
        act_copy.triggered.connect(self.copy_image)
        menu.addAction(act_copy)

        if self._allow_overlay:
            act_ov = QAction("看原图 (空格)" if self._overlay_active else "原位覆盖译文 (空格)", menu)
            act_ov.triggered.connect(self.toggle_overlay)
            menu.addAction(act_ov)
            if self._show_ai_escalate_btn:
                act_ai = QAction("用 AI 精译", menu)
                act_ai.triggered.connect(self.escalate_ai_requested)
                menu.addAction(act_ai)
            act_exp = QAction("展开详情 / 追问", menu)
            act_exp.triggered.connect(self.expand_card_requested)
            menu.addAction(act_exp)
            act_pin = QAction("置顶翻译", menu)
            act_pin.setCheckable(True)
            act_pin.setChecked(self._pinned)
            act_pin.triggered.connect(self.set_always_on_top)
            menu.addAction(act_pin)

        act_hide = QAction("暂时隐藏原图", menu)
        act_hide.triggered.connect(self.hide_requested)
        menu.addAction(act_hide)

        menu.addSeparator()
        close_label = "关闭翻译 (Esc)" if self._allow_overlay else "关闭全部 (Esc)"
        act_close = QAction(close_label, menu)
        act_close.triggered.connect(self.dismiss_requested.emit)
        menu.addAction(act_close)
        menu.exec(global_pos)
