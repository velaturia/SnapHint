from __future__ import annotations

import base64
import html
import re
import time
from dataclasses import replace
from typing import Any

import markdown
from PySide6.QtCore import QBuffer, QEvent, QIODevice, QPoint, QRect, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFontMetrics,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
    QShortcut,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizeGrip,
    QSizePolicy,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ai_client import (
    AIInPlaceTranslateWorker,
    AIStreamWorker,
    build_image_user_message,
    build_images_user_message,
)
from background_tasks import background_tasks
from config import AppConfig, DEFAULT_ANNOTATE_PROMPT, DEFAULT_EXPLAIN_PROMPT, DEFAULT_EXPLAIN_SYSTEM_PROMPT
from local_services import GoogleTranslateWorker, LocalOCRWorker
from pin_overlay import PinnedShotWindow
from ui_motion import (
    FloatingSurface,
    animate_collapsible_panel,
    animate_window_pop_in,
    close_button_icon,
    set_panel_expanded,
    stop_window_motion,
)

_FENCE_RE = re.compile(r"```([a-zA-Z0-9_+#.-]*)\r?\n(.*?)```", re.DOTALL)
_CODE_PLACEHOLDER = re.compile(r"<p>(@@SNAPAI_CODE_BLOCK_\d+@@)</p>|(@@SNAPAI_CODE_BLOCK_\d+@@)")
_SUGGEST_RE = re.compile(r"^<<<[ \t]*SUGGEST[ \t]*:[ \t]*(.*?)>>>[ \t]*$", re.IGNORECASE)
_PARTIAL_SUGGEST_RE = re.compile(r"^<<<[ \t]*SUGGEST[ \t]*:", re.IGNORECASE)


def _extract_suggestions(raw_text: str) -> tuple[str, list[str]]:
    """Read only the final standalone metadata line outside Markdown code."""
    text = raw_text.rstrip()
    prefix, _, tail = text.rpartition("\n")
    match = _SUGGEST_RE.fullmatch(tail)
    if match is None or _inside_fence(prefix):
        return text, []
    suggestions = []
    for part in re.split(r"[|｜]", match.group(1)):
        item = part.strip(" \t·•-—\"'「」《》")
        if 2 <= len(item) <= 18 and item not in suggestions:
            suggestions.append(item)
    return prefix.rstrip(), suggestions[:3]


def _inside_fence(text: str) -> bool:
    fence = ""
    for match in _STREAM_FENCE_LINES.finditer(text):
        marker, suffix = match.groups()
        if not fence:
            fence = marker
        elif marker.startswith(fence) and not suffix.strip():
            fence = ""
    return bool(fence)


def _stream_suggestion_start(text: str, start: int = 0) -> int:
    end = len(text.rstrip())
    tail_start = text.rfind("\n", 0, end) + 1
    if tail_start < start or not _PARTIAL_SUGGEST_RE.match(text, tail_start):
        return -1
    return -1 if _inside_fence(text[:tail_start]) else tail_start


def _strip_partial_suggest(text: str) -> str:
    idx = _stream_suggestion_start(text)
    return text[:idx].rstrip() if idx >= 0 else text.rstrip()


_STREAM_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_STREAM_FENCE_LINES = re.compile(_STREAM_FENCE.pattern, re.MULTILINE)
_STREAM_CONTINUATION = re.compile(r"^(?:\s|>|[-+*]\s|\d+[.)]\s)")


class _MarkdownBoundaries:
    def __init__(self, start: int = 0) -> None:
        self._line_start = start
        self._searched_to = start
        self._blank = False
        self._fence = ""

    def advance(self, text: str, end: int) -> int:
        """Find a blank-line boundary before an independent Markdown block."""
        cut = 0
        while self._line_start < end:
            newline = text.find("\n", self._searched_to, end)
            complete = newline >= 0
            stop = newline if complete else end
            if self._blank and not self._fence:
                # Inspect only the start of a developing line. Its first few
                # characters may still become a list marker in the next delta.
                head = text[self._line_start:min(stop, self._line_start + 32)]
                if head and (complete or len(head) >= 12) and not _STREAM_CONTINUATION.match(head):
                    cut = self._line_start
            if not complete:
                self._searched_to = end
                break

            first = text[self._line_start:self._line_start + 4]
            if "`" in first or "~" in first:
                match = _STREAM_FENCE.match(text[self._line_start:stop].rstrip("\r"))
                if match:
                    ticks, suffix = match.groups()
                    if not self._fence:
                        self._fence = ticks
                    elif ticks.startswith(self._fence) and not suffix.strip():
                        self._fence = ""
            self._blank = not text[self._line_start:stop].strip()
            self._line_start = self._searched_to = newline + 1
        return cut


_DOC_CSS = """
    body { margin: 0; }
    body, .ans { color: #1D1D1F; font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif; font-size: 14px; line-height: 1.52; }
    .ans { margin-bottom: 10px; }
    p { margin: 2px 0 8px 0; }
    h1, h2, h3, h4 { color: #111827; margin: 10px 0 5px 0; font-weight: 700; }
    h1 { font-size: 18px; }
    h2 { font-size: 16px; }
    h3 { font-size: 15px; }
    ul, ol { margin: 4px 0 8px 0; padding-left: 18px; }
    li { margin: 2px 0; }
    blockquote { background: #F6F7FA; margin: 6px 0; padding: 6px 10px; color: #4B5563; }
    code { background: #F2F3F7; padding: 1px 4px; font-family: Consolas, "Cascadia Mono", monospace; font-size: 12px; color: #C7254E; }
    .codewrap { border: 1px solid #E2E5EC; margin: 7px 0 10px 0; background: #F8F9FB; }
    .codehdr { background: #EFF1F5; border-bottom: 1px solid #E2E5EC; }
    .codelang { color: #6B7280; font-family: Consolas, monospace; font-size: 11px; padding: 4px 8px; }
    .copybtn { color: #007AFF; text-decoration: none; font-size: 11px; font-weight: 600; font-family: "Microsoft YaHei UI"; }
    .codebody { margin: 0; padding: 8px 10px; font-family: Consolas, "Cascadia Mono", monospace; font-size: 12px; color: #1F2937; white-space: pre-wrap; background: #F8F9FB; }
    .codebody code { background: transparent; padding: 0; color: #1F2937; }
    table.mdtbl { border-collapse: collapse; margin: 7px 0; width: 100%; }
    th { background: #F5F6FA; color: #374151; font-weight: 600; border: 1px solid #E2E5EC; padding: 5px 9px; text-align: left; }
    td { border: 1px solid #E2E5EC; padding: 5px 9px; }
    table.callout td, table.codecard td, table.codehdr td, table.ububble td { border: none; }
    a { color: #007AFF; text-decoration: none; }
"""


class _CornerGrip(QSizeGrip):
    """Subtle macOS-style diagonal corner resize handle."""

    started = Signal()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.started.emit()
        super().mousePressEvent(event)

    def paintEvent(self, _event) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor("#C7C7CC"), 1.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        w, h = self.width(), self.height()
        p.drawLine(w - 10, h - 3, w - 3, h - 10)
        p.drawLine(w - 6, h - 3, w - 3, h - 6)
        p.end()


def _close_open_fence(md_text: str) -> str:
    if md_text.count("```") % 2 == 1:
        return md_text + ("" if md_text.endswith("\n") else "\n") + "```"
    return md_text


def _with_inline_citations(
    text: str, offsets: list[tuple[int, str]], sources: list[tuple[str, str]],
) -> str:
    """Place links at safe line boundaries and leave the copyable answer unchanged."""
    numbers = {url: number for number, (_, url) in enumerate(sources, 1)}
    by_line: dict[int, list[str]] = {}
    for end, url in offsets:
        if url not in numbers or not 0 < end <= len(text):
            continue
        start = text.rfind("\n", 0, end) + 1
        stop = text.find("\n", end)
        if stop == -1:
            stop = len(text)
        line = text[start:stop].strip()
        if not line or "|" in line or _STREAM_FENCE.match(line) or _inside_fence(text[:start]):
            continue
        links = by_line.setdefault(stop, [])
        if url not in links:
            links.append(url)

    for stop, links in sorted(by_line.items(), reverse=True):
        anchors = " ".join(
            f"<a href='{html.escape(url, quote=True)}' style='color:#0066D6;'>[{numbers[url]}]</a>"
            for url in links
        )
        text = f"{text[:stop]} {anchors}{text[stop:]}"
    return text


def _md_to_html_with_copy_blocks(md_text: str, code_blocks: list[str]) -> str:
    """Render Markdown while replacing fenced code blocks with one-click copyable styled cards."""
    placeholders: dict[str, str] = {}

    def _replace(match: re.Match[str]) -> str:
        lang = (match.group(1) or "text").strip()
        code_raw = match.group(2).rstrip("\r\n")
        idx = len(code_blocks)
        code_blocks.append(code_raw)
        token = f"@@SNAPAI_CODE_BLOCK_{idx}@@"
        esc_lang = html.escape(lang)
        esc_code = html.escape(code_raw)
        placeholders[token] = (
            f"<table class='codecard' width='100%' cellspacing='0' cellpadding='0' "
            f"style='border:1px solid #E2E5EC; background:#F8F9FB; margin:6px 0 9px 0;'>"
            f"<tr style='background:#EFF1F5;'>"
            f"<td style='padding:4px 9px; color:#6B7280; font-family:Consolas,monospace; font-size:11px;'>{esc_lang}</td>"
            f"<td align='right' style='padding:4px 9px;'><a class='copybtn' href='copy://block/{idx}'>复制代码</a></td>"
            f"</tr>"
            f"<tr><td colspan='2' style='padding:8px 10px; background:#F8F9FB;'>"
            f"<pre style='margin:0; font-family:Consolas,monospace; font-size:12px; color:#1F2937; white-space:pre-wrap;'>{esc_code}</pre>"
            f"</td></tr></table>"
        )
        return f"\n\n{token}\n\n"

    substituted = _FENCE_RE.sub(_replace, md_text)
    rendered = markdown.markdown(
        substituted,
        extensions=["tables", "nl2br"],
    )
    if not placeholders:
        return rendered
    return _CODE_PLACEHOLDER.sub(lambda match: placeholders.get(match.group(1) or match.group(2), match[0]), rendered)


def _image_thumb_data_url(img: QImage, max_w: int = 160, max_h: int = 108) -> str:
    if img.isNull():
        return ""
    scaled = img.scaled(
        max_w,
        max_h,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    scaled.save(buf, "PNG")
    b64 = base64.b64encode(bytes(buf.data())).decode("ascii")
    return f"data:image/png;base64,{b64}"


_MAX_FOLLOWUP_IMAGES = 3


class ResultPopup(FloatingSurface):
    closed = Signal(object)
    followup_capture_requested = Signal(object)

    def __init__(
        self,
        cfg: AppConfig,
        screenshot: QImage,
        mode: str,
        anchor_rect: QRect,
        custom_prompt: str = "",
        has_focus_annotations: bool = False,
        pin_window: PinnedShotWindow | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._cfg = cfg
        self._screenshot = screenshot
        self._mode = mode  # "translate" | "ocr" | "annotate" | "ask"
        self._custom_prompt = custom_prompt.strip()
        self._has_focus_annotations = has_focus_annotations
        self._pin_window = pin_window

        # Fast local/Google defaults for translate & ocr; one-click escalation to AI anytime
        if mode == "translate" and cfg.translate_engine == "google":
            self._using_ai = False
        elif mode == "ocr" and cfg.ocr_engine == "local":
            self._using_ai = False
        else:
            self._using_ai = True

        # Per-task smart thinking default: instant (off) for translate/ocr, configured (low) for reasoning
        if mode in ("translate", "ocr"):
            self._thinking_effort = "off"
        else:
            self._thinking_effort = cfg.thinking_effort
        self._active_model = cfg.model

        self._pinned = True
        self._did_entrance = False
        self._drag_offset: QPoint | None = None
        self._show_reasoning = False
        self._show_source_ocr = False
        self._local_source_ocr = ""
        self._user_resized = False
        self._req_started_at = 0.0

        self._messages: list[dict[str, Any]] = []
        self._turns: list[dict[str, Any]] = []
        self._pending_images: list[QImage] = []
        self._code_blocks: list[str] = []
        self._streaming_content = ""
        self._streaming_reasoning = ""
        self._is_streaming = False
        self._enable_web_search = False
        self._last_assistant_text = ""
        self._last_translation = ""
        self._worker: AIStreamWorker | None = None
        self._local_worker: LocalOCRWorker | GoogleTranslateWorker | AIInPlaceTranslateWorker | None = None
        self._stream_anchor: int | None = None
        self._stream_answer_start = 0
        self._committed_code_count = 0
        self._stream_md_offset = 0
        self._stream_plain_offset: int | None = None
        self._stream_plain_boundaries: _MarkdownBoundaries | None = None
        self._stream_reason_end: int | None = None
        self._stream_reason_offset = 0
        self._overlay_sync = mode == "translate" and pin_window is not None
        self._overlay_preview_html = ""
        self._tail_waiting_for_selection = False
        # For normal-sized translate captures (Google & AI) and local OCR captures, stay in-place on the
        # pinned shot (Live Text box-selection for OCR, in-place overlay for translate); card only reveals on Expand or error.
        self._defer_card = (
            (mode == "translate" or (mode == "ocr" and not self._using_ai))
            and pin_window is not None
            and not pin_window.is_huge_capture
        )

        self._apply_window_flags()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        screen = QGuiApplication.screenAt(anchor_rect.center()) or QGuiApplication.primaryScreen()
        available = screen.availableGeometry()
        initial_height = 448 if mode in ("explain", "annotate", "ask") else 380
        self.resize(min(592, available.width() - 32), min(initial_height, available.height() - 32))
        self.setMinimumSize(380, 236)

        self._build_ui()
        self._wire_pin_window()
        self._position_near(anchor_rect)

        self._render_timer = QTimer(self)
        self._render_timer.setInterval(45)
        self._render_timer.setSingleShot(True)
        self._render_timer.timeout.connect(self._on_render_tick)

        self._dispatch_initial_prompt()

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

    def _set_send_btn_mode(self, stopping: bool) -> None:
        self._btn_send.setText("停止" if stopping else "发送")
        self._btn_send.setProperty("stopping", stopping)
        self._btn_send.style().unpolish(self._btn_send)
        self._btn_send.style().polish(self._btn_send)
        if hasattr(self, "_btn_attach"):
            self._btn_attach.setEnabled(not stopping)

    @property
    def pin_window(self) -> PinnedShotWindow | None:
        return self._pin_window

    def focus_followup_input(self) -> None:
        self._input.setFocus()

    def attach_followup_image(self, image: QImage) -> bool:
        if image.isNull():
            return False
        if len(self._pending_images) >= _MAX_FOLLOWUP_IMAGES:
            self._pending_images.pop(0)
        self._pending_images.append(image.copy())
        self._refresh_attach_bar()
        self._input.setFocus()
        return True

    def _remove_pending_image(self, index: int) -> None:
        if 0 <= index < len(self._pending_images):
            self._pending_images.pop(index)
            self._refresh_attach_bar()

    def _refresh_attach_bar(self) -> None:
        while self._attach_lay.count():
            item = self._attach_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        if not self._pending_images:
            self._attach_bar.hide()
            return
        for idx, img in enumerate(self._pending_images):
            pill = QFrame()
            pill.setObjectName("AttachPill")
            p_lay = QHBoxLayout(pill)
            p_lay.setContentsMargins(4, 3, 4, 3)
            p_lay.setSpacing(4)
            thumb = QLabel()
            pm = QPixmap.fromImage(
                img.scaled(48, 32, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            )
            thumb.setPixmap(pm)
            thumb.setFixedSize(pm.size())
            p_lay.addWidget(thumb)
            btn_rm = QPushButton("×")
            btn_rm.setObjectName("AttachRemoveBtn")
            btn_rm.setFixedSize(18, 18)
            btn_rm.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_rm.setToolTip("移除这张附加截图")
            btn_rm.clicked.connect(lambda _=False, i=idx: self._remove_pending_image(i))
            p_lay.addWidget(btn_rm)
            self._attach_lay.addWidget(pill)
        hint = QLabel(f"已附 {len(self._pending_images)} 张新截图")
        hint.setObjectName("AttachHint")
        self._attach_lay.addWidget(hint)
        self._attach_lay.addStretch(1)
        self._attach_bar.show()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 10, 12, 14)

        self._card = QFrame()
        self._card.setObjectName("Card")
        outer.addWidget(self._card)

        lay = QVBoxLayout(self._card)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # ── 1. Clean macOS-style header bar ───────────────────────────────
        header_bar = QFrame()
        header_bar.setObjectName("HeaderBar")
        header = QHBoxLayout(header_bar)
        header.setContentsMargins(19, 12, 13, 11)
        header.setSpacing(7)

        self._title_lbl = QLabel("")
        self._title_lbl.setObjectName("TitleLbl")
        header.addWidget(self._title_lbl)

        self._engine_badge = QLabel("")
        self._engine_badge.setObjectName("EngineBadge")
        header.addWidget(self._engine_badge)

        header.addStretch(1)

        # One-click escalation pill when using Google Translate / local OCR
        ai_btn_label = "AI 精译" if self._mode == "translate" else "AI 精提"
        self._btn_use_ai = QPushButton(ai_btn_label)
        self._btn_use_ai.setObjectName("AccentBtn")
        self._btn_use_ai.setToolTip("不满意当前结果？一键改用 AI 模型直接识图处理")
        self._btn_use_ai.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_use_ai.clicked.connect(self._escalate_to_ai)
        header.addWidget(self._btn_use_ai)

        self._btn_copy = self._header_btn("复制", "复制当前内容 (Ctrl+C)")
        self._btn_copy.clicked.connect(self._copy_latest)
        header.addWidget(self._btn_copy)

        self._btn_pin = self._header_btn("置顶", "切换窗口置顶", checkable=True)
        self._btn_pin.setChecked(True)
        self._btn_pin.clicked.connect(self._toggle_pin)
        header.addWidget(self._btn_pin)

        self._btn_close = QPushButton()
        self._btn_close.setIcon(close_button_icon())
        self._btn_close.setAccessibleName("关闭结果")
        self._btn_close.setObjectName("CloseBtn")
        self._btn_close.setToolTip("关闭全部 (Esc)")
        self._btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_close.setFixedSize(30, 30)
        self._btn_close.clicked.connect(self.close)
        header.addWidget(self._btn_close)
        self._close_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._close_shortcut.setAutoRepeat(False)
        self._close_shortcut.activated.connect(self.close)

        lay.addWidget(header_bar)

        # ── 2. Slim meta strip (status + secondary view toggles) ──────────
        meta_bar = QFrame()
        meta_bar.setObjectName("MetaBar")
        status_row = QHBoxLayout(meta_bar)
        status_row.setContentsMargins(19, 6, 15, 6)
        status_row.setSpacing(6)

        self._status_lbl = QLabel("准备就绪")
        self._status_lbl.setObjectName("StatusLbl")
        self._status_lbl.setMinimumWidth(0)
        self._status_lbl.setWordWrap(True)
        status_row.addWidget(self._status_lbl, 1)
        self._btn_retry = self._meta_chip("重试", "重新发送上一条请求")
        self._btn_retry.clicked.connect(self._retry_last)
        self._btn_retry.hide()
        status_row.addWidget(self._btn_retry)

        # Show/hide linked pinned original screenshot
        self._btn_orig = self._meta_chip("原图", "显示或隐藏原位贴图", checkable=True)
        self._btn_orig.clicked.connect(self._toggle_pin_image)
        if self._pin_window is None:
            self._btn_orig.hide()
        status_row.addWidget(self._btn_orig)

        # Translate-only: in-place translation overlay directly over the pinned screenshot
        self._btn_overlay = self._meta_chip("盖图", "原位覆盖译文 / 看原图 (空格切换)", checkable=True)
        self._btn_overlay.clicked.connect(self._toggle_trans_overlay)
        if self._mode != "translate" or self._pin_window is None:
            self._btn_overlay.hide()
        status_row.addWidget(self._btn_overlay)

        self._btn_src_ocr = self._meta_chip("原文", "展开或收起本地识别原文", checkable=True)
        self._btn_src_ocr.clicked.connect(self._toggle_source_ocr)
        self._btn_src_ocr.hide()
        status_row.addWidget(self._btn_src_ocr)

        self._btn_reason = self._meta_chip("思考", "展开或收起思考过程", checkable=True)
        self._btn_reason.clicked.connect(self._toggle_reasoning)
        self._btn_reason.hide()
        status_row.addWidget(self._btn_reason)

        lay.addWidget(meta_bar)

        # ── 3. Seamless light reading area ────────────────────────────────
        self._browser = QTextBrowser()
        self._browser.setObjectName("OutputBrowser")
        self._browser.setAccessibleName("识别结果和对话")
        self._browser.setOpenExternalLinks(False)
        self._browser.setOpenLinks(False)
        if self._mode == "translate":
            self._browser.installEventFilter(self)
        # Keep the text width fixed as the reply grows past the viewport.
        self._browser.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self._browser.anchorClicked.connect(self._on_anchor_clicked)
        self._browser.selectionChanged.connect(self._resume_tail_render)
        self._browser.document().setDefaultStyleSheet(_DOC_CSS)
        self._browser.document().setUndoRedoEnabled(False)
        lay.addWidget(self._browser, 1)

        # ── 3.5 One-click contextual follow-up chips (no typing needed) ───
        self._suggest_bar = QFrame()
        self._suggest_bar.setObjectName("SuggestBar")
        self._suggest_bar.setMinimumWidth(0)
        self._suggest_bar.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._suggest_lay = QHBoxLayout(self._suggest_bar)
        self._suggest_lay.setContentsMargins(19, 3, 19, 10)
        self._suggest_lay.setSpacing(6)
        self._suggest_bar.hide()
        lay.addWidget(self._suggest_bar)

        # ── 3.8 Pending follow-up screenshot strip ───────────────────────
        self._attach_bar = QFrame()
        self._attach_bar.setObjectName("AttachBar")
        self._attach_lay = QHBoxLayout(self._attach_bar)
        self._attach_lay.setContentsMargins(15, 6, 15, 4)
        self._attach_lay.setSpacing(6)
        self._attach_bar.hide()
        lay.addWidget(self._attach_bar)

        # ── 4. Quiet optional follow-up footer ────────────────────────────
        footer_bar = QFrame()
        footer_bar.setObjectName("FooterBar")
        foot = QHBoxLayout(footer_bar)
        foot.setContentsMargins(15, 11, 10, 11)
        foot.setSpacing(7)

        self._btn_attach = QPushButton("补图")
        self._btn_attach.setObjectName("AttachBtn")
        self._btn_attach.setAccessibleName("截取新图追问")
        self._btn_attach.setToolTip("截取新图追加到当前对话（也可在输入框按 Ctrl+V 贴图）")
        self._btn_attach.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_attach.clicked.connect(lambda: self.followup_capture_requested.emit(self))
        foot.addWidget(self._btn_attach)

        self._input = QLineEdit()
        self._input.setObjectName("FollowInput")
        self._input.setPlaceholderText("继续问，或点左侧补图 / Ctrl+V 贴新图…")
        self._input.setAccessibleName("追问输入框")
        self._input.installEventFilter(self)
        self._input.returnPressed.connect(self._on_send_clicked)
        foot.addWidget(self._input, 1)

        self._btn_send = QPushButton("发送")
        self._btn_send.setObjectName("SendBtn")
        self._btn_send.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_send.clicked.connect(self._on_send_clicked)
        foot.addWidget(self._btn_send)

        grip = _CornerGrip(self)
        grip.setFixedSize(18, 18)
        grip.started.connect(self._mark_user_resize)
        foot.addWidget(grip, 0, Qt.AlignmentFlag.AlignBottom)

        lay.addWidget(footer_bar)

        self.setStyleSheet(
            """
            QFrame#Card {
                background-color: #FFFFFF;
                border: 1px solid rgba(15, 23, 42, 24);
                border-radius: 18px;
            }
            QFrame#HeaderBar {
                background-color: #FFFFFF;
                border-top-left-radius: 17px;
                border-top-right-radius: 17px;
                border-bottom: 1px solid rgba(15, 23, 42, 14);
            }
            QLabel#TitleLbl {
                color: #1D1D1F;
                font-family: "Microsoft YaHei UI", "Segoe UI";
                font-size: 18px;
                font-weight: 700;
            }
            QLabel#EngineBadge {
                border-radius: 6px;
                padding: 2px 7px;
                font-family: "Microsoft YaHei UI", "Segoe UI";
                font-size: 10.5px;
                font-weight: 600;
            }
            QFrame#MetaBar {
                background-color: #F5F7FB;
                border-bottom: 1px solid rgba(15, 23, 42, 12);
            }
            QLabel#StatusLbl {
                color: #6E6E73;
                font-family: "Microsoft YaHei UI", "Segoe UI";
                font-size: 11px;
            }
            QFrame#EffortWrap {
                background: #EFEFF4;
                border-radius: 8px;
                border: none;
            }
            QPushButton#EffortBtn {
                background: transparent;
                color: #6E6E73;
                border: 1px solid transparent;
                border-radius: 6px;
                font-family: "Microsoft YaHei UI";
                font-size: 11px;
            }
            QPushButton#EffortBtn:hover {
                color: #1D1D1F;
            }
            QPushButton#EffortBtn:checked {
                background: #FFFFFF;
                color: #1D1D1F;
                border: 1px solid rgba(15, 23, 42, 18);
                font-weight: 600;
            }
            QPushButton#HeaderBtn {
                background: transparent;
                color: #48484A;
                border: 1px solid transparent;
                border-radius: 7px;
                padding: 5px 9px;
                font-family: "Microsoft YaHei UI";
                font-size: 11.5px;
            }
            QPushButton#HeaderBtn:hover {
                background: rgba(15, 23, 42, 12);
                color: #1D1D1F;
            }
            QPushButton#HeaderBtn:pressed {
                background: rgba(15, 23, 42, 20);
            }
            QPushButton#HeaderBtn:checked {
                background: rgba(0, 122, 255, 20);
                border-color: rgba(0, 122, 255, 65);
                color: #0066D6;
                font-weight: 600;
            }
            QPushButton#CloseBtn {
                background: transparent;
                color: #8E8E93;
                border: none;
                border-radius: 8px;
                font-family: "Segoe UI", "Microsoft YaHei UI";
                font-size: 12px;
            }
            QPushButton#CloseBtn:hover {
                background: rgba(255, 59, 48, 22);
                color: #FF3B30;
            }
            QPushButton#AccentBtn {
                background: rgba(0, 122, 255, 18);
                color: #0066D6;
                border: 1px solid rgba(0, 122, 255, 68);
                border-radius: 8px;
                padding: 5px 11px;
                font-family: "Microsoft YaHei UI";
                font-size: 11.5px;
                font-weight: 600;
            }
            QPushButton#AccentBtn:hover {
                background: #007AFF;
                border-color: #007AFF;
                color: #FFFFFF;
            }
            QPushButton#MetaChip {
                background: transparent;
                color: #6E6E73;
                border: 1px solid transparent;
                border-radius: 6px;
                padding: 1px 7px;
                font-family: "Microsoft YaHei UI";
                font-size: 11px;
            }
            QPushButton#MetaChip:hover {
                background: rgba(15, 23, 42, 10);
                color: #1D1D1F;
            }
            QPushButton#MetaChip:checked {
                background: rgba(0, 122, 255, 18);
                border-color: rgba(0, 122, 255, 58);
                color: #0066D6;
                font-weight: 600;
            }
            QTextBrowser#OutputBrowser {
                background: #FFFFFF;
                border: none;
                padding: 16px 20px;
                color: #1D1D1F;
                selection-background-color: #CCE4FF;
                selection-color: #1D1D1F;
                font-family: "Microsoft YaHei UI", "Segoe UI";
                font-size: 14px;
            }
            QTextBrowser#OutputBrowser QScrollBar:vertical {
                background: transparent;
                width: 6px;
                margin: 4px 2px 4px 0;
            }
            QTextBrowser#OutputBrowser QScrollBar::handle:vertical {
                background: rgba(15, 23, 42, 32);
                border-radius: 3px;
                min-height: 24px;
            }
            QTextBrowser#OutputBrowser QScrollBar::handle:vertical:hover {
                background: rgba(15, 23, 42, 62);
            }
            QTextBrowser#OutputBrowser QScrollBar::add-line:vertical,
            QTextBrowser#OutputBrowser QScrollBar::sub-line:vertical,
            QTextBrowser#OutputBrowser QScrollBar::add-page:vertical,
            QTextBrowser#OutputBrowser QScrollBar::sub-page:vertical {
                background: transparent;
                height: 0px;
            }
            QFrame#SuggestBar {
                background: #FFFFFF;
            }
            QPushButton#SuggestChip {
                background: #F2F2F7;
                color: #3A3A3C;
                border: 1px solid rgba(15, 23, 42, 14);
                border-radius: 13px;
                padding: 4px 12px;
                font-family: "Microsoft YaHei UI";
                font-size: 11.5px;
            }
            QPushButton#SuggestChip:hover {
                background: #EAF3FF;
                border-color: rgba(0, 122, 255, 85);
                color: #0066D6;
            }
            QFrame#AttachBar {
                background-color: #F8F8FA;
                border-top: 1px solid rgba(15, 23, 42, 10);
            }
            QFrame#AttachPill {
                background: #FFFFFF;
                border: 1px solid rgba(15, 23, 42, 22);
                border-radius: 8px;
            }
            QPushButton#AttachRemoveBtn {
                background: transparent;
                color: #8E8E93;
                border: none;
                border-radius: 9px;
                font-size: 12px;
                padding: 0px;
            }
            QPushButton#AttachRemoveBtn:hover {
                background: rgba(255, 59, 48, 22);
                color: #FF3B30;
            }
            QLabel#AttachHint {
                color: #6E6E73;
                font-family: "Microsoft YaHei UI";
                font-size: 11px;
            }
            QPushButton#AttachBtn {
                background: #FFFFFF;
                color: #3A3A3C;
                border: 1px solid rgba(15, 23, 42, 24);
                border-radius: 10px;
                padding: 7px 11px;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
            }
            QPushButton#AttachBtn:hover {
                background: #EAF3FF;
                border-color: rgba(0, 122, 255, 85);
                color: #0066D6;
            }
            QPushButton#AttachBtn:disabled {
                color: #AEAEB2;
                background: #F2F2F7;
            }
            QFrame#FooterBar {
                background-color: #F8F8FA;
                border-top: 1px solid rgba(15, 23, 42, 12);
                border-bottom-left-radius: 17px;
                border-bottom-right-radius: 17px;
            }
            QLineEdit#FollowInput {
                background: #FFFFFF;
                border: 1px solid rgba(15, 23, 42, 24);
                border-radius: 10px;
                padding: 7px 12px;
                color: #1D1D1F;
                font-family: "Microsoft YaHei UI";
                font-size: 12.5px;
            }
            QLineEdit#FollowInput:focus {
                border: 1.5px solid #007AFF;
            }
            QPushButton#SendBtn {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #2277EC, stop:1 #1268E8);
                color: #FFFFFF;
                border: none;
                border-radius: 10px;
                padding: 8px 18px;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton#SendBtn:hover {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #0B78F0, stop:1 #0066D6);
            }
            QPushButton#SendBtn:pressed { background: #005BBF; }
            QPushButton#SendBtn[stopping="true"] {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #FF453A, stop:1 #FF3B30);
            }
            QPushButton#SendBtn[stopping="true"]:hover { background: #E03127; }
            """
        )
        self._sync_engine_ui()

    def _sync_engine_ui(self) -> None:
        if self._mode == "translate":
            title, badge = ("翻译", "精译" if self._using_ai else "Google")
            badge_bg, badge_fg = "rgba(0, 122, 255, 18)", "#0066D6"
        elif self._mode == "ocr":
            title, badge = ("提取文字", "精提" if self._using_ai else "本地")
            badge_bg, badge_fg = "rgba(217, 119, 6, 22)", "#B45309"
        elif self._mode == "annotate":
            title, badge = ("标注解惑", "")
            badge_bg = badge_fg = ""
        else:
            title, badge = ("解惑", "")
            badge_bg = badge_fg = ""

        self._title_lbl.setText(title)
        if badge:
            self._engine_badge.setText(badge)
            self._engine_badge.setStyleSheet(f"background: {badge_bg}; color: {badge_fg};")
            self._engine_badge.show()
        else:
            self._engine_badge.hide()

        can_escalate = (not self._using_ai) and self._mode in ("translate", "ocr")
        self._btn_use_ai.setVisible(can_escalate)
        if self._pin_window is not None:
            self._pin_window.set_ai_escalate_visible(not self._using_ai)
        if self._using_ai and self._mode != "translate":
            self._btn_src_ocr.hide()
            self._show_source_ocr = False

    def _set_suggestions(self, items: list[str], *, follow_bottom: bool = False) -> None:
        while self._suggest_lay.count():
            child = self._suggest_lay.takeAt(0)
            w = child.widget()
            if w is not None:
                w.deleteLater()
        if not items:
            set_panel_expanded(self._suggest_bar, False)
            return
        chips = items[:3]
        # Cap chip labels to the current card width so showing suggestions never widens the window.
        inner_w = max(240, self.width() - 24 - 38 - 6 * max(0, len(chips) - 1))
        per_chip_text_w = max(56, inner_w // len(chips) - 28)
        for text in chips:
            btn = QPushButton()
            btn.setObjectName("SuggestChip")
            btn.ensurePolished()
            fm = QFontMetrics(btn.font())
            label = fm.elidedText(text, Qt.TextElideMode.ElideRight, per_chip_text_w)
            btn.setText(label)
            btn.setToolTip(text)
            btn.setMinimumWidth(0)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, q=text: self._on_suggest_clicked(q))
            self._suggest_lay.addWidget(btn)
        self._suggest_lay.addStretch(1)
        if self.isVisible():
            on_step = None
            if follow_bottom:
                def _pin_bottom() -> None:
                    bar = self._browser.verticalScrollBar()
                    bar.setValue(bar.maximum())
                on_step = _pin_bottom
            animate_collapsible_panel(self._suggest_bar, True, duration=150, on_step=on_step)
        else:
            set_panel_expanded(self._suggest_bar, True)

    def _on_suggest_clicked(self, question: str) -> None:
        if self._is_streaming:
            return
        self._set_suggestions([])
        self._active_model = self._cfg.followup_model or self._cfg.model
        self._thinking_effort = self._cfg.followup_thinking_effort
        self._enable_web_search = self._cfg.followup_web_search
        prompt = (
            f"继续结合这张截图，简明回答：{question}\n"
            "要求：先用 1 句话给核心结论，再补 2–3 条短要点，不要寒暄，公式用 Unicode 不用 LaTeX；"
            "末尾另起一行附 2 个极短延伸问题（每个 4–10 字），格式 <<<SUGGEST: 问题1 | 问题2>>>"
        )
        self._send_prompt(prompt, display_user_text=question)

    def _header_btn(self, text: str, tooltip: str, checkable: bool = False) -> QPushButton:
        b = QPushButton(text)
        b.setObjectName("HeaderBtn")
        b.setToolTip(tooltip)
        b.setCheckable(checkable)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        return b

    def _meta_chip(self, text: str, tooltip: str, checkable: bool = False) -> QPushButton:
        b = QPushButton(text)
        b.setObjectName("MetaChip")
        b.setToolTip(tooltip)
        b.setCheckable(checkable)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        return b

    @property
    def is_deferred_hidden(self) -> bool:
        return self._defer_card and not self.isVisible()

    def reveal_card(self) -> None:
        self._defer_card = False
        if not self.isVisible():
            self._fit_height_before_show()
        if self._pin_window is not None and self._pin_window.isVisible():
            self._position_near(self._pin_window.content_global_rect())
        if not self.isVisible():
            self.show()
        self.raise_()
        self.activateWindow()

    def _reveal_and_escalate_ai(self) -> None:
        self.reveal_card()
        self._escalate_to_ai()

    def _copy_from_pin(self) -> None:
        if self._mode == "translate":
            if not self._last_translation:
                return
            QApplication.clipboard().setText(self._last_translation)
        else:
            self._copy_latest()
        if self._pin_window is not None:
            msg = "已复制全部文字✓" if self._mode == "ocr" else "已复制全部译文✓"
            self._pin_window.show_toast(msg, 1400)

    def _wire_pin_window(self) -> None:
        if self._pin_window is None:
            return
        self._pin_window.dismiss_requested.connect(self.close)
        self._pin_window.hide_requested.connect(self._hide_pin_image)
        self._pin_window.closed.connect(self._on_pin_closed)
        self._pin_window.always_on_top_changed.connect(self._toggle_pin)
        self._pin_window.overlay_toggled.connect(self._on_pin_overlay_toggled)
        self._pin_window.visibility_changed.connect(self._on_pin_visibility_changed)
        self._pin_window.expand_card_requested.connect(self.reveal_card)
        self._pin_window.escalate_ai_requested.connect(self._escalate_to_ai)
        self._pin_window.copy_translation_requested.connect(self._copy_from_pin)
        # Auto-show 1:1 pin beside card for normal-sized regions; keep huge full-screen captures tucked behind 原图 toggle
        if not self._pin_window.is_huge_capture:
            self._pin_window.show()
            self._btn_orig.setChecked(True)
        else:
            self._btn_orig.setChecked(False)

    def _hide_pin_image(self) -> None:
        if not self.isVisible():
            self.reveal_card()
        self._toggle_pin_image(False)

    def _on_pin_closed(self) -> None:
        if self._pin_window is None:
            return
        self._pin_window = None
        self._btn_orig.hide()
        self._btn_overlay.hide()
        if not self.isVisible():
            self.close()

    def _on_pin_visibility_changed(self, visible: bool) -> None:
        self._btn_orig.blockSignals(True)
        self._btn_orig.setChecked(visible)
        self._btn_orig.blockSignals(False)

    def _toggle_pin_image(self, checked: bool) -> None:
        if self._pin_window is None:
            return
        if checked:
            self._pin_window.show()
            self._pin_window.raise_()
        else:
            self._pin_window.hide()

    def _toggle_trans_overlay(self, checked: bool) -> None:
        if self._pin_window is None:
            return
        if checked and not self._pin_window.isVisible():
            self._pin_window.show()
            self._btn_orig.setChecked(True)
        self._pin_window.set_overlay_active(checked)

    def _on_pin_overlay_toggled(self, active: bool) -> None:
        self._btn_overlay.blockSignals(True)
        self._btn_overlay.setChecked(active)
        self._btn_overlay.blockSignals(False)

    def _dispatch_initial_prompt(self) -> None:
        if self._mode == "translate":
            if not self._using_ai:
                self._start_google_translate()
            else:
                self._start_ai_inplace_translate()
        elif self._mode == "ocr":
            if not self._using_ai:
                self._start_local_ocr()
            else:
                self._send_prompt(self._cfg.ocr_prompt, display_user_text="")
        elif self._mode == "annotate":
            self._send_prompt(DEFAULT_ANNOTATE_PROMPT, display_user_text="")
        elif self._mode == "explain":
            self._send_prompt(DEFAULT_EXPLAIN_PROMPT, display_user_text="")
        elif self._custom_prompt:
            if self._has_focus_annotations:
                prompt = (
                    "(注：用户已在截图中用红框/箭头/画笔标出了重点位置，"
                    "请结合标注区域与全图上下文直接回答，先给结论再补充关键细节，不要寒暄。公式用 Unicode 纯文本，不要用 LaTeX。"
                    "末尾另起一行附 2 个极短延伸问题，格式 <<<SUGGEST: 问题1 | 问题2>>>)\n"
                    f"问题：{self._custom_prompt}"
                )
            else:
                prompt = (
                    "请结合截图直接简明回答，先给结论再补充必要细节，不要寒暄。公式用 Unicode 纯文本，不要用 LaTeX。"
                    "末尾另起一行附 2 个极短延伸问题，格式 <<<SUGGEST: 问题1 | 问题2>>>\n"
                    f"问题：{self._custom_prompt}"
                )
            self._send_prompt(prompt, display_user_text=self._custom_prompt)
        else:
            self._send_prompt(DEFAULT_EXPLAIN_PROMPT, display_user_text="")

    def _start_local_ocr(self) -> None:
        self._stop_all_workers()
        self._btn_retry.hide()
        self._is_streaming = True
        self._req_started_at = time.perf_counter()
        self._set_send_btn_mode(True)
        self._status_lbl.setStyleSheet("")
        self._status_lbl.setText("Windows 本地识别中…")
        if self._pin_window is not None and self._pin_window.isVisible():
            self._pin_window.set_loading(True, "识字中…")
        self._schedule_render()

        worker = LocalOCRWorker(self._screenshot, self)
        worker.finished_ok.connect(self._on_local_ocr_finished)
        worker.failed.connect(self._on_local_ocr_failed)
        self._local_worker = worker
        background_tasks().start(worker)

    def _on_local_ocr_finished(self, text: str, engine_label: str, lines: list[Any]) -> None:
        if self.sender() is not self._local_worker:
            return
        self._is_streaming = False
        self._local_worker = None
        self._set_send_btn_mode(False)
        elapsed = max(0.01, time.perf_counter() - self._req_started_at)
        if self._pin_window is not None:
            self._pin_window.set_loading(False)
        clean = text.strip()
        if not clean:
            self._last_assistant_text = ""
            self._turns = [
                {
                    "role": "assistant",
                    "text": (
                        "本地 OCR 未识别到文字（可能是日文、艺术字或极小字体）。\n\n"
                        "[改用 AI 模型识图提取](action://use_ai)"
                    ),
                    "reasoning": "",
                }
            ]
            self._status_lbl.setStyleSheet("color: #D97706;")
            self._status_lbl.setText(f"未识别到文字 · {elapsed:.2f}s · 可改用 AI")
            if self._defer_card:
                self.reveal_card()
            self._flush_render()
            return

        self._last_assistant_text = clean
        self._turns = [{"role": "assistant", "text": clean, "reasoning": "", "plain": "1"}]
        if self._cfg.ocr_auto_copy:
            QApplication.clipboard().setText(clean)
            self._status_lbl.setStyleSheet("color: #059669;")
            self._status_lbl.setText(f"✓ {engine_label}已复制 · {elapsed:.2f}s")
            self._btn_copy.setText("已复制✓")
            QTimer.singleShot(2000, self, lambda: self._btn_copy.setText("复制"))
        else:
            self._status_lbl.setStyleSheet("")
            self._status_lbl.setText(f"{engine_label} · {elapsed:.2f}s")
        self._flush_render()

        if self._pin_window is not None and lines and self._defer_card:
            self._pin_window.set_ocr_lines(lines, enable_select=True)
            self._pin_window.set_ai_escalate_visible(True)
            hint = "已复制全文 · 可直接拖动框选局部" if self._cfg.ocr_auto_copy else "已识字 · 直接拖动框选即可复制"
            self._pin_window.show_toast(hint, 2100)
        elif self._defer_card:
            self.reveal_card()

    def _on_local_ocr_failed(self, err: str) -> None:
        if self.sender() is not self._local_worker:
            return
        self._is_streaming = False
        self._local_worker = None
        self._set_send_btn_mode(False)
        if self._pin_window is not None:
            self._pin_window.set_loading(False)
        self._turns = [
            {
                "role": "assistant",
                "text": f"**{err}**\n\n[改用 AI 模型识图提取](action://use_ai)",
                "reasoning": "",
            }
        ]
        self._status_lbl.setStyleSheet("color: #DC2626;")
        self._status_lbl.setText("本地 OCR 异常 · 可改用 AI")
        self._btn_retry.show()
        if self._defer_card:
            self.reveal_card()
        self._flush_render()

    def _start_google_translate(self) -> None:
        self._stop_all_workers()
        self._btn_retry.hide()
        self._is_streaming = True
        self._req_started_at = time.perf_counter()
        self._local_source_ocr = ""
        self._show_source_ocr = False
        self._btn_src_ocr.hide()
        self._set_send_btn_mode(True)
        self._status_lbl.setStyleSheet("")
        self._status_lbl.setText("本地识字 + 谷歌翻译中…")
        if self._pin_window is not None and self._pin_window.isVisible():
            self._pin_window.set_loading(True, "翻译中…")
        self._schedule_render()

        worker = GoogleTranslateWorker(self._screenshot, self)
        worker.stage_changed.connect(self._on_google_stage_changed)
        worker.finished_ok.connect(self._on_google_finished)
        worker.empty_ocr.connect(self._on_google_empty_ocr)
        worker.failed.connect(self._on_google_failed)
        self._local_worker = worker
        background_tasks().start(worker)

    def _on_google_stage_changed(self, msg: str) -> None:
        if self.sender() is not self._local_worker:
            return
        self._status_lbl.setText(msg)
        if self._pin_window is not None and self._pin_window.isVisible():
            short = "识字中…" if "识别" in msg else "翻译中…"
            self._pin_window.set_loading(True, short)

    def _on_google_finished(
        self, translated: str, source_ocr: str, meta: str, blocks: list[Any], missing: int,
    ) -> None:
        if self.sender() is not self._local_worker:
            return
        self._is_streaming = False
        self._local_worker = None
        self._set_send_btn_mode(False)
        elapsed = max(0.05, time.perf_counter() - self._req_started_at)
        self._local_source_ocr = source_ocr
        if source_ocr:
            self._btn_src_ocr.setText("原文")
            self._btn_src_ocr.setCheckable(True)
            self._btn_src_ocr.setChecked(False)
            self._btn_src_ocr.show()
        self._last_assistant_text = translated
        self._last_translation = translated
        self._turns = [{"role": "assistant", "text": translated, "reasoning": "", "plain": "1"}]
        self._status_lbl.setStyleSheet("")
        in_place_note = f" · 原位 {len(blocks)} 块" if blocks else ""
        partial_note = f" · {missing} 段未原位覆盖" if missing else ""
        self._status_lbl.setText(f"{meta}{in_place_note}{partial_note} · {elapsed:.2f}s")
        if self._pin_window is not None:
            self._pin_window.set_loading(False)
            self._pin_window.set_translated_blocks(blocks)
            if blocks and self._pin_window.isVisible():
                self._pin_window.set_overlay_active(True)
                if missing:
                    self._pin_window.show_toast(f"{missing} 段未原位覆盖，可展开查看", 2400)
            elif meta == "已是中文" and self._pin_window.isVisible() and self._defer_card:
                self._pin_window.set_hover_bar_enabled(True)
                self._pin_window.show_toast("图中已是中文，无需翻译", 2200)
            elif self._defer_card:
                self.reveal_card()
        self._flush_render()

    def _on_google_empty_ocr(self, note: str) -> None:
        if self.sender() is not self._local_worker:
            return
        self._is_streaming = False
        self._local_worker = None
        self._set_send_btn_mode(False)
        self._last_assistant_text = ""
        if self._pin_window is not None:
            self._pin_window.set_loading(False)
        self._turns = [
            {
                "role": "assistant",
                "text": f"{note}\n\n[改用 AI 模型直接识图翻译](action://use_ai)",
                "reasoning": "",
            }
        ]
        self._status_lbl.setStyleSheet("color: #D97706;")
        self._status_lbl.setText("本地未识出文字 · 可改用 AI 识图翻译")
        if self._defer_card:
            self.reveal_card()
        self._flush_render()

    def _on_google_failed(self, err: str, source_ocr: str) -> None:
        if self.sender() is not self._local_worker:
            return
        self._is_streaming = False
        self._local_worker = None
        self._set_send_btn_mode(False)
        self._local_source_ocr = source_ocr
        if self._pin_window is not None:
            self._pin_window.set_loading(False)
        if source_ocr:
            self._btn_src_ocr.setText("原文")
            self._btn_src_ocr.setCheckable(True)
            self._btn_src_ocr.setChecked(False)
            self._btn_src_ocr.show()
        self._turns = [
            {
                "role": "assistant",
                "text": f"**{err}**\n\n[改用 AI 模型直接识图翻译](action://use_ai)",
                "reasoning": "",
            }
        ]
        self._status_lbl.setStyleSheet("color: #DC2626;")
        self._status_lbl.setText("谷歌翻译失败 · 可一键用 AI 重译")
        self._btn_retry.show()
        if self._defer_card:
            self.reveal_card()
        self._flush_render()

    def _start_ai_inplace_translate(self) -> None:
        self._stop_all_workers()
        self._btn_retry.hide()
        self._is_streaming = True
        self._req_started_at = time.perf_counter()
        self._local_source_ocr = ""
        self._show_source_ocr = False
        self._btn_src_ocr.hide()
        self._set_send_btn_mode(True)
        self._status_lbl.setStyleSheet("")
        self._status_lbl.setText("正在识别截图文字…")
        if self._pin_window is not None and self._pin_window.isVisible():
            self._pin_window.set_overlay_active(False)
            self._pin_window.set_loading(True, "翻译中…")
        self._schedule_render()

        worker = AIInPlaceTranslateWorker(self._cfg, self._screenshot, self)
        worker.stage_changed.connect(self._on_ai_inplace_stage_changed)
        worker.finished_ok.connect(self._on_ai_inplace_finished)
        worker.failed.connect(self._on_ai_inplace_failed)
        self._local_worker = worker
        background_tasks().start(worker)

    def _on_ai_inplace_stage_changed(self, msg: str) -> None:
        if self.sender() is not self._local_worker:
            return
        self._status_lbl.setText(msg)
        if self._pin_window is not None and self._pin_window.isVisible():
            short = "定位中…" if "定位" in msg else "翻译中…"
            self._pin_window.set_loading(True, short)

    def _on_ai_inplace_finished(self, translated: str, source_ocr: str, meta: str, blocks: list[Any]) -> None:
        if self.sender() is not self._local_worker:
            return
        self._is_streaming = False
        self._local_worker = None
        self._set_send_btn_mode(False)
        elapsed = max(0.05, time.perf_counter() - self._req_started_at)
        self._local_source_ocr = source_ocr
        if source_ocr:
            self._btn_src_ocr.setText("原文")
            self._btn_src_ocr.setCheckable(True)
            self._btn_src_ocr.setChecked(False)
            self._btn_src_ocr.show()
        self._last_assistant_text = translated
        self._last_translation = translated
        self._turns = [{"role": "assistant", "text": translated, "reasoning": "", "plain": "1"}]
        self._status_lbl.setStyleSheet("")
        in_place_note = f" · 原位 {len(blocks)} 块" if blocks else ""
        self._status_lbl.setText(f"{meta}{in_place_note} · {elapsed:.2f}s")
        self._flush_render()
        if self._pin_window is not None:
            self._pin_window.set_loading(False)
            self._pin_window.set_translated_blocks(blocks)
            if blocks and self._pin_window.isVisible():
                self._pin_window.set_overlay_active(True)
            elif meta == "已是中文" and self._pin_window.isVisible() and self._defer_card:
                self._pin_window.set_hover_bar_enabled(True)
                self._pin_window.show_toast("图中已是中文，无需翻译", 2200)
            elif self._pin_window.isVisible() and self._defer_card:
                # Artistic / non-OCR text fallback: cover pinned shot cleanly with light frosted card
                self._pin_window.set_overlay_plain_text(translated)
                self._pin_window.set_hover_bar_enabled(True)
                self._pin_window.set_overlay_active(True)
            elif self._defer_card:
                self.reveal_card()

    def _on_ai_inplace_failed(self, err: str) -> None:
        if self.sender() is not self._local_worker:
            return
        self._is_streaming = False
        self._local_worker = None
        self._set_send_btn_mode(False)
        if self._pin_window is not None:
            self._pin_window.set_loading(False)
        self._turns = [{"role": "assistant", "text": f"**{err}**", "reasoning": ""}]
        self._status_lbl.setStyleSheet("color: #DC2626;")
        self._status_lbl.setText("翻译失败")
        self._btn_retry.show()
        if self._defer_card:
            self.reveal_card()
        self._flush_render()

    def _escalate_to_ai(self) -> None:
        """One-click switch from Google Translate / local OCR to multimodal DeepSeek API."""
        self._stop_all_workers()
        self._using_ai = True
        self._active_model = self._cfg.model
        self._local_source_ocr = ""
        self._show_source_ocr = False
        self._messages.clear()
        self._turns.clear()
        self._last_assistant_text = ""
        self._last_translation = ""
        if self._pin_window is not None:
            self._pin_window.set_translated_blocks([])
        self._sync_engine_ui()

        if self._mode == "ocr":
            if self._pin_window is not None:
                self._pin_window.set_ocr_lines([], enable_select=False)
            self.reveal_card()
        self._dispatch_initial_prompt()

    def _toggle_source_ocr(self) -> None:
        self._show_source_ocr = not self._show_source_ocr
        self._btn_src_ocr.setCheckable(True)
        self._btn_src_ocr.setChecked(self._show_source_ocr)
        self._flush_render()

    def _position_near(self, anchor: QRect) -> None:
        screen = QGuiApplication.screenAt(anchor.center()) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()
        w, h = self.width(), self.height()

        # Prefer right of pinned screenshot, then left, then below, then above
        if anchor.right() + 10 + w <= avail.right():
            x = anchor.right() + 10
            y = anchor.top()
        elif anchor.left() - 10 - w >= avail.left():
            x = anchor.left() - 10 - w
            y = anchor.top()
        elif anchor.bottom() + 10 + h <= avail.bottom():
            x = anchor.left()
            y = anchor.bottom() + 10
        elif anchor.top() - 10 - h >= avail.top():
            x = anchor.left()
            y = anchor.top() - 10 - h
        else:
            x = avail.right() - w - 20
            y = avail.center().y() - h // 2

        x = max(avail.left() + 8, min(x, avail.right() - w - 8))
        y = max(avail.top() + 8, min(y, avail.bottom() - h - 8))
        self.move(x, y)

    def _fit_height_before_show(self) -> None:
        """Size a previously hidden card cleanly before first show so it never jumps after appearing."""
        if self._user_resized or self.isVisible():
            return
        ref_point = (
            self._pin_window.content_global_rect().center()
            if self._pin_window is not None and self._pin_window.isVisible()
            else self.frameGeometry().center()
        )
        screen = QGuiApplication.screenAt(ref_point) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()
        doc = self._browser.document()
        text_w = max(200, self.width() - 24 - 40 - 12)
        doc.setTextWidth(text_w)
        doc_h = round(doc.size().height())
        chrome_h = 166 + (38 if not self._suggest_bar.isHidden() else 0)
        limit = min(688, round(avail.height() * 0.78))
        target_h = min(limit, doc_h + chrome_h)
        if target_h > self.height() + 14:
            self.resize(self.width(), target_h)

    def _set_effort(self, effort: str) -> None:
        self._thinking_effort = effort

    def _toggle_pin(self, checked: bool) -> None:
        self._btn_pin.setChecked(checked)
        if self._pinned == checked:
            return
        self._pinned = checked
        was_visible = self.isVisible()
        pos = self.pos()
        self._apply_window_flags()
        self.move(pos)
        if was_visible:
            self.show()
            self.raise_()
            self.activateWindow()
        if self._pin_window is not None:
            self._pin_window.set_always_on_top(checked)

    def _toggle_reasoning(self) -> None:
        self._show_reasoning = not self._show_reasoning
        self._btn_reason.setCheckable(True)
        self._btn_reason.setChecked(self._show_reasoning)
        self._flush_render()

    def _on_send_clicked(self) -> None:
        if self._is_streaming:
            self._stop_stream()
            return
        text = self._input.text().strip()
        pending_images = list(self._pending_images)
        if not text and not pending_images:
            return
        self._input.clear()
        if pending_images:
            self._pending_images.clear()
            self._refresh_attach_bar()
        if not self._using_ai:
            # Follow-up question on a Google Translate / local OCR result escalates smoothly to AI
            self._using_ai = True
            self._sync_engine_ui()
        # Follow-up questions use the dedicated follow-up model, thinking effort & web search setting
        self._active_model = self._cfg.followup_model or self._cfg.model
        self._set_effort(self._cfg.followup_thinking_effort)
        self._enable_web_search = self._cfg.followup_web_search
        if self._last_assistant_text and not self._messages:
            seed_prompt = (
                "请查看这张截图，我刚刚已经获得了初步译文/提取文字，接下来会继续向你提问。"
            )
            self._messages.append(build_image_user_message(self._screenshot, seed_prompt))
            self._messages.append({"role": "assistant", "content": self._last_assistant_text})
        prompt_text = text or "请结合刚才的对话，查看这张新截图并直接讲明白。"
        self._send_prompt(prompt_text, display_user_text=text, images=pending_images)

    def _retry_last(self) -> None:
        if self._is_streaming:
            self._stop_stream()
        if not self._using_ai:
            self._dispatch_initial_prompt()
            return
        if not self._messages:
            self._dispatch_initial_prompt()
            return
        if self._messages and self._messages[-1].get("role") == "assistant":
            self._messages.pop()
        if self._turns and self._turns[-1].get("role") == "assistant":
            self._turns.pop()
        self._start_worker()

    def _stop_all_workers(self) -> None:
        for worker in (self._worker, self._local_worker):
            if worker is not None:
                worker.cancel()
        self._worker = None
        self._local_worker = None

    def _send_prompt(
        self,
        prompt_text: str,
        display_user_text: str,
        images: list[QImage] | None = None,
    ) -> None:
        if self._is_streaming:
            self._stop_stream()
        if self._messages and self._messages[-1]["role"] == "user":
            # A cancelled or failed request with no answer leaves only the previous question.
            self._messages.pop()
        extra_images = [im for im in (images or []) if not im.isNull()]
        if not self._messages:
            all_imgs = [self._screenshot, *extra_images]
            self._messages.append(build_images_user_message(all_imgs, prompt_text))
        elif extra_images:
            self._messages.append(build_images_user_message(extra_images, prompt_text))
        else:
            self._messages.append({"role": "user", "content": prompt_text})

        if display_user_text or extra_images:
            turn: dict[str, Any] = {"role": "user", "text": display_user_text, "reasoning": ""}
            if extra_images:
                turn["image_thumbs"] = [u for u in (_image_thumb_data_url(im) for im in extra_images) if u]
            self._turns.append(turn)

        self._start_worker()

    def _start_worker(self) -> None:
        self._is_streaming = True
        self._req_started_at = time.perf_counter()
        self._streaming_content = ""
        self._streaming_reasoning = ""
        self._set_suggestions([])
        self._btn_retry.hide()
        self._set_send_btn_mode(True)
        self._status_lbl.setStyleSheet("")
        self._status_lbl.setText("正在看图理解…" if self._mode in ("explain", "annotate", "ask") else "正在处理…")
        self._schedule_render()

        run_cfg = replace(self._cfg, model=self._active_model or self._cfg.model)
        worker_messages = list(self._messages)
        if self._mode != "ocr" or len(self._messages) > 1:
            worker_messages.insert(0, {"role": "system", "content": DEFAULT_EXPLAIN_SYSTEM_PROMPT})
        worker = AIStreamWorker(
            run_cfg,
            worker_messages,
            self._thinking_effort,
            enable_web_search=self._enable_web_search,
            parent=self,
        )
        worker.reasoning_delta.connect(self._on_reasoning_delta)
        worker.content_delta.connect(self._on_content_delta)
        worker.status_hint.connect(self._on_status_hint)
        worker.finished_ok.connect(self._on_finished)
        worker.failed.connect(self._on_failed)
        self._worker = worker
        background_tasks().start(worker)

    def _on_status_hint(self, msg: str) -> None:
        if self.sender() is not self._worker:
            return
        self._status_lbl.setStyleSheet("color: #0066D6;")
        self._status_lbl.setText(msg)

    def _stop_stream(self) -> None:
        retry_available = self._local_worker is not None or bool(self._messages and self._messages[-1]["role"] == "user")
        self._stop_all_workers()
        if self._is_streaming:
            self._is_streaming = False
            self._set_send_btn_mode(False)
            if self._streaming_content:
                clean_stop = self._answer_without_suggestions(self._streaming_content)
                self._last_assistant_text = clean_stop
                self._turns.append(
                    {
                        "role": "assistant",
                        "text": clean_stop,
                        "reasoning": self._streaming_reasoning,
                    }
                )
            self._status_lbl.setText("已停止")
            self._btn_retry.setVisible(retry_available)
            if self._pin_window is not None:
                self._pin_window.set_loading(False)
            self._streaming_content = ""
            self._streaming_reasoning = ""
            self._flush_render()

    def _on_reasoning_delta(self, delta: str) -> None:
        if self.sender() is not self._worker:
            return
        if not self._streaming_reasoning:
            self._btn_reason.show()
            if not self._streaming_content:
                self._status_lbl.setText("正在理清思路…")
        self._streaming_reasoning += delta
        self._schedule_render()

    def _on_content_delta(self, delta: str) -> None:
        if self.sender() is not self._worker:
            return
        if not self._streaming_content:
            self._status_lbl.setStyleSheet("")
            self._status_lbl.setText("正在整理讲解…" if self._mode in ("explain", "annotate", "ask") else "正在输出…")
        self._streaming_content += delta
        self._schedule_render()

    def _on_finished(self, final_content: str, final_reasoning: str, citations: list[Any] | None = None) -> None:
        worker = self._worker
        if self.sender() is not worker:
            return
        self._is_streaming = False
        self._worker = None
        self._set_send_btn_mode(False)
        elapsed = max(0.1, time.perf_counter() - self._req_started_at)

        # Capture scroll state BEFORE showing suggestion chips (which shrinks viewport and raises sb.maximum())
        sb = self._browser.verticalScrollBar()
        prev_scroll = sb.value()
        was_at_bottom = sb.maximum() > 0 and prev_scroll >= sb.maximum() - 36

        if final_reasoning:
            self._btn_reason.show()
        cleaned, suggestions = (
            _extract_suggestions(final_content) if self._shows_suggestions() else (final_content, [])
        )
        text = cleaned.strip() or "(未返回内容)"
        self._last_assistant_text = text
        leading_whitespace = len(final_content) - len(final_content.lstrip())
        self._turns.append({
            "role": "assistant", "text": text, "reasoning": final_reasoning,
            "citations": list(citations or []),
            "citation_offsets": [
                (offset - leading_whitespace, url) for offset, url in getattr(worker, "inline_citations", [])
            ],
        })
        cite_list = citations or []
        self._messages.append({"role": "assistant", "content": text, **getattr(worker, "assistant_metadata", {})})
        self._streaming_content = ""
        self._streaming_reasoning = ""

        # OCR mode: auto-copy extracted text straight to clipboard for zero-click workflow
        if self._mode == "ocr" and self._cfg.ocr_auto_copy and len(self._turns) == 1 and cleaned.strip():
            QApplication.clipboard().setText(text)
            self._status_lbl.setStyleSheet("color: #059669;")
            self._status_lbl.setText(f"✓ 已自动复制到剪贴板 · {elapsed:.1f}s")
            self._btn_copy.setText("已复制✓")
            QTimer.singleShot(2000, self, lambda: self._btn_copy.setText("复制"))
        else:
            self._status_lbl.setStyleSheet("")
            src_note = f" · 已参考 {len(cite_list)} 个网页" if cite_list else ""
            base = "已讲清" if self._mode in ("explain", "annotate", "ask") else "完成"
            self._status_lbl.setText(f"{base}{src_note} · {elapsed:.1f}s")

        self._flush_render(force_at_bottom=was_at_bottom, saved_scroll=prev_scroll)
        self._set_suggestions(suggestions, follow_bottom=was_at_bottom)

    def _on_failed(self, err: str) -> None:
        if self.sender() is not self._worker:
            return
        self._is_streaming = False
        self._worker = None
        self._set_send_btn_mode(False)
        partial = self._answer_without_suggestions(self._streaming_content)
        text = f"**出错了**：{err}"
        if partial:
            self._last_assistant_text = partial
            text = f"{partial}\n\n{text}"
        self._turns.append({"role": "assistant", "text": text, "reasoning": self._streaming_reasoning})
        self._streaming_content = ""
        self._streaming_reasoning = ""
        self._status_lbl.setStyleSheet("color: #DC2626;")
        self._status_lbl.setText("请求失败")
        self._btn_retry.show()
        self._flush_render()

    def _resume_tail_render(self) -> None:
        if self._tail_waiting_for_selection and not self._browser.textCursor().hasSelection():
            self._tail_waiting_for_selection = False
            if self._is_streaming:
                self._schedule_render()

    def _schedule_render(self) -> None:
        if not self._tail_waiting_for_selection and not self._render_timer.isActive():
            self._render_timer.start()

    def _on_render_tick(self) -> None:
        if self._is_streaming and self._stream_anchor is not None:
            self._render_stream_tail()
        else:
            self._flush_render()

    def _committed_blocks(self) -> tuple[list[str], str]:
        blocks: list[str] = []
        latest_trans_html = ""

        if self._show_source_ocr and self._local_source_ocr:
            src_esc = html.escape(self._local_source_ocr).replace("\n", "<br>")
            blocks.append(
                f"<table class='callout' width='100%' cellspacing='0' cellpadding='0' style='margin:2px 0 10px 0;'>"
                f"<tr>"
                f"<td width='3' style='background:#007AFF; padding:0;'></td>"
                f"<td style='background:#F4F8FF; padding:7px 10px; color:#4B5563; font-size:12px;'>"
                f"<b style='color:#0066D6;'>本地识别原文</b><br>{src_esc}</td>"
                f"</tr></table>"
            )

        for t in self._turns:
            if t["role"] == "user":
                thumbs = t.get("image_thumbs") or []
                thumb_html = ""
                if thumbs:
                    imgs_markup = " ".join(
                        f"<img src='{u}' style='border-radius:6px; vertical-align:middle;' />"
                        for u in thumbs
                    )
                    thumb_html = f"<div style='margin-bottom:{'5px' if t['text'] else '0'};'>{imgs_markup}</div>"
                esc = html.escape(t["text"]) if t["text"] else ""
                inner = thumb_html + esc if (thumb_html or esc) else "（附新截图）"
                blocks.append(
                    f"<table class='ububble' width='100%' cellspacing='0' cellpadding='0' style='margin:4px 0 9px 0;'>"
                    f"<tr><td align='right' style='padding:0;'>"
                    f"<table class='ububble' cellspacing='0' cellpadding='0'><tr>"
                    f"<td style='background:#EAF3FF; color:#0B4DB3; padding:6px 12px; font-size:12.5px;'>{inner}</td>"
                    f"</tr></table>"
                    f"</td></tr></table>"
                )
            else:
                if self._show_reasoning and t.get("reasoning"):
                    r_esc = html.escape(t["reasoning"]).replace("\n", "<br>")
                    blocks.append(
                        f"<table class='callout' width='100%' cellspacing='0' cellpadding='0' style='margin:2px 0 10px 0;'>"
                        f"<tr>"
                        f"<td width='3' style='background:#CBD5E1; padding:0;'></td>"
                        f"<td style='background:#F6F7F9; padding:7px 10px; color:#64748B; font-size:12px;'>"
                        f"<b style='color:#475569;'>思考过程</b><br>{r_esc}</td>"
                        f"</tr></table>"
                    )
                if t.get("plain") == "1":
                    plain_html = html.escape(t["text"]).replace("\n", "<br>")
                    blocks.append(f"<div class='ans'>{plain_html}</div>")
                    if self._overlay_sync:
                        latest_trans_html = f"<p>{plain_html}</p>"
                else:
                    cites = t.get("citations") or []
                    citation_offsets = t.get("citation_offsets") or []
                    body = _with_inline_citations(t["text"], citation_offsets, cites) if citation_offsets else t["text"]
                    ans_html = _md_to_html_with_copy_blocks(body, self._code_blocks)
                    cite_html = ""
                    if cites:
                        links = " &nbsp;·&nbsp; ".join(
                            f"<a href='{html.escape(u, quote=True)}' style='color:#0066D6; text-decoration:none;'>"
                            f"{html.escape(title[:26] + ('…' if len(title) > 26 else ''))}</a>"
                            for title, u in (cites if citation_offsets else cites[:4])
                        )
                        cite_html = (
                            f"<div style='margin-top:6px; padding-top:5px; border-top:1px solid #EFEFF4; "
                            f"font-size:11px; color:#8E8E93;'>来源：{links}</div>"
                        )
                    blocks.append(f"<div class='ans'>{ans_html}{cite_html}</div>")

        return blocks, latest_trans_html

    def _stream_placeholder(self) -> str:
        if self._local_worker is not None:
            tip = "正在翻译截图文字…" if self._mode == "translate" else "正在识别截图文字…"
        elif self._mode == "ocr" and len(self._messages) <= 1:
            tip = "正在提取截图文字…"
        else:
            tip = "正在理清思路…" if self._streaming_reasoning else "正在看图理解…"
        return f"<div style='color:#8E8E93; font-size:12.5px;'>{tip}</div>"

    def _begin_stream_region(self) -> int:
        doc = self._browser.document()
        cur = QTextCursor(doc)
        cur.movePosition(QTextCursor.MoveOperation.End)
        if cur.block().length() > 1:
            cur.insertBlock(QTextBlockFormat(), QTextCharFormat())
        else:
            cur.setBlockFormat(QTextBlockFormat())
            cur.setCharFormat(QTextCharFormat())
        return cur.position()

    def _replace_stream_tail(self) -> QTextCursor:
        doc = self._browser.document()
        cur = QTextCursor(doc)
        cur.setPosition(min(self._stream_anchor, doc.characterCount() - 1))
        cur.movePosition(QTextCursor.MoveOperation.End, QTextCursor.MoveMode.KeepAnchor)
        cur.beginEditBlock()
        cur.removeSelectedText()
        cur.setBlockFormat(QTextBlockFormat())
        cur.setCharFormat(QTextCharFormat())
        return cur

    def _append_stream_reasoning(self) -> None:
        if not self._show_reasoning or len(self._streaming_reasoning) == self._stream_reason_offset:
            return
        doc = self._browser.document()
        cur = QTextCursor(doc)
        color = QTextCharFormat()
        color.setForeground(QColor("#64748B"))
        before = doc.characterCount()
        cur.beginEditBlock()
        if self._stream_reason_end is None:
            cur.setPosition(self._stream_answer_start)
            cur.insertText("思考中…", color)
            cur.insertBlock(QTextBlockFormat(), color)
            self._stream_reason_end = cur.position()
            cur.insertBlock(QTextBlockFormat(), QTextCharFormat())
        cur.setPosition(self._stream_reason_end)
        cur.insertText(self._streaming_reasoning[self._stream_reason_offset:], color)
        self._stream_reason_end = cur.position()
        cur.endEditBlock()
        added = doc.characterCount() - before
        self._stream_anchor += added
        self._stream_answer_start += added
        self._stream_reason_offset = len(self._streaming_reasoning)

    def _shows_suggestions(self) -> bool:
        return self._mode in ("explain", "annotate", "ask")

    def _answer_without_suggestions(self, text: str) -> str:
        return _strip_partial_suggest(text) if self._shows_suggestions() else text

    def _update_stream_answer(self) -> None:
        if not self._streaming_content:
            cur = self._replace_stream_tail()
            if self._stream_reason_end is None:
                cur.insertHtml(self._stream_placeholder())
            cur.endEditBlock()
            return

        text = self._streaming_content
        if self._stream_plain_offset is not None:
            # Append oversized blocks without replacing the document on every delta.
            marker = _stream_suggestion_start(text, self._stream_plain_offset) if self._shows_suggestions() else -1
            end = len(text) if marker < 0 else marker
            cut = self._stream_plain_boundaries.advance(text, end)
            if cut and cut - self._stream_md_offset <= 12000:
                cur = self._replace_stream_tail()
                completed = _md_to_html_with_copy_blocks(text[self._stream_md_offset:cut].rstrip(), self._code_blocks)
                cur.insertHtml(f"<div class='ans'>{completed}</div>")
                cur.movePosition(QTextCursor.MoveOperation.End)
                cur.insertBlock(QTextBlockFormat(), QTextCharFormat())
                cur.endEditBlock()
            else:
                cur = QTextCursor(self._browser.document())
                cur.movePosition(QTextCursor.MoveOperation.End)
                if cut and cut < self._stream_plain_offset:
                    extra = text[cut:self._stream_plain_offset].replace("\r\n", "\n")
                    units = len(extra.encode("utf-16-le", errors="surrogatepass")) // 2
                    cur.setPosition(cur.position() - units, QTextCursor.MoveMode.KeepAnchor)
                    cur.removeSelectedText()
                delta = text[self._stream_plain_offset:cut or end]
                if delta:
                    cur.insertText(delta, QTextCharFormat())
            if not cut:
                self._stream_plain_offset = end
                return
            self._stream_anchor = cur.position()
            self._stream_md_offset = cut
            self._committed_code_count = len(self._code_blocks)
            self._stream_plain_offset = None
            self._stream_plain_boundaries = None

        pending = text[self._stream_md_offset:]
        marker = _stream_suggestion_start(pending) if self._shows_suggestions() else -1
        cut = _MarkdownBoundaries().advance(pending, len(pending) if marker < 0 else marker)
        del self._code_blocks[self._committed_code_count:]
        cur = self._replace_stream_tail()
        if cut:
            ready = _md_to_html_with_copy_blocks(pending[:cut].rstrip(), self._code_blocks)
            cur.insertHtml(f"<div class='ans'>{ready}</div>")
            cur.movePosition(QTextCursor.MoveOperation.End)
            cur.insertBlock(QTextBlockFormat(), QTextCharFormat())
            self._stream_anchor = cur.position()
            self._stream_md_offset += cut
            self._committed_code_count = len(self._code_blocks)
            pending = pending[cut:]
        visible = self._answer_without_suggestions(pending)
        if len(visible) > 2400:
            marker = _stream_suggestion_start(pending) if self._shows_suggestions() else -1
            raw = pending[:marker] if marker >= 0 else pending
            cur.insertText(raw)
            self._stream_plain_offset = self._stream_md_offset + len(raw)
            self._stream_plain_boundaries = _MarkdownBoundaries(self._stream_md_offset)
            self._stream_plain_boundaries.advance(text, self._stream_plain_offset)
        elif visible:
            active = _md_to_html_with_copy_blocks(_close_open_fence(visible), self._code_blocks)
            cur.insertHtml(f"<div class='ans'>{active}</div>")
        cur.endEditBlock()

    def _sync_overlay(self, latest: str) -> None:
        if latest and latest != self._overlay_preview_html and self._overlay_sync and self._pin_window is not None:
            self._overlay_preview_html = latest
            self._pin_window.set_overlay_html(latest)

    def _render_stream_tail(self) -> None:
        cursor = self._browser.textCursor()
        changing_reason = self._show_reasoning and len(self._streaming_reasoning) != self._stream_reason_offset
        editable_start = self._stream_anchor
        if changing_reason:
            editable_start = min(editable_start, self._stream_answer_start)
        if cursor.hasSelection() and cursor.selectionEnd() > editable_start:
            self._tail_waiting_for_selection = True
            return

        scroll = self._browser.verticalScrollBar()
        previous = scroll.value()
        following = not cursor.hasSelection() and previous >= scroll.maximum() - 16
        edit = QTextCursor(self._browser.document())
        edit.beginEditBlock()
        try:
            self._append_stream_reasoning()
            self._update_stream_answer()
        finally:
            edit.endEditBlock()
        scroll.setValue(scroll.maximum() if following else min(previous, scroll.maximum()))

    def _flush_render(
        self,
        *,
        force_at_bottom: bool | None = None,
        saved_scroll: int | None = None,
    ) -> None:
        self._render_timer.stop()
        self._tail_waiting_for_selection = False
        self._code_blocks.clear()
        blocks, latest = self._committed_blocks()
        self._committed_code_count = len(self._code_blocks)
        sb = self._browser.verticalScrollBar()
        prev_val = saved_scroll if saved_scroll is not None else sb.value()
        at_bottom = force_at_bottom if force_at_bottom is not None else (sb.maximum() > 0 and prev_val >= sb.maximum() - 36)
        self._browser.setHtml(
            f"<html><head><style>{_DOC_CSS}</style></head><body>{''.join(blocks)}</body></html>"
        )
        self._stream_md_offset = 0
        self._stream_plain_offset = None
        self._stream_plain_boundaries = None
        self._stream_reason_end = None
        self._stream_reason_offset = 0
        self._stream_anchor = self._begin_stream_region() if self._is_streaming else None
        self._sync_overlay(latest)
        if self._is_streaming:
            self._stream_answer_start = self._stream_anchor
            self._render_stream_tail()

        def _restore_scroll() -> None:
            bar = self._browser.verticalScrollBar()
            if at_bottom:
                bar.setValue(bar.maximum())
            else:
                bar.setValue(min(prev_val, bar.maximum()))

        _restore_scroll()

    def _on_anchor_clicked(self, url: QUrl) -> None:
        if url.scheme() == "action":
            if url.host() == "use_ai" or "use_ai" in url.path():
                self._escalate_to_ai()
            return
        if url.scheme() == "copy":
            try:
                idx = int(url.path().strip("/"))
                if 0 <= idx < len(self._code_blocks):
                    QApplication.clipboard().setText(self._code_blocks[idx])
                    prev = self._status_lbl.text()
                    self._status_lbl.setStyleSheet("color: #059669;")
                    self._status_lbl.setText("✓ 已复制该代码块")
                    QTimer.singleShot(
                        1500,
                        self,
                        lambda p=prev: (self._status_lbl.setStyleSheet(""), self._status_lbl.setText(p)),
                    )
            except Exception:
                pass
            return
        if url.scheme() in ("http", "https") and url.host():
            QDesktopServices.openUrl(url)

    def _copy_latest(self) -> None:
        text = self._last_assistant_text or self._streaming_content
        if not text:
            return
        QApplication.clipboard().setText(text)
        self._btn_copy.setText("已复制✓")
        QTimer.singleShot(1400, self, lambda: self._btn_copy.setText("复制"))

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        if not self._did_entrance:
            self._did_entrance = True
            animate_window_pop_in(self, dy=0, duration=165, start_opacity=0.7)

    def _mark_user_resize(self) -> None:
        self._user_resized = True

    def eventFilter(self, watched, event) -> bool:
        if watched is getattr(self, "_input", None) and event.type() == QEvent.Type.KeyPress:
            if event.matches(QKeySequence.StandardKey.Paste):
                clip = QApplication.clipboard()
                if clip is not None:
                    img = clip.image()
                    if not img.isNull():
                        self.attach_followup_image(img)
                        return True
        if watched is getattr(self, "_browser", None) and event.type() == QEvent.Type.KeyPress:
            if self._toggle_translation_with_key(event):
                return True
        return super().eventFilter(watched, event)

    def _toggle_translation_with_key(self, event: QKeyEvent) -> bool:
        if (event.key() != Qt.Key.Key_Space or event.modifiers() or self._mode != "translate"
                or self._input.hasFocus() or self._pin_window is None):
            return False
        if not event.isAutoRepeat():
            self._toggle_trans_overlay(not self._pin_window.overlay_active)
        event.accept()
        return True

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self._toggle_translation_with_key(event):
            return
        if (
            (event.modifiers() & Qt.KeyboardModifier.ControlModifier)
            and event.key() == Qt.Key.Key_C
            and not self._input.hasFocus()
            and not self._browser.textCursor().hasSelection()
        ):
            self._copy_latest()
        else:
            super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and event.position().y() <= 62:
            stop_window_motion(self)
            self.setWindowOpacity(1.0)
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._drag_offset = None
        super().mouseReleaseEvent(event)

    def closeEvent(self, event) -> None:  # type: ignore[override]
        stop_window_motion(self)
        set_panel_expanded(self._suggest_bar, False)
        self._stop_all_workers()
        self._render_timer.stop()
        if self._pin_window is not None:
            pin = self._pin_window
            self._pin_window = None
            pin.close()
        self.closed.emit(self)
        super().closeEvent(event)
