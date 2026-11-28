from __future__ import annotations

import asyncio
import hashlib
import re
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QColor, QImage, QPainter

from http_runtime import CancellableRequest

_CJK_CHAR = r"[\u4e00-\u9fff\u3400-\u4dbf\u3000-\u30ff\uff00-\uffef]"
_CJK_JOIN_RE = re.compile(_CJK_CHAR)
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_HANGUL_RE = re.compile(r"[\uac00-\ud7af]")
_FOREIGN_WORD_RE = re.compile(r"[A-Za-z\u00c0-\u024f\u0400-\u04ff\u0600-\u06ff]{2,}")
_CJK_SPACE_RE = re.compile(rf"({_CJK_CHAR})\s+({_CJK_CHAR})")
_CJK_PUNCT_L_RE = re.compile(rf"({_CJK_CHAR})\s+([,.;:!?()\[\]{{}}/%+-])")
_CJK_PUNCT_R_RE = re.compile(rf"([,.;:!?()\[\]{{}}/%+-])\s+({_CJK_CHAR})")
_BULLET_START_RE = re.compile(r"^(?:[•●▪▸►▶✓✔✗✘★☆\-–—*+]\s+|\d{1,3}[.)、]\s*)")
_HYPHEN_END_RE = re.compile(r"[A-Za-z]-$")
_LOWER_START_RE = re.compile(r"^[a-z]")
_TAG_BLOCK_RE = re.compile(r"[【\[［]\s*(\d{5,9})\s*[】\]］]")
_TRANSLATE_BATCH_CHARS = 3500


@dataclass
class OCRWord:
    text: str
    # Normalized [0.0, 1.0] bounding box in original screenshot coordinates
    x: float
    y: float
    w: float
    h: float


@dataclass
class OCRLine:
    text: str
    # Normalized [0.0, 1.0] bounding box in original screenshot coordinates
    x: float
    y: float
    w: float
    h: float
    words: list[OCRWord] = field(default_factory=list)


@dataclass
class OCRBlock:
    text: str
    x: float
    y: float
    w: float
    h: float
    line_count: int = 1
    avg_line_h: float = 0.0


@dataclass
class OCRResult:
    text: str
    engine_label: str
    lines: list[OCRLine] = field(default_factory=list)
    img_width: int = 0
    img_height: int = 0


@dataclass
class TranslatedBlock:
    source_text: str
    translated_text: str
    x: float
    y: float
    w: float
    h: float
    line_count: int = 1
    avg_line_h: float = 0.0

_GOOGLE_TRANS_URL = "https://translate.googleapis.com/translate_a/single"

_GOOGLE_TIMEOUT = httpx.Timeout(connect=8.0, read=12.0, write=8.0, pool=8.0)
_GOOGLE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
_AVAIL_OCR_LANGS: list[str] | None = None


def _clean_ocr_line(text: str) -> str:
    """Remove artificial spaces inserted by Windows OCR between CJK characters."""
    s = text.strip()
    if not s:
        return ""
    prev = None
    while prev != s:
        prev = s
        s = _CJK_SPACE_RE.sub(r"\1\2", s)
    s = _CJK_PUNCT_L_RE.sub(r"\1\2", s)
    s = _CJK_PUNCT_R_RE.sub(r"\1\2", s)
    return s.strip()


def _prepare_ocr_image(source: bytes | QImage) -> tuple[QImage, int, int, int, float]:
    img = QImage(source) if isinstance(source, QImage) else QImage.fromData(source)
    img.setDevicePixelRatio(1.0)
    if img.isNull():
        raise ValueError("无法解析截图图像数据。")

    # Pad tight crops with edge color so characters touching borders are not clipped
    pad = 16
    w, h = img.width(), img.height()
    edge_color = QColor(img.pixel(0, 0)) if (w > 0 and h > 0) else QColor("#FFFFFF")
    padded = QImage(w + pad * 2, h + pad * 2, QImage.Format.Format_ARGB32_Premultiplied)
    padded.fill(edge_color)
    painter = QPainter(padded)
    painter.drawImage(pad, pad, img)
    painter.end()

    from winrt.windows.media.ocr import OcrEngine

    pw, ph = padded.width(), padded.height()
    scale = min(2.0 if pw < 1600 and ph < 1100 else 1.0,
                OcrEngine.max_image_dimension / max(pw, ph))
    if scale != 1.0:
        padded = padded.scaled(
            max(1, round(pw * scale)), max(1, round(ph * scale)),
            Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation,
        )
        scale = padded.width() / pw

    if padded.format() != QImage.Format.Format_ARGB32_Premultiplied:
        padded = padded.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    return padded, w, h, pad, scale


def _qimage_to_software_bitmap(img: QImage):
    from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap

    w, h = img.width(), img.height()
    return SoftwareBitmap.create_copy_from_buffer(
        img.constBits(),
        BitmapPixelFormat.BGRA8,
        w,
        h,
        BitmapAlphaMode.PREMULTIPLIED,
    )


def _get_available_ocr_langs() -> list[str]:
    global _AVAIL_OCR_LANGS
    if _AVAIL_OCR_LANGS is None:
        from winrt.windows.media.ocr import OcrEngine

        _AVAIL_OCR_LANGS = [lang.language_tag for lang in OcrEngine.available_recognizer_languages]
    return _AVAIL_OCR_LANGS


def _pick_lang(avail: list[str], prefixes: tuple[str, ...]) -> str | None:
    for p in prefixes:
        for tag in avail:
            if tag.lower().startswith(p.lower()):
                return tag
    return None


async def _recognize_with_tag(
    sb: Any,
    lang_tag: str | None,
    orig_w: int,
    orig_h: int,
    pad: int,
    scale: float,
) -> tuple[str, list[OCRLine]]:
    from winrt.windows.globalization import Language
    from winrt.windows.media.ocr import OcrEngine

    if lang_tag:
        engine = OcrEngine.try_create_from_language(Language(lang_tag))
    else:
        engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        return "", []
    result = await engine.recognize_async(sb)
    inv_w = 1.0 / max(1, orig_w)
    inv_h = 1.0 / max(1, orig_h)
    text_lines: list[str] = []
    ocr_lines: list[OCRLine] = []
    for line in result.lines:
        cleaned = _clean_ocr_line(line.text)
        if not cleaned:
            continue
        text_lines.append(cleaned)
        words = list(line.words) if getattr(line, "words", None) else []
        if not words:
            continue
        bx0 = min(float(w.bounding_rect.x) for w in words)
        by0 = min(float(w.bounding_rect.y) for w in words)
        bx1 = max(float(w.bounding_rect.x + w.bounding_rect.width) for w in words)
        by1 = max(float(w.bounding_rect.y + w.bounding_rect.height) for w in words)
        ox0 = max(0.0, min(float(orig_w), (bx0 / scale) - pad))
        oy0 = max(0.0, min(float(orig_h), (by0 / scale) - pad))
        ox1 = max(ox0 + 1.0, min(float(orig_w), (bx1 / scale) - pad))
        oy1 = max(oy0 + 1.0, min(float(orig_h), (by1 / scale) - pad))
        ocr_words: list[OCRWord] = []
        for w_item in words:
            w_txt = str(getattr(w_item, "text", "") or "").strip()
            if not w_txt:
                continue
            br = w_item.bounding_rect
            wx0 = max(0.0, min(float(orig_w), (float(br.x) / scale) - pad))
            wy0 = max(0.0, min(float(orig_h), (float(br.y) / scale) - pad))
            wx1 = max(wx0 + 1.0, min(float(orig_w), (float(br.x + br.width) / scale) - pad))
            wy1 = max(wy0 + 1.0, min(float(orig_h), (float(br.y + br.height) / scale) - pad))
            ocr_words.append(
                OCRWord(
                    text=w_txt,
                    x=wx0 * inv_w,
                    y=wy0 * inv_h,
                    w=(wx1 - wx0) * inv_w,
                    h=(wy1 - wy0) * inv_h,
                )
            )
        ocr_lines.append(
            OCRLine(
                text=cleaned,
                x=ox0 * inv_w,
                y=oy0 * inv_h,
                w=(ox1 - ox0) * inv_w,
                h=(oy1 - oy0) * inv_h,
                words=ocr_words,
            )
        )
    return "\n".join(text_lines).strip(), ocr_lines


def local_ocr_detailed_from_png(png_bytes: bytes | QImage) -> OCRResult:
    """Run Windows native WinRT OCR on PNG bytes, returning both text and normalized line bounds."""
    img, orig_w, orig_h, pad, scale = _prepare_ocr_image(png_bytes)
    avail = _get_available_ocr_langs()
    zh_tag = _pick_lang(avail, ("zh-Hans", "zh-CN", "zh"))
    en_tag = _pick_lang(avail, ("en-US", "en-GB", "en"))

    async def _run() -> OCRResult:
        if zh_tag:
            zh_text, zh_lines = await _recognize_with_tag(sb, zh_tag, orig_w, orig_h, pad, scale)
            cjk_cnt = len(_CJK_RE.findall(zh_text))
            latin_cnt = len(_LATIN_RE.findall(zh_text))
            total_alpha = cjk_cnt + latin_cnt
            # If text has almost no real CJK characters, English recognizer is much cleaner
            try_english = en_tag and (cjk_cnt <= 1 or (total_alpha > 0 and cjk_cnt / total_alpha < 0.12))
            if try_english:
                en_text, en_lines = await _recognize_with_tag(sb, en_tag, orig_w, orig_h, pad, scale)
                if en_text:
                    return OCRResult(en_text, "Windows 本地 OCR (EN)", en_lines, orig_w, orig_h)
            if zh_text:
                return OCRResult(zh_text, "Windows 本地 OCR (中英)", zh_lines, orig_w, orig_h)
            return OCRResult("", "Windows 本地 OCR", [], orig_w, orig_h)

        if en_tag:
            en_text, en_lines = await _recognize_with_tag(sb, en_tag, orig_w, orig_h, pad, scale)
            return OCRResult(en_text, "Windows 本地 OCR (EN)", en_lines, orig_w, orig_h)

        fb_text, fb_lines = await _recognize_with_tag(sb, None, orig_w, orig_h, pad, scale)
        return OCRResult(fb_text, "Windows 本地 OCR", fb_lines, orig_w, orig_h)

    sb = _qimage_to_software_bitmap(img)
    try:
        return asyncio.run(_run())
    finally:
        sb.close()


def local_ocr_from_png(png_bytes: bytes) -> tuple[str, str]:
    """Run Windows native WinRT OCR on PNG bytes, returning (text, engine_label)."""
    res = local_ocr_detailed_from_png(png_bytes)
    return res.text, res.engine_label


_OCR_CACHE: "OrderedDict[str | int, OCRResult]" = OrderedDict()
_OCR_INFLIGHT: dict[str | int, threading.Event] = {}
_OCR_LOCK = threading.Lock()
_OCR_CACHE_LIMIT = 8


def local_ocr_detailed_cached(png_bytes: bytes | QImage) -> OCRResult:
    """Run local OCR with deduplicated inflight work and a tiny LRU cache (retains line bounds)."""
    key = (
        png_bytes.cacheKey() if isinstance(png_bytes, QImage)
        else hashlib.blake2b(png_bytes, digest_size=16).hexdigest()
    )
    wait_ev: threading.Event | None = None
    with _OCR_LOCK:
        hit = _OCR_CACHE.get(key)
        if hit is not None:
            _OCR_CACHE.move_to_end(key)
            return hit
        ev = _OCR_INFLIGHT.get(key)
        if ev is not None:
            wait_ev = ev
        else:
            _OCR_INFLIGHT[key] = threading.Event()

    if wait_ev is not None:
        wait_ev.wait(timeout=15.0)
        with _OCR_LOCK:
            hit = _OCR_CACHE.get(key)
            if hit is not None:
                _OCR_CACHE.move_to_end(key)
                return hit
        return local_ocr_detailed_from_png(png_bytes)

    try:
        res = local_ocr_detailed_from_png(png_bytes)
        with _OCR_LOCK:
            _OCR_CACHE[key] = res
            _OCR_CACHE.move_to_end(key)
            while len(_OCR_CACHE) > _OCR_CACHE_LIMIT:
                _OCR_CACHE.popitem(last=False)
        return res
    finally:
        with _OCR_LOCK:
            ev = _OCR_INFLIGHT.pop(key, None)
            if ev is not None:
                ev.set()


def local_ocr_cached(png_bytes: bytes) -> tuple[str, str]:
    """Run cached local OCR, returning (text, engine_label)."""
    res = local_ocr_detailed_cached(png_bytes)
    return res.text, res.engine_label


_PREFETCH_LOCK = threading.Lock()
_PREFETCH_LATEST: QImage | None = None
_PREFETCH_RUNNING = False


def prefetch_local_ocr_image(img: QImage) -> None:
    """Keep one local OCR prefetch running and retain only the newest waiting selection."""
    global _PREFETCH_RUNNING, _PREFETCH_LATEST
    with _PREFETCH_LOCK:
        _PREFETCH_LATEST = QImage(img)
        if _PREFETCH_RUNNING:
            return
        _PREFETCH_RUNNING = True

    def _run() -> None:
        global _PREFETCH_RUNNING, _PREFETCH_LATEST
        while True:
            with _PREFETCH_LOCK:
                image, _PREFETCH_LATEST = _PREFETCH_LATEST, None
                if image is None:
                    _PREFETCH_RUNNING = False
                    return
            try:
                local_ocr_detailed_cached(image)
            except Exception:
                pass

    threading.Thread(target=_run, name="ocr-prefetch", daemon=True).start()


def _join_block_lines(lines: list[str]) -> str:
    out = ""
    for raw in lines:
        part = raw.strip()
        if not part:
            continue
        if not out:
            out = part
        elif _HYPHEN_END_RE.search(out) and _LOWER_START_RE.match(part):
            out = out[:-1] + part
        elif (
            out[-1] in "「『（［【《〈〔"
            or part[0] in "、。，．！？：；」』）］】》〉〕"
            or (_CJK_JOIN_RE.fullmatch(out[-1]) and _CJK_JOIN_RE.fullmatch(part[0]))
        ):
            out = out + part
        else:
            out = out + " " + part
    return out


def merge_ocr_lines_into_blocks(lines: list[OCRLine], img_w: int, img_h: int) -> list[OCRBlock]:
    """Group spatially adjacent OCR lines into coherent paragraphs for better translation & in-place overlay."""
    if not lines or img_w <= 0 or img_h <= 0:
        return []

    px_lines = [
        (ln.text, ln.x * img_w, ln.y * img_h, (ln.x + ln.w) * img_w, (ln.y + ln.h) * img_h)
        for ln in lines
        if ln.text.strip()
    ]
    px_lines.sort(key=lambda item: (item[2], item[1]))

    acc: list[dict[str, Any]] = []
    for text, x0, y0, x1, y1 in px_lines:
        w = max(1.0, x1 - x0)
        h = max(1.0, y1 - y0)
        is_bullet = bool(_BULLET_START_RE.match(text))

        best_idx = -1
        best_gap = 1e9
        if not is_bullet:
            for idx in range(len(acc) - 1, -1, -1):
                b = acc[idx]
                avg_h = b["sum_h"] / len(b["texts"])
                v_gap = y0 - b["last_y1"]
                # Stop looking far above
                if v_gap > max(h, avg_h) * 2.5:
                    continue
                # Must be vertically below the previous line (keeps side-by-side table columns separate)
                if y0 < b["last_y0"] + min(h, b["last_h"]) * 0.55:
                    continue
                if v_gap < -0.35 * min(h, avg_h) or v_gap > max(h, avg_h) * 0.95:
                    continue
                # Similar font size (keeps headings separate from body paragraphs)
                ratio = h / max(1.0, avg_h)
                if ratio < 0.62 or ratio > 1.62:
                    continue
                # Previous line ended a paragraph early (short final line with terminal punctuation)
                block_w = b["x1"] - b["x0"]
                prev_w = b["last_x1"] - b["last_x0"]
                if (
                    len(b["texts"]) >= 2
                    and prev_w < block_w * 0.72
                    and b["texts"][-1].rstrip().endswith((".", "!", "?", "。", "！", "？"))
                ):
                    continue
                # Horizontal alignment / overlap check
                overlap_x = min(x1, b["x1"]) - max(x0, b["x0"])
                tol_x = max(avg_h * 2.2, 32.0)
                left_ok = abs(x0 - b["x0"]) <= tol_x
                center_ok = abs((x0 + x1) * 0.5 - (b["x0"] + b["x1"]) * 0.5) <= tol_x
                overlap_ok = overlap_x >= min(w, block_w) * 0.30
                if not ((left_ok or center_ok) and (overlap_ok or x0 <= b["x1"] + avg_h * 0.5)):
                    continue
                if v_gap < best_gap:
                    best_gap = v_gap
                    best_idx = idx

        if best_idx >= 0:
            b = acc[best_idx]
            b["texts"].append(text)
            b["x0"] = min(b["x0"], x0)
            b["y0"] = min(b["y0"], y0)
            b["x1"] = max(b["x1"], x1)
            b["y1"] = max(b["y1"], y1)
            b["last_x0"] = x0
            b["last_y0"] = y0
            b["last_x1"] = x1
            b["last_y1"] = y1
            b["last_h"] = h
            b["sum_h"] += h
        else:
            acc.append(
                {
                    "texts": [text],
                    "x0": x0,
                    "y0": y0,
                    "x1": x1,
                    "y1": y1,
                    "last_x0": x0,
                    "last_y0": y0,
                    "last_x1": x1,
                    "last_y1": y1,
                    "last_h": h,
                    "sum_h": h,
                }
            )

    inv_w = 1.0 / img_w
    inv_h = 1.0 / img_h
    blocks: list[OCRBlock] = []
    for b in acc:
        merged = _join_block_lines(b["texts"])
        if not merged:
            continue
        n = len(b["texts"])
        blocks.append(
            OCRBlock(
                text=merged,
                x=b["x0"] * inv_w,
                y=b["y0"] * inv_h,
                w=max(1.0, b["x1"] - b["x0"]) * inv_w,
                h=max(1.0, b["y1"] - b["y0"]) * inv_h,
                line_count=n,
                avg_line_h=(b["sum_h"] / n) * inv_h,
            )
        )
    blocks.sort(key=lambda blk: (round(blk.y * img_h / 12.0), blk.x))
    return blocks


def _classify_block_source_lang(text: str) -> str | None:
    """Return source language hint for a block, or None if it is already Chinese / pure symbols."""
    if _KANA_RE.search(text) or re.search(r"[変駅図沢込辻]", text):
        return "ja"
    if _HANGUL_RE.search(text):
        return "ko"
    foreign_words = _FOREIGN_WORD_RE.findall(text)
    if not foreign_words:
        if any(c.isalpha() and not _CJK_RE.match(c) and not _LATIN_RE.match(c) for c in text):
            return "auto"
        return None
    cjk_cnt = len(_CJK_RE.findall(text))
    latin_cnt = len(_LATIN_RE.findall(text))
    # Already predominantly Chinese with only occasional embedded English identifiers (e.g. DPI, Space)
    if cjk_cnt >= 3 and latin_cnt < cjk_cnt * 1.4:
        return None
    return "auto"


def _read_tagged_translation(text: str, tags: dict[int, tuple[int, int]]) -> tuple[dict[int, str], bool]:
    # An opening marker without its matching close provides no reliable boundary.
    accepted = {marker for pair in tags.values() for marker in pair}
    markers = [(int(match[1]), match) for match in _TAG_BLOCK_RE.finditer(text) if int(match[1]) in accepted]
    counts: dict[int, int] = {}
    pieces: dict[tuple[int, int], str] = {}
    for marker, _ in markers:
        counts[marker] = counts.get(marker, 0) + 1
    for (left, start), (right, end) in zip(markers, markers[1:]):
        if counts[left] == counts[right] == 1:
            pieces[left, right] = text[start.end():end.start()].strip()
    return {index: pieces[pair] for index, pair in tags.items() if pieces.get(pair)}, bool(markers)


class _GoogleRateLimited(RuntimeError):
    pass


def _translate_block_group(
    inputs: dict[int, str], source_lang: str, target_lang: str, cancelled: Callable[[], bool],
    translate: Callable[[str, str, str], tuple[str, str, str]],
) -> tuple[dict[int, str], str, str, bool]:
    if len(inputs) == 1:
        index, text = next(iter(inputs.items()))
        translated, detected, _ = translate(text, target_lang, source_lang)
        return ({index: translated} if translated else {}), detected, "", False

    # Reserve ids that do not appear in the OCR text itself.
    used = {int(match[1]) for value in inputs.values() for match in _TAG_BLOCK_RE.finditer(value)}
    markers = (marker for marker in range(90000, 90000 + len(used) + 2 * len(inputs)) if marker not in used)
    tags = {index: (next(markers), next(markers)) for index in inputs}

    def request(indices: set[int]) -> tuple[str, str]:
        payload = "\n".join(
            f"【{start}】 {inputs[index]} 【{end}】"
            for index, (start, end) in tags.items() if index in indices
        )
        translated, detected, _ = translate(payload, target_lang, source_lang)
        return translated, detected

    translated, detected = request(set(inputs))
    mapped, has_markers = _read_tagged_translation(translated, tags)
    # A marker-free response can still serve as whole-text translation for this group.
    plain = "" if has_markers else translated
    missing = inputs.keys() - mapped.keys()
    limited = False
    if missing and not cancelled():
        try:
            if len(missing) == 1:
                index = next(iter(missing))
                piece, _, _ = translate(inputs[index], target_lang, source_lang)
                if piece:
                    mapped[index] = piece
            else:
                retry, _ = request(missing)
                recovered, has_markers = _read_tagged_translation(retry, {index: tags[index] for index in missing})
                mapped.update(recovered)
                if not mapped and not plain and not has_markers:
                    plain = retry
        except _GoogleRateLimited:
            if not mapped and not plain:
                raise
            limited = True
        except (httpx.HTTPError, RuntimeError):
            if not mapped and not plain:
                raise
    return mapped, detected, plain, limited


def google_translate_blocks(
    blocks: list[OCRBlock],
    target_lang: str | None = None,
    *,
    cancelled: Callable[[], bool] = lambda: False,
    request: CancellableRequest | None = None,
) -> tuple[list[TranslatedBlock], str, str, str]:
    """Batch-translate foreign OCR blocks into Simplified Chinese while preserving spatial mapping.

    Pure Chinese blocks are left untouched (never flipped into English and never pollute language detection).
    Returns (translated_blocks, full_translated_text, detected_source_lang, target_lang).
    """
    tl = target_lang or "zh-CN"
    if not blocks:
        return [], "", "auto", tl

    buckets: dict[str, list[int]] = {}
    for idx, blk in enumerate(blocks):
        sl_hint = _classify_block_source_lang(blk.text)
        if sl_hint is not None:
            buckets.setdefault(sl_hint, []).append(idx)

    # Every block is already Chinese / symbols -> do not translate into English!
    if not buckets:
        full_zh = "\n\n".join(b.text for b in blocks)
        return [], full_zh, "zh-CN", tl

    translated_map: dict[int, str] = {}
    plain_by_group: dict[int, str] = {}
    plain_covered: set[int] = set()
    detected_langs: list[str] = []
    last_error: httpx.HTTPError | RuntimeError | None = None

    def translate(text: str, target: str, source: str) -> tuple[str, str, str]:
        if request is None:
            return google_translate_text(text, target, source)
        return google_translate_text(text, target, source, request=request)

    limited = False
    for sl_hint, indices in buckets.items():
        if limited:
            break
        batch: dict[int, str] = {}
        batch_chars = 0
        batches: list[dict[int, str]] = []
        for index in indices:
            clean = " ".join(blocks[index].text.split())
            cost = len(clean) + 22
            if batch and batch_chars + cost > _TRANSLATE_BATCH_CHARS:
                batches.append(batch)
                batch, batch_chars = {}, 0
            batch[index] = clean
            batch_chars += cost
        if batch:
            batches.append(batch)
        for batch in batches:
            if cancelled():
                return [], "", "auto", tl
            try:
                mapped, detected, plain, limited = _translate_block_group(batch, sl_hint, tl, cancelled, translate)
            except _GoogleRateLimited as exc:
                last_error = exc
                limited = True
                break
            except (httpx.HTTPError, RuntimeError) as exc:
                last_error = exc
                continue
            if detected and detected not in detected_langs:
                detected_langs.append(detected)
            translated_map.update(mapped)
            if plain and not mapped:
                plain_by_group[next(iter(batch))] = plain
                plain_covered.update(batch)
            if limited:
                break

    src_label = "/".join(detected_langs) if detected_langs else "auto"
    if not translated_map and not plain_by_group:
        if last_error is not None:
            raise last_error
        return [], "", src_label, tl

    tblocks: list[TranslatedBlock] = []
    full_parts: list[str] = []
    for idx, b in enumerate(blocks):
        if idx in translated_map:
            tr_txt = translated_map[idx]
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
        elif idx in plain_by_group:
            full_parts.append(plain_by_group[idx])
        elif idx not in plain_covered:
            full_parts.append(b.text)

    return tblocks, "\n\n".join(full_parts), src_label, tl


def _auto_target_lang(text: str) -> str:
    # Always translate any source language into Simplified Chinese
    return "zh-CN"


def google_translate_text(
    text: str,
    target_lang: str | None = None,
    source_lang: str = "auto",
    *,
    request: CancellableRequest | None = None,
) -> tuple[str, str, str]:
    """Translate text via Google Translate public endpoint (always defaults to zh-CN).

    Returns (translated_text, detected_source_lang, target_lang).
    """
    clean = text.strip()
    tl = target_lang or "zh-CN"
    if not clean:
        return "", source_lang, tl

    resp = (request or CancellableRequest()).run(lambda client: client.post(
        _GOOGLE_TRANS_URL,
        params={"client": "gtx", "sl": source_lang, "tl": tl, "dt": "t"},
        data={"q": clean},
        headers={"User-Agent": _GOOGLE_USER_AGENT},
        timeout=_GOOGLE_TIMEOUT,
    ))
    if resp.status_code == 429:
        raise _GoogleRateLimited("翻译服务请求过于频繁，请稍后重试。")
    if resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code}")

    try:
        data = resp.json()
    except ValueError as exc:
        raise RuntimeError("翻译服务返回了非 JSON 内容，可能需要验证。") from exc
    if not isinstance(data, list) or not data or not isinstance(data[0], list):
        raise RuntimeError("翻译服务返回了无法识别的结果。")
    translated = "".join(seg[0] for seg in data[0] if isinstance(seg, list) and seg and isinstance(seg[0], str)).strip()
    detected_sl = str(data[2]) if len(data) > 2 and data[2] else source_lang
    return translated, detected_sl, tl


class LocalOCRWorker(QThread):
    finished_ok = Signal(str, str, list)  # (extracted_text, engine_label, ocr_lines)
    failed = Signal(str)

    def __init__(self, png_bytes: bytes | QImage, parent=None) -> None:
        super().__init__(parent)
        self._png_bytes = png_bytes
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        try:
            res = local_ocr_detailed_cached(self._png_bytes)
            if not self._cancelled:
                self.finished_ok.emit(res.text, res.engine_label, res.lines)
        except Exception as exc:
            if not self._cancelled:
                self.failed.emit(f"本地 OCR 失败：{exc}")


class GoogleTranslateWorker(QThread):
    stage_changed = Signal(str)
    finished_ok = Signal(str, str, str, list, int)  # text, source, label, blocks, untranslated_count
    empty_ocr = Signal(str)
    failed = Signal(str, str)  # (error_msg, source_ocr_text)

    def __init__(self, png_bytes: bytes | QImage, parent=None) -> None:
        super().__init__(parent)
        self._png_bytes = png_bytes
        self._request = CancellableRequest()

    def cancel(self) -> None:
        self._request.cancel()

    def run(self) -> None:
        src_text = ""
        try:
            self.stage_changed.emit("正在本地识别文字…")
            ocr_res = local_ocr_detailed_cached(self._png_bytes)
            if self._request.cancelled:
                return
            if not ocr_res.text.strip():
                self.empty_ocr.emit(
                    "本地 OCR 未识别到文字（可能是日文/艺术字/图片内嵌字）。"
                )
                return

            blocks = merge_ocr_lines_into_blocks(ocr_res.lines, ocr_res.img_width, ocr_res.img_height)
            src_text = "\n\n".join(b.text for b in blocks) if blocks else ocr_res.text

            self.stage_changed.emit("正在请求谷歌翻译…")
            missing = 0
            if blocks:
                tblocks, translated, src_lang, _ = google_translate_blocks(
                    blocks, target_lang="zh-CN", cancelled=lambda: self._request.cancelled, request=self._request,
                )
                if tblocks:
                    missing = sum(_classify_block_source_lang(block.text) is not None for block in blocks) - len(tblocks)
            else:
                tblocks = []
                translated, src_lang, _ = google_translate_text(src_text, target_lang="zh-CN", request=self._request)
            if self._request.cancelled:
                return
            if not translated:
                self.failed.emit("谷歌翻译未返回结果。", src_text)
                return

            if not tblocks and src_lang == "zh-CN":
                meta = "已是中文"
            else:
                meta = f"{src_lang} → 中"
            self.finished_ok.emit(translated, src_text, meta, tblocks, missing)
        except httpx.TimeoutException:
            if not self._request.cancelled:
                self.failed.emit("谷歌翻译连接超时（请检查代理或网络）。", src_text)
        except Exception as exc:
            if not self._request.cancelled:
                self.failed.emit(f"谷歌翻译失败：{exc}", src_text)
