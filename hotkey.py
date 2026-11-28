from __future__ import annotations

import ctypes
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes

from PySide6.QtCore import QAbstractNativeEventFilter, QObject, Qt, Signal
from PySide6.QtGui import QKeyEvent

WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

_user32 = ctypes.windll.user32

_SPECIAL_VK: dict[str, int] = {
    "F1": 0x70,
    "F2": 0x71,
    "F3": 0x72,
    "F4": 0x73,
    "F5": 0x74,
    "F6": 0x75,
    "F7": 0x76,
    "F8": 0x77,
    "F9": 0x78,
    "F10": 0x79,
    "F11": 0x7A,
    "F12": 0x7B,
    "SPACE": 0x20,
    "TAB": 0x09,
    "INSERT": 0x2D,
    "DELETE": 0x2E,
    "HOME": 0x24,
    "END": 0x23,
    "PAGEUP": 0x21,
    "PAGEDOWN": 0x22,
    "PRINTSCREEN": 0x2C,
    "`": 0xC0,
    "-": 0xBD,
    "=": 0xBB,
    "[": 0xDB,
    "]": 0xDD,
    "\\": 0xDC,
    ";": 0xBA,
    "'": 0xDE,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
}

_QT_KEY_NAMES: dict[int, str] = {
    int(Qt.Key.Key_F1): "F1",
    int(Qt.Key.Key_F2): "F2",
    int(Qt.Key.Key_F3): "F3",
    int(Qt.Key.Key_F4): "F4",
    int(Qt.Key.Key_F5): "F5",
    int(Qt.Key.Key_F6): "F6",
    int(Qt.Key.Key_F7): "F7",
    int(Qt.Key.Key_F8): "F8",
    int(Qt.Key.Key_F9): "F9",
    int(Qt.Key.Key_F10): "F10",
    int(Qt.Key.Key_F11): "F11",
    int(Qt.Key.Key_F12): "F12",
    int(Qt.Key.Key_Space): "Space",
    int(Qt.Key.Key_Tab): "Tab",
    int(Qt.Key.Key_Backtab): "Tab",
    int(Qt.Key.Key_Insert): "Insert",
    int(Qt.Key.Key_Delete): "Delete",
    int(Qt.Key.Key_Home): "Home",
    int(Qt.Key.Key_End): "End",
    int(Qt.Key.Key_PageUp): "PageUp",
    int(Qt.Key.Key_PageDown): "PageDown",
    int(Qt.Key.Key_Print): "PrintScreen",
    int(Qt.Key.Key_QuoteLeft): "`",
    int(Qt.Key.Key_Minus): "-",
    int(Qt.Key.Key_Equal): "=",
    int(Qt.Key.Key_BracketLeft): "[",
    int(Qt.Key.Key_BracketRight): "]",
    int(Qt.Key.Key_Backslash): "\\",
    int(Qt.Key.Key_Semicolon): ";",
    int(Qt.Key.Key_Apostrophe): "'",
    int(Qt.Key.Key_Comma): ",",
    int(Qt.Key.Key_Period): ".",
    int(Qt.Key.Key_Slash): "/",
}


def parse_hotkey(shortcut: str) -> tuple[int, int] | None:
    parts = [p.strip() for p in shortcut.split("+") if p.strip()]
    if not parts:
        return None

    mods = 0
    vk: int | None = None
    for part in parts:
        upper = part.upper()
        if upper in ("CTRL", "CONTROL"):
            mods |= MOD_CONTROL
        elif upper == "ALT":
            mods |= MOD_ALT
        elif upper == "SHIFT":
            mods |= MOD_SHIFT
        elif upper in ("WIN", "META", "SUPER"):
            mods |= MOD_WIN
        elif len(upper) == 1 and ("A" <= upper <= "Z" or "0" <= upper <= "9"):
            vk = ord(upper)
        elif upper in _SPECIAL_VK:
            vk = _SPECIAL_VK[upper]
        else:
            return None

    if vk is None:
        return None
    return (mods | MOD_NOREPEAT, vk)


def qt_key_event_to_shortcut(event: QKeyEvent) -> str | None:
    key = event.key()
    if key in (
        Qt.Key.Key_Control,
        Qt.Key.Key_Shift,
        Qt.Key.Key_Alt,
        Qt.Key.Key_Meta,
        Qt.Key.Key_Escape,
        Qt.Key.Key_Return,
        Qt.Key.Key_Enter,
        Qt.Key.Key_Backspace,
        Qt.Key.Key_unknown,
    ):
        return None

    key_name: str | None = None
    if Qt.Key.Key_A <= key <= Qt.Key.Key_Z:
        key_name = chr(ord("A") + (int(key) - int(Qt.Key.Key_A)))
    elif Qt.Key.Key_0 <= key <= Qt.Key.Key_9:
        key_name = chr(ord("0") + (int(key) - int(Qt.Key.Key_0)))
    elif int(key) in _QT_KEY_NAMES:
        key_name = _QT_KEY_NAMES[int(key)]
    else:
        return None

    mods = event.modifiers()
    parts: list[str] = []
    if mods & Qt.KeyboardModifier.ControlModifier:
        parts.append("Ctrl")
    if mods & Qt.KeyboardModifier.AltModifier:
        parts.append("Alt")
    if mods & Qt.KeyboardModifier.ShiftModifier:
        parts.append("Shift")
    if mods & Qt.KeyboardModifier.MetaModifier:
        parts.append("Win")

    # Prevent plain letters/digits from stealing normal typing; allow bare F1-F12 / PrintScreen.
    if not parts and key_name not in {f"F{i}" for i in range(1, 13)} and key_name != "PrintScreen":
        return None

    parts.append(key_name)
    return "+".join(parts)


class GlobalHotkeyManager(QObject, QAbstractNativeEventFilter):
    triggered = Signal()

    def __init__(self, hotkey_id: int = 1001, parent: QObject | None = None) -> None:
        QObject.__init__(self, parent)
        QAbstractNativeEventFilter.__init__(self)
        self._hotkey_ids = (hotkey_id, hotkey_id + 1)
        self._hotkey_id = hotkey_id
        self._registered = False
        self._current_shortcut = ""

    @property
    def current_shortcut(self) -> str:
        return self._current_shortcut

    def register(self, shortcut: str) -> bool:
        try:
            with self.stage_change(shortcut):
                pass
        except (ValueError, RuntimeError):
            return False
        return True

    @contextmanager
    def stage_change(self, shortcut: str) -> Iterator[None]:
        """Hold a replacement hotkey until the caller commits its settings."""
        parsed = parse_hotkey(shortcut)
        if parsed is None:
            raise ValueError("截图快捷键格式无效，请重新录制。")
        if self._registered and parsed == parse_hotkey(self._current_shortcut):
            yield
            self._current_shortcut = shortcut
            return

        next_id = self._hotkey_id
        if self._registered:
            next_id = next(hid for hid in self._hotkey_ids if hid != self._hotkey_id)
        if not _user32.RegisterHotKey(None, next_id, *parsed):
            raise RuntimeError(f"Windows 无法注册 {shortcut}，这个组合键可能已被占用。请换一个再保存。")

        committed = False
        try:
            yield
            self.unregister()
            self._hotkey_id = next_id
            self._registered = True
            self._current_shortcut = shortcut
            committed = True
        finally:
            if not committed:
                _user32.UnregisterHotKey(None, next_id)

    def unregister(self) -> None:
        if self._registered:
            _user32.UnregisterHotKey(None, self._hotkey_id)
            self._registered = False
            self._current_shortcut = ""

    def nativeEventFilter(self, event_type, message):  # type: ignore[override]
        if event_type == b"windows_generic_MSG" or event_type == "windows_generic_MSG":
            msg = ctypes.cast(int(message), ctypes.POINTER(wintypes.MSG)).contents
            if self._registered and msg.message == WM_HOTKEY and msg.wParam == self._hotkey_id:
                self.triggered.emit()
                return True, 0
        return False, 0


class SessionHotkeyFilter(QObject, QAbstractNativeEventFilter):
    """Temporary scoped Win32 hotkeys used while CaptureOverlay stays non-activating (WS_EX_NOACTIVATE)."""

    activated = Signal(int)

    def __init__(self, parent: QObject | None = None) -> None:
        QObject.__init__(self, parent)
        QAbstractNativeEventFilter.__init__(self)
        self._registered_ids: set[int] = set()

    def register_bindings(self, bindings: dict[int, tuple[int, int]]) -> None:
        self.unregister_all()
        for hid, (mods, vk) in bindings.items():
            if _user32.RegisterHotKey(None, hid, mods, vk):
                self._registered_ids.add(hid)
            else:
                logging.getLogger(__name__).warning("Could not register capture hotkey (modifiers=%#x, key=%#x)", mods, vk)

    def unregister_all(self) -> None:
        for hid in list(self._registered_ids):
            _user32.UnregisterHotKey(None, hid)
        self._registered_ids.clear()

    def nativeEventFilter(self, event_type, message):  # type: ignore[override]
        if not self._registered_ids:
            return False, 0
        if event_type == b"windows_generic_MSG" or event_type == "windows_generic_MSG":
            msg = ctypes.cast(int(message), ctypes.POINTER(wintypes.MSG)).contents
            if msg.message == WM_HOTKEY and int(msg.wParam) in self._registered_ids:
                self.activated.emit(int(msg.wParam))
                return True, 0
        return False, 0
