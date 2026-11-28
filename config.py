from __future__ import annotations

import base64
import ctypes
import json
import os
import sys
import tempfile
import winreg
from contextlib import suppress
from ctypes import wintypes
from dataclasses import asdict, dataclass
from pathlib import Path

from app_paths import config_dir, is_frozen, runtime_dir

APP_DIR = runtime_dir()
CONFIG_PATH = config_dir() / "config.json"
AUTOSTART_VALUE_NAME = "MinimalAIScreenshot"
RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"

# The API key is never written to disk in plaintext. It is stored in config.json as a
# Windows DPAPI blob bound to the current Windows user account.
_ENC_KEY_FIELD = "api_key_dpapi"
_DPAPI_ENTROPY = b"MinimalAIScreenshot.api_key.v1"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


_crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_crypt32.CryptProtectData.argtypes = [
    ctypes.POINTER(_DataBlob),
    wintypes.LPCWSTR,
    ctypes.POINTER(_DataBlob),
    ctypes.c_void_p,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(_DataBlob),
]
_crypt32.CryptProtectData.restype = wintypes.BOOL
_crypt32.CryptUnprotectData.argtypes = [
    ctypes.POINTER(_DataBlob),
    ctypes.c_void_p,
    ctypes.POINTER(_DataBlob),
    ctypes.c_void_p,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(_DataBlob),
]
_crypt32.CryptUnprotectData.restype = wintypes.BOOL
_kernel32.LocalFree.argtypes = [ctypes.c_void_p]
_kernel32.LocalFree.restype = ctypes.c_void_p


def _blob_from_bytes(data: bytes) -> tuple[_DataBlob, ctypes.Array]:
    buf = ctypes.create_string_buffer(data, len(data))
    return _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _dpapi_encrypt(plain: str) -> str:
    data_in, _buf_in = _blob_from_bytes(plain.encode("utf-8"))
    entropy, _buf_ent = _blob_from_bytes(_DPAPI_ENTROPY)
    data_out = _DataBlob()
    ok = _crypt32.CryptProtectData(
        ctypes.byref(data_in),
        "MinimalAIScreenshot",
        ctypes.byref(entropy),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(data_out),
    )
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return base64.b64encode(ctypes.string_at(data_out.pbData, data_out.cbData)).decode("ascii")
    finally:
        _kernel32.LocalFree(ctypes.cast(data_out.pbData, ctypes.c_void_p))


def _dpapi_decrypt(encoded: str) -> str:
    data_in, _buf_in = _blob_from_bytes(base64.b64decode(encoded))
    entropy, _buf_ent = _blob_from_bytes(_DPAPI_ENTROPY)
    data_out = _DataBlob()
    ok = _crypt32.CryptUnprotectData(
        ctypes.byref(data_in),
        None,
        ctypes.byref(entropy),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(data_out),
    )
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(data_out.pbData, data_out.cbData).decode("utf-8")
    finally:
        _kernel32.LocalFree(ctypes.cast(data_out.pbData, ctypes.c_void_p))

_LEGACY_TRANSLATE_PROMPT = (
    "将图片中的外文直接、自然地翻译为中文。\n"
    "规则：1) 不要任何开场白、客套或重复原文；2) 保持清晰段落与界面层级；"
    "3) 代码/命令/参数名保留原文并用反引号包裹，数学公式保留 LaTeX；"
    "4) 若内容明显是报错弹窗或关键警告，译文末尾用 1 句简短中文点明原因或处理建议。"
)

DEFAULT_TRANSLATE_PROMPT = (
    "将图片中的外文直接、自然地翻译为中文。\n"
    "规则：1) 不要任何开场白、客套或重复原文；2) 保持清晰段落与界面层级；"
    "3) 代码/命令/参数名保留原文并用反引号包裹，数学公式用 Unicode 纯文本表达（如 x²、√、≤），不要输出 LaTeX；"
    "4) 若内容明显是报错弹窗或关键警告，译文末尾用 1 句简短中文点明原因或处理建议。"
)

DEFAULT_OCR_PROMPT = (
    "精确提取图片中的所有文字。\n"
    "规则：1) 只输出提取后的纯内容，严禁任何开场白、解释或补充说明；"
    "2) 忠实保留原有换行、缩进、列表、表格、代码块（用 ``` 包裹）与公式（LaTeX）。"
)

DEFAULT_ANNOTATE_PROMPT = (
    "用户在截图中用醒目标注（如红框、箭头或画笔）标出了看不懂或关注的位置，点击了「? 解惑」。\n"
    "请结合整张截图上下文，主动判断用户最可能疑惑的点并直接讲明白：\n"
    "1) 第一行直接用 1 句话给出最核心的结论/大白话解释（可加粗关键词）；\n"
    "2) 紧接着用最多 2–3 条简短要点补充关键背景、原因或可执行建议（报错给修法、开关给建议、代码/图表给结论）；\n"
    "3) 公式用 Unicode 纯文本（如 x²、√、≤），不要输出 LaTeX；不要寒暄、不要复述图上显而易见的废话；\n"
    "4) 在回答最末尾另起一行，严格按格式给出 2 个用户可能还想点一下的极短延伸问题（每个 4–10 字）：\n"
    "<<<SUGGEST: 延伸问题1 | 延伸问题2>>>"
)

DEFAULT_EXPLAIN_PROMPT = (
    "用户在浏览屏幕时遇到疑惑的地方，顺手框选了这片区域并点击了「? 解惑」（没有打字）。\n"
    "请先迅速判断这张图里最值得解释的核心内容，像懂行的朋友一样直接帮他讲明白：\n"
    "- 若是报错/日志/终端：直接说出了什么错、最可能原因、1–2 步怎么修；\n"
    "- 若是生词/术语/缩写/外文梗/概念：用大白话讲清它是什么、在这里指什么；\n"
    "- 若是软件界面/按钮/设置开关：说清点了/开了会怎样、一般建议怎么选；\n"
    "- 若是代码/图表/公式：直接提炼核心意思与结论，别逐行念流水账；\n"
    "- 若是物品/人物/作品/梗图：认出是什么并简明介绍背景。\n"
    "输出要求：\n"
    "1) 第一行用 1 句话直接说清核心结论（可加粗重点）；\n"
    "2) 再补最多 2–3 条短要点，口语清晰，绝不寒暄、绝不写长篇大论；\n"
    "3) 数学公式用 Unicode 纯文本（如 x²、√、≤），不用 LaTeX；\n"
    "4) 在回答最末尾另起一行，严格按格式给出 2 个用户最可能想继续点一下的极短延伸问题（每个 4–10 字）：\n"
    "<<<SUGGEST: 延伸问题1 | 延伸问题2>>>"
)


@dataclass
class AppConfig:
    hotkey: str = "Alt+A"
    translate_engine: str = "google"  # "google" | "ai"
    ocr_engine: str = "local"  # "local" | "ai"
    api_base_url: str = "https://api.deepseek.com/v1"
    api_key: str = ""  # kept in memory only; persisted encrypted via DPAPI
    model: str = "deepseek-flash"
    thinking_effort: str = "off"  # initial `?` explain effort: "off" | "low" | "high"
    followup_thinking_effort: str = "low"  # follow-up / chip effort: "off" | "low" | "high"
    followup_web_search: bool = True  # enable DeepSeek native web search on follow-ups
    translate_prompt: str = DEFAULT_TRANSLATE_PROMPT
    ocr_prompt: str = DEFAULT_OCR_PROMPT
    ocr_auto_copy: bool = True
    save_dir: str = ""
    auto_start: bool = False
    max_tokens: int = 4096
    record_capture_mode: str = "auto"  # "auto" | "compatibility"

    def normalized(self) -> "AppConfig":
        self.hotkey = (self.hotkey or "Alt+A").strip()
        if self.translate_engine not in ("google", "ai"):
            self.translate_engine = "google"
        if self.ocr_engine not in ("local", "ai"):
            self.ocr_engine = "local"
        self.api_base_url = (self.api_base_url or "https://api.deepseek.com/v1").strip().rstrip("/")
        self.api_key = (self.api_key or "").strip()
        self.model = (self.model or "deepseek-flash").strip()
        if self.thinking_effort not in ("off", "low", "high"):
            self.thinking_effort = "off"
        if self.followup_thinking_effort not in ("off", "low", "high"):
            self.followup_thinking_effort = "low"
        self.followup_web_search = bool(self.followup_web_search)
        if not self.translate_prompt.strip() or self.translate_prompt.strip() == _LEGACY_TRANSLATE_PROMPT.strip():
            self.translate_prompt = DEFAULT_TRANSLATE_PROMPT
        if not self.ocr_prompt.strip():
            self.ocr_prompt = DEFAULT_OCR_PROMPT
        self.ocr_auto_copy = bool(self.ocr_auto_copy)
        if not self.save_dir.strip():
            self.save_dir = str(Path.home() / "Pictures")
        self.max_tokens = max(512, min(16384, int(self.max_tokens or 4096)))
        if self.record_capture_mode not in ("auto", "compatibility"):
            self.record_capture_mode = "auto"
        return self


def load_config() -> AppConfig:
    if not CONFIG_PATH.exists():
        cfg = AppConfig().normalized()
        save_config(cfg)
        return cfg

    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("config root is not an object")
    except Exception:
        # Keep the unreadable file for manual recovery instead of silently overwriting it later.
        try:
            os.replace(CONFIG_PATH, CONFIG_PATH.with_name("config.corrupt.json"))
        except OSError:
            pass
        cfg = AppConfig().normalized()
        cfg.auto_start = is_autostart_enabled()
        return cfg

    valid_fields = {f for f in AppConfig.__dataclass_fields__}
    filtered = {k: v for k, v in raw.items() if k in valid_fields and k != "api_key"}
    try:
        cfg = AppConfig(**filtered).normalized()
    except Exception:
        cfg = AppConfig().normalized()

    needs_migration = False
    enc = raw.get(_ENC_KEY_FIELD)
    if isinstance(enc, str) and enc:
        try:
            cfg.api_key = _dpapi_decrypt(enc).strip()
        except Exception:
            cfg.api_key = ""  # blob from another Windows user/machine; ask the user to re-enter
    legacy_plain = raw.get("api_key")
    if isinstance(legacy_plain, str):
        if legacy_plain.strip() and not cfg.api_key:
            cfg.api_key = legacy_plain.strip()
        needs_migration = True  # strip the plaintext field from disk

    cfg.auto_start = is_autostart_enabled()
    if needs_migration:
        try:
            save_config(cfg)
        except Exception:
            pass
    return cfg


def save_config(cfg: AppConfig) -> None:
    cfg.normalized()
    data = asdict(cfg)
    api_key = data.pop("api_key", "")
    if api_key:
        data[_ENC_KEY_FIELD] = _dpapi_encrypt(api_key)

    # Sync a sibling temporary file before replacing the previous configuration.
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=CONFIG_PATH.parent,
            prefix=f".{CONFIG_PATH.name}.", suffix=".tmp", delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, CONFIG_PATH)
    finally:
        if tmp_path is not None:
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)


def _autostart_command() -> str:
    if is_frozen():
        return f'"{Path(sys.executable).resolve()}"'
    pythonw = APP_DIR / ".venv" / "Scripts" / "pythonw.exe"
    if not pythonw.exists():
        pythonw = Path(sys.executable)
    main_py = APP_DIR / "main.py"
    return f'"{pythonw}" "{main_py}"'


def is_autostart_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, AUTOSTART_VALUE_NAME)
            return bool(val)
    except OSError:
        return False


def set_autostart(enabled: bool) -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, AUTOSTART_VALUE_NAME, 0, winreg.REG_SZ, _autostart_command())
            else:
                try:
                    winreg.DeleteValue(key, AUTOSTART_VALUE_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False
