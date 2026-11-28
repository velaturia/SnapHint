from __future__ import annotations

import ctypes
import logging
import os
import time
from ctypes import wintypes
from dataclasses import dataclass
from threading import Lock

from PySide6.QtCore import QObject, QPoint, QRect, QThread, Signal
from PySide6.QtGui import QScreen

from app_paths import comtypes_gen_dir, is_frozen
from background_tasks import background_tasks

# comtypes initializes COM on its importing thread. Import it on the GUI thread
# before workers initialize their own multithreaded apartments.
try:
    import comtypes
except ImportError:
    comtypes = None

_LOG = logging.getLogger(__name__)
_UIA_MODULE_LOCK = Lock()

user32 = ctypes.WinDLL("user32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)

DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14

GW_HWNDNEXT = 2
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000
LWA_ALPHA = 0x00000002

# Desktop wallpaper / hidden system shell helper classes to skip
SKIP_CLASSES = frozenset(
    {
        "Progman",
        "WorkerW",
        "EdgeUiInputTopWndClass",
        "EdgeUiInputWndClass",
        "Shell_InputSwitchTopLevelWindow",
        "Windows.UI.Core.CoreWindow",
        "MultitaskingViewFrame",
        "ForegroundStaging",
        "ApplicationManager_DesktopShellWindow",
    }
)

# UI Automation Property IDs
UIA_BoundingRectanglePropertyId = 30001
UIA_ControlTypePropertyId = 30003
UIA_IsOffscreenPropertyId = 30022

# UI Automation ControlType IDs for meaningful visual containers/sub-panels
UIA_CONTAINER_TYPES = frozenset(
    {
        50004,  # Edit
        50006,  # Image
        50008,  # List
        50009,  # Menu
        50017,  # StatusBar
        50018,  # Tab
        50019,  # TabItem (only when reasonably sized)
        50021,  # ToolBar
        50023,  # Tree
        50025,  # Custom (Electron / Qt / WPF / WeChat sub-panels)
        50026,  # Group (cards / sections)
        50028,  # DataGrid
        50030,  # Document (browser viewport / editor canvas)
        50032,  # Window (in-app dialogs / floating sub-windows)
        50033,  # Pane (sidebars / split panels)
        50036,  # Table
        50037,  # TitleBar
    }
)
UIA_CARD_ITEM_TYPES = frozenset(
    {
        50007,  # ListItem (chat messages / feed cards when large enough)
        50024,  # TreeItem
    }
)

class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL,
    wintypes.HMONITOR,
    wintypes.HDC,
    ctypes.POINTER(wintypes.RECT),
    wintypes.LPARAM,
)

# Explicit 64-bit safe Win32 signatures
user32.GetTopWindow.argtypes = [wintypes.HWND]
user32.GetTopWindow.restype = wintypes.HWND

user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindow.restype = wintypes.HWND

user32.EnumChildWindows.argtypes = [wintypes.HWND, WNDENUMPROC, wintypes.LPARAM]
user32.EnumChildWindows.restype = wintypes.BOOL

user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL

user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL

user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD

user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int

user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = wintypes.LONG

user32.GetLayeredWindowAttributes.argtypes = [
    wintypes.HWND,
    ctypes.POINTER(wintypes.COLORREF),
    ctypes.POINTER(wintypes.BYTE),
    ctypes.POINTER(wintypes.DWORD),
]
user32.GetLayeredWindowAttributes.restype = wintypes.BOOL

user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL

user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFOEXW)]
user32.GetMonitorInfoW.restype = wintypes.BOOL

user32.EnumDisplayMonitors.argtypes = [
    wintypes.HDC,
    ctypes.POINTER(wintypes.RECT),
    MONITORENUMPROC,
    wintypes.LPARAM,
]
user32.EnumDisplayMonitors.restype = wintypes.BOOL

dwmapi.DwmGetWindowAttribute.argtypes = [
    wintypes.HWND,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
]
dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long


@dataclass
class _MonitorMap:
    phys_left: int
    phys_top: int
    phys_right: int
    phys_bottom: int
    local_rect: QRect
    dpr: float

    def contains_phys(self, px: int, py: int) -> bool:
        return self.phys_left <= px < self.phys_right and self.phys_top <= py < self.phys_bottom

    def map_point(self, px: int, py: int) -> QPoint:
        lx = self.local_rect.x() + (px - self.phys_left) / self.dpr
        ly = self.local_rect.y() + (py - self.phys_top) / self.dpr
        return QPoint(int(round(lx)), int(round(ly)))


@dataclass
class _TopWindowEntry:
    hwnd: int
    rect: QRect
    children: list[QRect]


def _get_window_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(128)
    user32.GetClassNameW(hwnd, buf, 128)
    return buf.value


def _is_cloaked(hwnd: int) -> bool:
    cloaked = wintypes.DWORD(0)
    hr = dwmapi.DwmGetWindowAttribute(
        hwnd,
        DWMWA_CLOAKED,
        ctypes.byref(cloaked),
        ctypes.sizeof(cloaked),
    )
    return hr == 0 and cloaked.value != 0


def _is_invisible_or_clickthrough(hwnd: int) -> bool:
    ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    if not (ex_style & WS_EX_LAYERED):
        return False
    if ex_style & WS_EX_TRANSPARENT:
        return True
    alpha = wintypes.BYTE(255)
    flags = wintypes.DWORD(0)
    if user32.GetLayeredWindowAttributes(hwnd, None, ctypes.byref(alpha), ctypes.byref(flags)):
        if (flags.value & LWA_ALPHA) and alpha.value == 0:
            return True
    return False


def _get_phys_window_rect(hwnd: int, use_dwm: bool = True) -> tuple[int, int, int, int] | None:
    rect = wintypes.RECT()
    if use_dwm:
        hr = dwmapi.DwmGetWindowAttribute(
            hwnd,
            DWMWA_EXTENDED_FRAME_BOUNDS,
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if hr == 0 and rect.right > rect.left and rect.bottom > rect.top:
            return (rect.left, rect.top, rect.right, rect.bottom)
    if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        if rect.right > rect.left and rect.bottom > rect.top:
            return (rect.left, rect.top, rect.right, rect.bottom)
    return None


def _build_monitor_maps(screens: list[QScreen], virtual_rect: QRect) -> list[_MonitorMap]:
    win_rects: list[tuple[int, int, int, int]] = []

    def _cb(hmon, _hdc, _lprect, _lparam) -> bool:
        mi = MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            r = mi.rcMonitor
            win_rects.append((r.left, r.top, r.right, r.bottom))
        return True

    user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(_cb), 0)

    used_indices: set[int] = set()
    maps: list[_MonitorMap] = []

    for s in screens:
        g = s.geometry()
        dpr = max(0.5, float(s.devicePixelRatio()))
        local_rect = QRect(
            g.x() - virtual_rect.x(),
            g.y() - virtual_rect.y(),
            g.width(),
            g.height(),
        )
        exp_w = int(round(g.width() * dpr))
        exp_h = int(round(g.height() * dpr))

        best_idx = -1
        for idx, (l, t, r, b) in enumerate(win_rects):
            if idx in used_indices:
                continue
            if l == g.x() and t == g.y() and abs((r - l) - exp_w) <= 2 and abs((b - t) - exp_h) <= 2:
                best_idx = idx
                break

        if best_idx < 0:
            best_dist = 10**12
            for idx, (l, t, r, b) in enumerate(win_rects):
                if idx in used_indices:
                    continue
                if abs((r - l) - exp_w) <= 4 and abs((b - t) - exp_h) <= 4:
                    dist = abs(l - g.x()) + abs(t - g.y())
                    if dist < best_dist:
                        best_dist = dist
                        best_idx = idx

        if best_idx >= 0:
            used_indices.add(best_idx)
            l, t, r, b = win_rects[best_idx]
            maps.append(_MonitorMap(l, t, r, b, local_rect, dpr))
        else:
            maps.append(_MonitorMap(g.x(), g.y(), g.x() + exp_w, g.y() + exp_h, local_rect, dpr))

    return maps


def _rects_nearly_same(a: QRect, b: QRect, tol: int = 7) -> bool:
    return (
        abs(a.left() - b.left()) <= tol
        and abs(a.top() - b.top()) <= tol
        and abs(a.right() - b.right()) <= tol
        and abs(a.bottom() - b.bottom()) <= tol
    )


def _phys_to_local(
    phys: tuple[int, int, int, int],
    monitors: list[_MonitorMap],
    overlay_bounds: QRect,
) -> QRect:
    def _find_mon(px: int, py: int) -> _MonitorMap | None:
        for m in monitors:
            if m.contains_phys(px, py):
                return m
        best: _MonitorMap | None = None
        best_d = 10**18
        for m in monitors:
            cx = max(m.phys_left, min(px, m.phys_right))
            cy = max(m.phys_top, min(py, m.phys_bottom))
            d = (px - cx) ** 2 + (py - cy) ** 2
            if d < best_d:
                best_d = d
                best = m
        return best

    l, t, r, b = phys
    m_tl = _find_mon(l, t)
    m_br = _find_mon(r - 1, b - 1)
    if m_tl is None or m_br is None:
        return QRect()
    tl = m_tl.map_point(l, t)
    br = m_br.map_point(r, b)
    return QRect(tl, br - QPoint(1, 1)).normalized().intersected(overlay_bounds)


def _create_uia_cache():
    import comtypes.client as cc

    with _UIA_MODULE_LOCK:
        try:
            from comtypes.gen import UIAutomationClient as uia_mod
        except ImportError:
            if is_frozen():
                gen_path = str(comtypes_gen_dir())
                cc.gen_dir = gen_path
                try:
                    import comtypes.gen as comtypes_gen
                    if gen_path not in comtypes_gen.__path__:
                        comtypes_gen.__path__.append(gen_path)
                except Exception:
                    pass
            cc.GetModule("UIAutomationCore.dll")
            from comtypes.gen import UIAutomationClient as uia_mod

    automation = cc.CreateObject(uia_mod.CUIAutomation8._reg_clsid_, interface=uia_mod.IUIAutomation2)
    automation.ConnectionTimeout = 250
    automation.TransactionTimeout = 250
    cache = automation.CreateCacheRequest()
    for prop in (UIA_BoundingRectanglePropertyId, UIA_ControlTypePropertyId, UIA_IsOffscreenPropertyId):
        cache.AddProperty(prop)
    cache.TreeScope = uia_mod.TreeScope_Element | uia_mod.TreeScope_Children
    return automation, cache


def scan_window_uia_rects(
    hwnd: int,
    top_rect: QRect,
    monitors: list[_MonitorMap],
    overlay_bounds: QRect,
    uia_obj=None,
    cache_req=None,
    cancel_check=None,
    max_depth: int = 6,
    max_nodes: int = 160,
    time_budget_s: float = 0.085,
) -> list[QRect]:
    """Bounded BFS UI Automation scan for in-app sub-panels, sidebars, cards, and dialogs."""
    if uia_obj is None or cache_req is None:
        uia_obj, cache_req = _create_uia_cache()

    try:
        root = uia_obj.ElementFromHandleBuildCache(hwnd, cache_req)
    except Exception:
        return []
    if not root:
        return []

    deadline = time.perf_counter() + time_budget_s
    found: list[QRect] = []
    queue: list[tuple[object, int]] = [(root, 0)]
    visited = 0

    while queue and visited < max_nodes:
        if cancel_check and cancel_check():
            break
        if time.perf_counter() > deadline:
            break

        elem, depth = queue.pop(0)
        visited += 1

        try:
            children = elem.GetCachedChildren()
        except Exception:
            children = None

        if not children:
            continue

        try:
            count = children.Length
        except Exception:
            continue

        # Avoid descending into giant flat lists with hundreds of rows
        limit = min(count, 48)
        for i in range(limit):
            if cancel_check and cancel_check():
                return found
            if time.perf_counter() > deadline:
                return found

            try:
                child = children.GetElement(i)
                if not child:
                    continue
                if child.CachedIsOffscreen:
                    continue
                br = child.CachedBoundingRectangle
                l, t, r, b = int(br.left), int(br.top), int(br.right), int(br.bottom)
                if r - l < 36 or b - t < 28:
                    continue
                ctype = int(child.CachedControlType)
            except Exception:
                continue

            local_r = _phys_to_local((l, t, r, b), monitors, overlay_bounds).intersected(top_rect)
            if local_r.width() < 36 or local_r.height() < 28:
                continue

            keep = False
            if ctype in UIA_CONTAINER_TYPES:
                keep = not _rects_nearly_same(local_r, top_rect, tol=7)
            elif ctype in UIA_CARD_ITEM_TYPES:
                # Only keep card-sized list/tree items (e.g., chat blocks, feed cards), skip thin rows
                keep = local_r.width() >= 84 and local_r.height() >= 44 and not _rects_nearly_same(local_r, top_rect, tol=7)

            if keep:
                found.append(local_r)

            # Descend further if this container is large enough to hold meaningful sub-panels
            if depth + 1 < max_depth and local_r.width() >= 72 and local_r.height() >= 48 and len(queue) < max_nodes:
                try:
                    refreshed = child.BuildUpdatedCache(cache_req)
                    if refreshed:
                        queue.append((refreshed, depth + 1))
                except Exception:
                    pass

    return found


class _UIAEnrichWorker(QThread):
    window_enriched = Signal(int, list)  # (hwnd, list[QRect])

    def __init__(
        self,
        targets: list[tuple[int, QRect]],
        monitors: list[_MonitorMap],
        overlay_bounds: QRect,
    ) -> None:
        super().__init__()
        self._targets = targets
        self._monitors = monitors
        self._overlay_bounds = overlay_bounds
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        if self._cancelled or not self._targets:
            return
        uia_obj = cache_req = None
        com_ready = False
        try:
            if comtypes is not None:
                try:
                    comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
                    com_ready = True
                    uia_obj, cache_req = _create_uia_cache()
                except Exception:
                    _LOG.warning("UI Automation unavailable, using Win32 child windows", exc_info=True)

            for hwnd, top_rect in self._targets:
                if self._cancelled:
                    break

                # Fast Win32 child window scan first (moved off main thread for instant Alt+A startup)
                win32_children: list[QRect] = []

                def _enum_child(child_hwnd: int, _lparam: int) -> bool:
                    if self._cancelled:
                        return False
                    try:
                        if not user32.IsWindowVisible(child_hwnd):
                            return True
                        c_phys = _get_phys_window_rect(child_hwnd, use_dwm=False)
                        if c_phys is None:
                            return True
                        cr = _phys_to_local(c_phys, self._monitors, self._overlay_bounds).intersected(top_rect)
                        if cr.width() < 32 or cr.height() < 24:
                            return True
                        if _rects_nearly_same(cr, top_rect, tol=6):
                            return True
                        win32_children.append(cr)
                    except Exception:
                        pass
                    return True

                try:
                    user32.EnumChildWindows(hwnd, WNDENUMPROC(_enum_child), 0)
                except Exception:
                    pass

                uia_rects = []
                if uia_obj is not None and not self._cancelled:
                    uia_rects = scan_window_uia_rects(
                        hwnd=hwnd,
                        top_rect=top_rect,
                        monitors=self._monitors,
                        overlay_bounds=self._overlay_bounds,
                        uia_obj=uia_obj,
                        cache_req=cache_req,
                        cancel_check=lambda: self._cancelled,
                        time_budget_s=0.06,
                    )
                combined = win32_children + uia_rects
                if combined and not self._cancelled:
                    self.window_enriched.emit(hwnd, combined)
                # Tiny yield so the UI thread never fights for the GIL during mouse movement
                time.sleep(0.002)
        except Exception:
            _LOG.exception("Window detection worker failed")
        finally:
            cache_req = uia_obj = None
            if com_ready:
                comtypes.CoUninitialize()


class WindowRectDetector(QObject):
    """Snapshots visible Windows top-level + child rects immediately, then enriches in-app panels via async UIA."""

    enriched = Signal()

    def __init__(self, screens: list[QScreen], virtual_rect: QRect, exclude_pid: int | None = None) -> None:
        super().__init__()
        self._exclude_pid = exclude_pid if exclude_pid is not None else os.getpid()
        self._overlay_bounds = QRect(0, 0, virtual_rect.width(), virtual_rect.height())
        self._monitors = _build_monitor_maps(screens, virtual_rect)
        self._entries: list[_TopWindowEntry] = []
        self._entry_by_hwnd: dict[int, _TopWindowEntry] = {}
        self._worker: _UIAEnrichWorker | None = None
        self._snapshot()

    def _phys_to_local_rect(self, phys: tuple[int, int, int, int]) -> QRect:
        return _phys_to_local(phys, self._monitors, self._overlay_bounds)

    def _collect_top_hwnds(self) -> list[int]:
        hwnds: list[int] = []
        h = user32.GetTopWindow(None)
        guard = 0
        while h and guard < 2048:
            guard += 1
            try:
                if user32.IsWindowVisible(h) and not user32.IsIconic(h):
                    pid = wintypes.DWORD(0)
                    user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
                    if pid.value != self._exclude_pid:
                        if not _is_cloaked(h) and not _is_invisible_or_clickthrough(h):
                            if _get_window_class(h) not in SKIP_CLASSES:
                                hwnds.append(h)
            except Exception:
                pass
            h = user32.GetWindow(h, GW_HWNDNEXT)
        return hwnds

    def _snapshot(self) -> None:
        top_hwnds = self._collect_top_hwnds()
        entries: list[_TopWindowEntry] = []
        by_hwnd: dict[int, _TopWindowEntry] = {}

        for hwnd in top_hwnds:
            try:
                phys = _get_phys_window_rect(hwnd, use_dwm=True)
                if phys is None:
                    continue
                top_rect = self._phys_to_local_rect(phys)
                if top_rect.width() < 24 or top_rect.height() < 24:
                    continue

                entry = _TopWindowEntry(hwnd=hwnd, rect=top_rect, children=[])
                entries.append(entry)
                by_hwnd[hwnd] = entry
            except Exception:
                continue

        self._entries = entries
        self._entry_by_hwnd = by_hwnd

    def start_uia_enrichment(self, cursor_local_pos: QPoint) -> None:
        """Scan in-app Win32+UIA sub-panels off the UI thread at low priority, prioritizing cursor window."""
        if not self._entries or self._worker is not None:
            return

        # Prioritize the foreground window currently under the cursor first, then remaining top 8
        prioritized: list[tuple[int, QRect]] = []
        rest: list[tuple[int, QRect]] = []
        picked_cursor = False
        for entry in self._entries[:10]:
            if not picked_cursor and entry.rect.contains(cursor_local_pos):
                prioritized.append((entry.hwnd, QRect(entry.rect)))
                picked_cursor = True
            else:
                rest.append((entry.hwnd, QRect(entry.rect)))

        targets = (prioritized + rest)[:8]
        worker = _UIAEnrichWorker(targets, list(self._monitors), QRect(self._overlay_bounds))
        self._worker = worker
        worker.window_enriched.connect(self._on_window_enriched)
        worker.finished.connect(self._on_worker_finished)
        background_tasks().start(worker, QThread.Priority.LowPriority)

    def stop_enrichment(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            try:
                self._worker.window_enriched.disconnect(self._on_window_enriched)
            except Exception:
                pass
            self._worker = None

    def _on_worker_finished(self) -> None:
        if self.sender() is self._worker:
            self._worker = None

    def _on_window_enriched(self, hwnd: int, new_rects: list[QRect]) -> None:
        if self.sender() is not self._worker:
            return
        entry = self._entry_by_hwnd.get(hwnd)
        if entry is None:
            return
        merged = list(entry.children)
        added = False
        for nr in new_rects:
            if not any(_rects_nearly_same(nr, existing, tol=7) for existing in merged):
                merged.append(nr)
                added = True
        if added:
            merged.sort(key=lambda r: r.width() * r.height())
            entry.children = merged
            self.enriched.emit()

    def _monitor_rect_at(self, local_pos: QPoint) -> QRect:
        for m in self._monitors:
            if m.local_rect.contains(local_pos):
                return QRect(m.local_rect)
        return QRect(self._overlay_bounds)

    def candidates_at(self, local_pos: QPoint) -> list[QRect]:
        """Return candidate rects under cursor ordered from tightest (in-app panel) to widest (monitor)."""
        candidates: list[QRect] = []
        for entry in self._entries:
            if entry.rect.contains(local_pos):
                for cr in entry.children:
                    if cr.contains(local_pos):
                        if not any(_rects_nearly_same(cr, existing, tol=7) for existing in candidates):
                            candidates.append(QRect(cr))
                if not any(_rects_nearly_same(entry.rect, existing, tol=7) for existing in candidates):
                    candidates.append(QRect(entry.rect))
                break

        mon_rect = self._monitor_rect_at(local_pos)
        if not any(_rects_nearly_same(mon_rect, c, tol=7) for c in candidates):
            candidates.append(mon_rect)

        return candidates
