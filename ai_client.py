from __future__ import annotations

import base64
import json
import re
import threading
import time
from collections import OrderedDict
from typing import Any
from urllib.parse import urlsplit

import httpx
from PySide6.QtCore import QBuffer, QIODevice, QThread, Qt, Signal
from PySide6.QtGui import QImage

from config import AppConfig
from http_runtime import CancellableRequest, submit_http
from local_services import (
    TranslatedBlock,
    _classify_block_source_lang,
    local_ocr_detailed_cached,
    merge_ocr_lines_into_blocks,
)

_OCR_WHITESPACE = re.compile(r"\s+")
_AI_TAG_RE = re.compile(r"(?:【|\[)(\d+)(?:】|\])")

# ---------------------------------------------------------------------------
# Image preparation: the clipboard / pin window keep the original PNG, while the
# copy uploaded to the model is capped in size so 4K captures don't cost seconds
# of upload time (and are re-sent with every follow-up turn).
# ---------------------------------------------------------------------------
AI_IMAGE_MAX_SIDE = 2048
_JPEG_QUALITY = 90
_JPEG_MIN_SOURCE_BYTES = 200 * 1024  # small PNGs are already cheap; keep them lossless
_JPEG_MAX_RATIO = 0.7  # only switch to lossy JPEG if it saves at least 30%

_IMAGE_CACHE: "OrderedDict[bytes | int, tuple[str, str]]" = OrderedDict()
_IMAGE_CACHE_LOCK = threading.Lock()
_IMAGE_CACHE_SIZE = 4


def _encode_qimage(img: QImage, fmt: str, quality: int = -1) -> bytes:
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, fmt, quality)
    return bytes(buf.data())


def prepare_image_for_ai(png_bytes: bytes | QImage) -> tuple[str, bytes]:
    """Return (mime_type, image_bytes) optimised for upload to a multimodal model."""
    img = QImage(png_bytes) if isinstance(png_bytes, QImage) else QImage.fromData(png_bytes)
    if img.isNull():
        raise ValueError("截图图像无法编码。")

    scaled = max(img.width(), img.height()) > AI_IMAGE_MAX_SIDE
    if scaled:
        img = img.scaled(
            AI_IMAGE_MAX_SIDE,
            AI_IMAGE_MAX_SIDE,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    png_out = _encode_qimage(img, "PNG") if scaled or isinstance(png_bytes, QImage) else png_bytes

    if len(png_out) < _JPEG_MIN_SOURCE_BYTES:
        return "image/png", png_out

    jpeg_out = _encode_qimage(img.convertToFormat(QImage.Format.Format_RGB888), "JPEG", _JPEG_QUALITY)
    if jpeg_out and len(jpeg_out) < len(png_out) * _JPEG_MAX_RATIO:
        return "image/jpeg", jpeg_out
    return "image/png", png_out


def _image_data_url(png_bytes: bytes | QImage) -> str:
    key = png_bytes.cacheKey() if isinstance(png_bytes, QImage) else png_bytes
    with _IMAGE_CACHE_LOCK:
        hit = _IMAGE_CACHE.get(key)
        if hit is not None:
            _IMAGE_CACHE.move_to_end(key)
            return f"data:{hit[0]};base64,{hit[1]}"

    mime, data = prepare_image_for_ai(png_bytes)
    b64 = base64.b64encode(data).decode("ascii")
    with _IMAGE_CACHE_LOCK:
        _IMAGE_CACHE[key] = (mime, b64)
        while len(_IMAGE_CACHE) > _IMAGE_CACHE_SIZE:
            _IMAGE_CACHE.popitem(last=False)
    return f"data:{mime};base64,{b64}"


# ---------------------------------------------------------------------------
# Shared HTTP client: one keep-alive pool for the whole app so follow-ups and
# new captures skip the TCP + TLS handshake.
# ---------------------------------------------------------------------------
_STREAM_TIMEOUT = httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=15.0)
_PREWARM_LOCK = threading.Lock()
_PREWARM_INTERVAL_S = 20.0
_last_prewarm: dict[str, float] = {}


def _api_root(base_url: str) -> str:
    clean = base_url.strip().rstrip("/")
    if clean.endswith("/chat/completions"):
        clean = clean[: -len("/chat/completions")]
    return clean


def prewarm_connection(cfg: AppConfig) -> None:
    """Open (or refresh) a pooled TLS connection to the API in the background.

    Called when a capture starts, so by the time the user picks an AI action the
    handshake is already done. Throttled and fire-and-forget; failures are ignored.
    """
    api_key = (cfg.api_key or "").strip()
    if not api_key or not cfg.api_base_url:
        return
    root = _api_root(cfg.api_base_url)
    now = time.monotonic()
    with _PREWARM_LOCK:
        if now - _last_prewarm.get(root, 0.0) < _PREWARM_INTERVAL_S:
            return
        _last_prewarm[root] = now

    async def _run(client: httpx.AsyncClient) -> None:
        try:
            await client.get(
                f"{root}/models",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=httpx.Timeout(8.0),
            )
        except Exception:
            pass

    submit_http(_run)

class _RawImageRef:
    """Placeholder for a not-yet-encoded image; resolved to a data URL on the worker thread."""

    __slots__ = ("png_bytes",)

    def __init__(self, png_bytes: bytes | QImage) -> None:
        self.png_bytes = png_bytes


def _resolve_image_refs(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a copy of messages with _RawImageRef placeholders encoded (cached across turns)."""
    resolved: list[dict[str, Any]] = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            parts: list[Any] = []
            changed = False
            for part in content:
                url = (part.get("image_url") or {}).get("url") if isinstance(part, dict) else None
                if isinstance(url, _RawImageRef):
                    part = {"type": "image_url", "image_url": {"url": _image_data_url(url.png_bytes)}}
                    changed = True
                parts.append(part)
            if changed:
                msg = {**msg, "content": parts}
        resolved.append(msg)
    return resolved


def build_image_user_message(png_bytes: bytes | QImage, text: str) -> dict[str, Any]:
    # Encoding (scale + PNG/JPEG) can take 100-300 ms for large captures, so it is
    # deferred to AIStreamWorker instead of blocking the UI thread here.
    return {
        "role": "user",
        "content": [
            {
                "type": "image_url",
                "image_url": {"url": _RawImageRef(png_bytes)},
            },
            {
                "type": "text",
                "text": text,
            },
        ],
    }


def _endpoint_url(base_url: str) -> str:
    clean = base_url.strip().rstrip("/")
    if clean.endswith("/chat/completions"):
        return clean
    return f"{clean}/chat/completions"


def _build_payload(
    cfg: AppConfig,
    messages: list[dict[str, Any]],
    thinking_effort: str,
    stream: bool = True,
    enable_web_search: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": cfg.model,
        "messages": messages,
        "stream": stream,
        "max_tokens": cfg.max_tokens,
    }

    if urlsplit(_endpoint_url(cfg.api_base_url)).hostname == "api.deepseek.com":
        thinking = thinking_effort != "off"
        payload["thinking"] = {"type": "enabled" if thinking else "disabled"}
        if thinking:
            payload["reasoning_effort"] = thinking_effort
        if enable_web_search:
            payload["tools"] = [{"type": "deepseek_web_search"}]
            payload["messages"] = [
                {"reasoning_content": "", **message} if message.get("role") == "assistant" else message
                for message in messages
            ]
    else:
        # Third-party compatible endpoints commonly reject provider-specific fields.
        payload["messages"] = [
            {key: value for key, value in message.items() if key not in ("reasoning_content", "server_tool_calls")}
            for message in messages
        ]

    return payload


class AIStreamWorker(QThread):
    reasoning_delta = Signal(str)
    content_delta = Signal(str)
    status_hint = Signal(str)  # live server-side tool status (e.g. searching web / opening page)
    finished_ok = Signal(str, str, list)  # (final_content, final_reasoning, citations[(title, url)])
    failed = Signal(str)

    def __init__(
        self,
        cfg: AppConfig,
        messages: list[dict[str, Any]],
        thinking_effort: str,
        enable_web_search: bool = False,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._cfg = cfg
        self._messages = messages
        self._thinking_effort = thinking_effort
        self._enable_web_search = enable_web_search
        self.assistant_metadata: dict[str, Any] = {}
        self._request = CancellableRequest()

    def cancel(self) -> None:
        self._request.cancel()

    def run(self) -> None:
        if not self._cfg.api_key:
            self.failed.emit("未填写 API Key，请在托盘右键「设置」中填写。")
            return

        url = _endpoint_url(self._cfg.api_base_url)
        headers = {
            "Authorization": f"Bearer {self._cfg.api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        try:
            payload = _build_payload(
                self._cfg,
                _resolve_image_refs(self._messages),
                self._thinking_effort,
                stream=True,
                enable_web_search=self._enable_web_search,
            )
            if self._request.cancelled:
                return
            self._request.run(lambda client: self._stream(client, url, headers, payload))
        except httpx.TimeoutException:
            if not self._request.cancelled:
                self.failed.emit("请求超时，请检查网络或代理设置。")
        except Exception as exc:
            if not self._request.cancelled:
                self.failed.emit(f"请求失败：{exc}")


    async def _stream(
        self, client: httpx.AsyncClient, url: str, headers: dict[str, str], payload: dict[str, Any],
    ) -> None:
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        citations: list[tuple[str, str]] = []
        seen_urls: set[str] = set()
        completed = False
        finish_reason = None
        last_reasoning_step = 0

        async with client.stream("POST", url, headers=headers, json=payload, timeout=_STREAM_TIMEOUT) as resp:
            if self._request.cancelled:
                return
            if resp.status_code >= 400:
                body = (await resp.aread()).decode("utf-8", errors="replace")[:500]
                self.failed.emit(f"接口报错 ({resp.status_code})：{body}")
                return

            async for raw_line in resp.aiter_lines():
                if self._request.cancelled:
                    return
                line = raw_line.strip()
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    completed = True
                    break
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                choice = choices[0]
                finish_reason = choice.get("finish_reason") or finish_reason
                delta = choice.get("delta") or {}

                event = choice.get("server_tool_event") or {}
                if event.get("type") == "step_reasoning_done":
                    last_reasoning_step = len(reasoning_parts)
                elif event.get("type") == "call_started":
                    action = (event.get("call") or {}).get("action") or {}
                    if action.get("type") == "search":
                        queries = action.get("queries") or []
                        question = str(queries[0])[:22] if queries else ""
                        self.status_hint.emit(f"正在联网搜索：{question}…" if question else "正在联网搜索…")
                    elif action.get("type") in ("open_page", "read_link"):
                        self.status_hint.emit("正在查阅相关网页…")
                if delta.get("server_tool_calls"):
                    self.assistant_metadata["server_tool_calls"] = delta["server_tool_calls"]

                for ann in delta.get("annotations") or []:
                    if not isinstance(ann, dict):
                        continue
                    uc = ann.get("url_citation")
                    if isinstance(uc, dict):
                        curl = str(uc.get("url") or "").strip()
                        ctitle = str(uc.get("title") or curl).strip()
                        if curl and curl not in seen_urls:
                            seen_urls.add(curl)
                            citations.append((ctitle, curl))

                r_piece = delta.get("reasoning_content")
                if r_piece:
                    reasoning_parts.append(r_piece)
                    self.reasoning_delta.emit(r_piece)

                c_piece = delta.get("content")
                if c_piece:
                    content_parts.append(c_piece)
                    self.content_delta.emit(c_piece)

        if not self._request.cancelled:
            if finish_reason == "length":
                self.failed.emit("回答达到输出上限，已保留收到的内容。")
            elif not completed and not finish_reason:
                self.failed.emit("连接在回答完成前中断，可以重试。")
            else:
                if reasoning_parts or "tools" in payload:
                    self.assistant_metadata["reasoning_content"] = "".join(reasoning_parts[last_reasoning_step:])
                self.finished_ok.emit("".join(content_parts), "".join(reasoning_parts), citations)


def _parse_ai_tagged_blocks(raw: str, count: int) -> list[str] | None:
    """Parse 【0】...【1】... (or [0]...) AI block translations back into a length-`count` list."""
    text = raw.strip()
    if not text or count <= 0:
        return None
    matches = list(_AI_TAG_RE.finditer(text))
    if matches:
        slots: dict[int, str] = {}
        for idx, m in enumerate(matches):
            b_idx = int(m.group(1))
            start = m.end()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
            piece = text[start:end].strip()
            if 0 <= b_idx < count and piece:
                slots[b_idx] = piece
        if len(slots) >= max(1, int(count * 0.7)):
            return [slots.get(i, "") for i in range(count)]
    # Single-block resilience: if model omitted the 【0】 marker for a 1-block snippet, use the whole reply
    if count == 1:
        cleaned = re.sub(r"^(?:【0】|\[0\])\s*", "", text).strip()
        if cleaned:
            return [cleaned]
    # Exact line-count fallback
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) == count:
        return lines
    return None


def _same_untranslated_latin(source: str, translated: str) -> bool:
    """Return True if a translation merely echoed back the same Latin token(s)."""
    norm_src = re.sub(r"[`\"'“”‘’\s]+", "", source).lower()
    norm_tr = re.sub(r"[`\"'“”‘’\s]+", "", translated).lower()
    return bool(norm_src) and norm_src == norm_tr and any("a" <= ch <= "z" for ch in norm_src)


def _is_isolated_short_snippet(text: str) -> bool:
    cleaned = _OCR_WHITESPACE.sub(" ", text).strip()
    if not cleaned:
        return False
    words = cleaned.split()
    return len(words) <= 4 and len(cleaned) <= 48


class AIInPlaceTranslateWorker(QThread):
    """Multimodal AI translation mapped onto local WinRT OCR bounding boxes for true in-place rendering."""

    stage_changed = Signal(str)
    finished_ok = Signal(str, str, str, list)  # (translated_text, source_ocr_text, meta_label, translated_blocks)
    failed = Signal(str)

    def __init__(self, cfg: AppConfig, png_bytes: bytes | QImage, parent=None) -> None:
        super().__init__(parent)
        self._cfg = cfg
        self._png_bytes = png_bytes
        self._request = CancellableRequest()

    def cancel(self) -> None:
        self._request.cancel()

    def _call_ai_once(self, prompt: str) -> str:
        if not self._cfg.api_key:
            raise RuntimeError("未填写 API Key，请在托盘右键「设置」中填写。")
        url = _endpoint_url(self._cfg.api_base_url)
        headers = {
            "Authorization": f"Bearer {self._cfg.api_key}",
            "Content-Type": "application/json",
        }
        messages = _resolve_image_refs([build_image_user_message(self._png_bytes, prompt)])
        payload = _build_payload(self._cfg, messages, thinking_effort="off", stream=False)
        resp = self._request.run(
            lambda client: client.post(url, headers=headers, json=payload, timeout=_STREAM_TIMEOUT),
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"接口报错 ({resp.status_code})：{resp.text[:300]}")
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            return ""
        return str((choices[0].get("message") or {}).get("content") or "").strip()

    def run(self) -> None:
        try:
            self.stage_changed.emit("定位文字区域…")
            ocr_res = local_ocr_detailed_cached(self._png_bytes)
            if self._request.cancelled:
                return
            blocks = merge_ocr_lines_into_blocks(ocr_res.lines, ocr_res.img_width, ocr_res.img_height)
            src_text = "\n\n".join(b.text for b in blocks) if blocks else ocr_res.text

            foreign_indices = [
                i for i, b in enumerate(blocks) if _classify_block_source_lang(b.text) is not None
            ]

            # All detected blocks are already Chinese -> no need to translate or spend tokens
            if blocks and not foreign_indices:
                full_zh = "\n\n".join(b.text for b in blocks)
                if not self._request.cancelled:
                    self.finished_ok.emit(full_zh, src_text, "已是中文", [])
                return

            self.stage_changed.emit("AI 精译中…")
            if foreign_indices:
                numbered = "\n".join(
                    f"【{k}】 {_OCR_WHITESPACE.sub(' ', blocks[idx].text).strip()}"
                    for k, idx in enumerate(foreign_indices)
                )
                single_short = (
                    len(foreign_indices) == 1
                    and _is_isolated_short_snippet(blocks[foreign_indices[0]].text)
                )
                short_hint = (
                    "\n注意：用户本次专门框选了这一个短词/短语进行翻译。"
                    "即使它形似代码、驼峰命名、缩写或品牌/合成词，也必须给出简明中文译文或字面释义，"
                    "不要原样照抄原文，也不要用反引号包裹。"
                    if single_short
                    else ""
                )
                prompt = (
                    f"{self._cfg.translate_prompt.strip()}\n\n"
                    "下面是截图中要逐块覆盖的文字。按上面的要求翻译，但优先遵守以下输出格式：\n"
                    "每段以原编号 【0】、【1】… 开头，逐条对应。"
                    "只输出编号和对应译文，不合并、不省略、不添加编号或额外说明。"
                    f"{short_hint}\n\n"
                    f"{numbered}"
                )
                raw = self._call_ai_once(prompt)
                if self._request.cancelled:
                    return
                parsed = _parse_ai_tagged_blocks(raw, len(foreign_indices))
                if parsed is not None:
                    if single_short:
                        src_single = _OCR_WHITESPACE.sub(" ", blocks[foreign_indices[0]].text).strip()
                        tr_single = parsed[0].strip().strip("`").strip()
                        if _same_untranslated_latin(src_single, tr_single):
                            retry_raw = self._call_ai_once(
                                f"请直接把「{src_single}」翻译为简短中文（若是驼峰合成词、缩写或造词，"
                                "按词根意译/直译为 2–8 字中文）。只输出中文译文，不要原文、不要反引号、不要解释。"
                            )
                            if self._request.cancelled:
                                return
                            retry_clean = _AI_TAG_RE.sub("", retry_raw).strip().strip("`").strip()
                            if retry_clean:
                                tr_single = retry_clean
                        parsed[0] = tr_single
                    tr_map = {
                        idx: (parsed[k] or blocks[idx].text)
                        for k, idx in enumerate(foreign_indices)
                    }
                    tblocks: list[TranslatedBlock] = []
                    full_parts: list[str] = []
                    for i, b in enumerate(blocks):
                        if i in tr_map:
                            tr_txt = tr_map[i]
                            tblocks.append(
                                TranslatedBlock(
                                    source_text=b.text,
                                    translated_text=tr_txt,
                                    x=b.x,
                                    y=b.y,
                                    w=b.w,
                                    h=b.h,
                                    line_count=b.line_count,
                                    avg_line_h=b.avg_line_h,
                                )
                            )
                            full_parts.append(tr_txt)
                        else:
                            full_parts.append(b.text)
                    self.finished_ok.emit("\n\n".join(full_parts), src_text, "AI 精译", tblocks)
                    return
                # Tag parsing fallback: clean tags and return plain translated text
                cleaned_plain = _AI_TAG_RE.sub("", raw).strip() or raw
                self.finished_ok.emit(cleaned_plain, src_text, "AI 精译", [])
                return

            # No WinRT blocks detected (e.g. stylized/artistic/manga font): pure multimodal image translation
            raw_img = self._call_ai_once(self._cfg.translate_prompt)
            if self._request.cancelled:
                return
            if not raw_img:
                self.failed.emit("未识别到可翻译的外文内容。")
                return
            self.finished_ok.emit(raw_img, src_text, "AI 识图精译", [])
        except httpx.TimeoutException:
            if not self._request.cancelled:
                self.failed.emit("请求超时，请检查网络或代理设置。")
        except Exception as exc:
            if not self._request.cancelled:
                self.failed.emit(f"AI 翻译失败：{exc}")


def _make_probe_png() -> bytes:
    """Create a tiny valid 32x32 PNG for verifying multimodal vision support."""
    img = QImage(32, 32, QImage.Format.Format_RGB32)
    img.fill(0xFFFFFFFF)
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    return bytes(buf.data())


def _extract_choice_text(data: Any) -> str | None:
    """Extract non-empty reply text from an OpenAI-compatible chat completion JSON."""
    if not isinstance(data, dict):
        return None
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    msg = choices[0].get("message")
    if not isinstance(msg, dict):
        return None
    content = msg.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip()
    if isinstance(content, list):
        parts = [
            str(part.get("text") or "").strip()
            for part in content
            if isinstance(part, dict) and str(part.get("text") or "").strip()
        ]
        if parts:
            return " ".join(parts)
    reasoning = msg.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning.strip():
        return reasoning.strip()
    return None


def test_api_connection(cfg: AppConfig, request: CancellableRequest | None = None) -> tuple[bool, str]:
    if not cfg.api_key.strip():
        return False, "请先填写 API Key。"
    url = _endpoint_url(cfg.api_base_url)
    headers = {
        "Authorization": f"Bearer {cfg.api_key.strip()}",
        "Content-Type": "application/json",
    }
    probe_msg = build_image_user_message(_make_probe_png(), "这是识图连通测试，请仅回复 OK")
    messages = _resolve_image_refs([probe_msg])
    payload = _build_payload(
        cfg,
        messages,
        thinking_effort="off",
        stream=False,
    )
    payload["max_tokens"] = 16
    try:
        resp = (request or CancellableRequest()).run(
            lambda client: client.post(url, headers=headers, json=payload, timeout=httpx.Timeout(15.0)),
        )
        if resp.status_code >= 400:
            return False, f"HTTP {resp.status_code}: {resp.text[:200]}"
        try:
            data = resp.json()
        except ValueError:
            return False, f"接口返回了非 JSON 内容：{resp.text[:160]}"
        if isinstance(data, dict) and data.get("error"):
            return False, f"接口返回错误：{str(data.get('error'))[:200]}"
        text = _extract_choice_text(data)
        if not text:
            return False, "接口返回 HTTP 200，但响应中无有效模型回复（请检查 Base URL 与模型名）。"
        preview = text.splitlines()[0][:24]
        return True, f"识图连通成功（模型返回：{preview}）"
    except Exception as exc:
        return False, f"连接失败：{exc}"
