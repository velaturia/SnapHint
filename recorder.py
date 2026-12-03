from __future__ import annotations

import ctypes
import logging
import math
import os
import queue
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QEasingCurve,
    QFile,
    QMimeData,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QThread,
    QTimer,
    QUrl,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QDesktopServices,
    QFont,
    QGuiApplication,
    QIcon,
    QImage,
    QKeyEvent,
    QKeySequence,
    QShortcut,
    QLinearGradient,
    QMovie,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QRegion,
    QScreen,
)
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSlider,
    QStyle,
    QStyleOptionSlider,
    QVBoxLayout,
    QWidget,
)

from background_tasks import background_tasks
from record_media import (
    _CREATE_NO_WINDOW,
    _D3D11_H264_ENCODERS,
    _DXGI_H264_ENCODERS,
    _EditMediaWorker,
    _FinalizeWorker,
    _h264_options,
    _probe_media_info,
    _remove_staging_file,
    _staging_path,
    _video_segment_duration,
    find_ffmpeg,
    find_ffprobe,
)
from ui_motion import (
    APPLE_MENU_QSS,
    ApplePulseDot,
    AppleSegmentedControl,
    FloatingSurface,
    animate_window_pop_in,
    animations_enabled,
    close_button_icon,
    set_panel_expanded,
    stop_window_motion,
)

# ── Win32 Helpers (Monitor physical geometry, click-through, capture exclusion) ─

_u32 = ctypes.WinDLL("user32", use_last_error=True)
_WDA_EXCLUDEFROMCAPTURE = 0x00000011

_u32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
_u32.SetWindowDisplayAffinity.restype = wintypes.BOOL


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


_MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL,
    wintypes.HMONITOR,
    wintypes.HDC,
    ctypes.POINTER(wintypes.RECT),
    wintypes.LPARAM,
)
_u32.EnumDisplayMonitors.argtypes = [
    wintypes.HDC,
    ctypes.POINTER(wintypes.RECT),
    _MONITORENUMPROC,
    wintypes.LPARAM,
]
_u32.EnumDisplayMonitors.restype = wintypes.BOOL
_u32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFOEXW)]
_u32.GetMonitorInfoW.restype = wintypes.BOOL


def _exclude_from_capture(widget: QWidget) -> bool:
    # Earlier Windows versions treat this value as WDA_MONITOR and leave a black rectangle.
    if sys.getwindowsversion().platform_version[2] < 19041:
        return False
    return bool(_u32.SetWindowDisplayAffinity(int(widget.winId()), _WDA_EXCLUDEFROMCAPTURE))


def _enum_physical_monitors() -> dict[str, QRect]:
    """Return {device_name: physical_QRect} in Win32 virtual-desktop pixel coordinates."""
    result: dict[str, QRect] = {}

    def _cb(hmon, _hdc, _lprect, _lparam) -> bool:
        info = _MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if _u32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            r = info.rcMonitor
            result[info.szDevice] = QRect(r.left, r.top, r.right - r.left, r.bottom - r.top)
        return True

    cb = _MONITORENUMPROC(_cb)
    _u32.EnumDisplayMonitors(None, None, cb, 0)
    return result


def get_physical_capture_rect(screen: QScreen | None, local_sel: QRect) -> QRect:
    """Map a screen-local Qt logical selection to exact even-sized Win32 physical pixels for gdigrab."""
    if screen is None:
        screen = QGuiApplication.primaryScreen()
    dpr = float(screen.devicePixelRatio()) if screen is not None else 1.0
    monitors = _enum_physical_monitors()
    geometry = screen.geometry() if screen is not None else QRect(0, 0, 1920, 1080)
    width = round(geometry.width() * dpr)
    height = round(geometry.height() * dpr)
    mon_rect = monitors.get(screen.name()) if screen is not None else None
    if mon_rect is None:
        # On Windows, Qt scales screen dimensions and preserves the native screen origin.
        mon_rect = next((rect for rect in monitors.values() if rect.topLeft() == geometry.topLeft()), None)
    if mon_rect is None:
        mon_rect = next(
            (rect for rect in monitors.values() if abs(rect.width() - width) <= 4 and abs(rect.height() - height) <= 4),
            QRect(geometry.x(), geometry.y(), width, height),
        )

    x0, y0 = round(local_sel.x() * dpr), round(local_sel.y() * dpr)
    px, py = mon_rect.x() + x0, mon_rect.y() + y0
    pw = round((local_sel.x() + local_sel.width()) * dpr) - x0
    ph = round((local_sel.y() + local_sel.height()) * dpr) - y0

    # Clamp inside monitor physical bounds and round down to even dimensions for H.264 yuv420p
    px = max(mon_rect.left(), min(px, mon_rect.right() - 15))
    py = max(mon_rect.top(), min(py, mon_rect.bottom() - 15))
    max_w = mon_rect.right() - px + 1
    max_h = mon_rect.bottom() - py + 1
    pw = max(16, min(pw, max_w)) & ~1
    ph = max(16, min(ph, max_h)) & ~1
    return QRect(px, py, max(16, pw), max(16, ph))


# ── Pure-ctypes Windows WASAPI System Audio Loopback Recorder ────────────────

_ole32 = ctypes.OleDLL("ole32")


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _make_guid(s: str) -> _GUID:
    b = uuid.UUID(s).bytes_le
    g = _GUID()
    ctypes.memmove(ctypes.byref(g), b, 16)
    return g


_ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
_ole32.CoInitializeEx.restype = ctypes.HRESULT
_ole32.CoUninitialize.argtypes = []
_ole32.CoUninitialize.restype = None
_ole32.CoCreateInstance.argtypes = [
    ctypes.POINTER(_GUID),
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(_GUID),
    ctypes.POINTER(ctypes.c_void_p),
]
_ole32.CoCreateInstance.restype = ctypes.HRESULT
_ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
_ole32.CoTaskMemFree.restype = None

_CLSID_MMDeviceEnumerator = _make_guid("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
_IID_IMMDeviceEnumerator = _make_guid("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
_IID_IAudioClient = _make_guid("{1CB9AD4C-DBFA-4c32-B178-C2F568A703B2}")
_IID_IAudioCaptureClient = _make_guid("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")
_IID_IAudioRenderClient = _make_guid("{F294ACFC-3146-4483-A7BF-ADDCA7C260E2}")

_AUDCLNT_SHAREMODE_SHARED = 0
_AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
_AUDCLNT_BUFFERFLAGS_SILENT = 0x2
_AUDCLNT_BUFFERFLAGS_TIMESTAMP_ERROR = 0x4


class _WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


def _vtbl_call(obj_ptr: ctypes.c_void_p, idx: int, restype: Any, argtypes: list[Any], *args: Any) -> Any:
    vtbl = ctypes.cast(obj_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn_type = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return fn_type(vtbl[idx])(obj_ptr, *args)


def _com_release(obj_ptr: ctypes.c_void_p | None) -> None:
    if obj_ptr is not None and obj_ptr.value:
        try:
            _vtbl_call(obj_ptr, 2, wintypes.ULONG, [])
        except Exception:
            pass
        obj_ptr.value = None


class _DXGIOutputDesc(ctypes.Structure):
    _fields_ = [
        ("device_name", wintypes.WCHAR * 32),
        ("desktop", wintypes.RECT),
        ("attached", wintypes.BOOL),
        ("rotation", ctypes.c_uint),
        ("monitor", wintypes.HMONITOR),
    ]


class _DXGIAdapterDesc(ctypes.Structure):
    _fields_ = [
        ("description", wintypes.WCHAR * 128),
        ("vendor_id", wintypes.UINT),
        ("device_id", wintypes.UINT),
        ("subsys_id", wintypes.UINT),
        ("revision", wintypes.UINT),
        ("dedicated_video_memory", ctypes.c_size_t),
        ("dedicated_system_memory", ctypes.c_size_t),
        ("shared_system_memory", ctypes.c_size_t),
        ("luid_low", wintypes.DWORD),
        ("luid_high", wintypes.LONG),
    ]


@dataclass(frozen=True)
class _DXGICaptureSource:
    adapter: int
    output: int
    x: int
    y: int
    vendor_id: int = 0


def _find_dxgi_capture(rect: QRect) -> _DXGICaptureSource | None:
    """Resolve the selection to the adapter and output on which it lies."""
    factory = ctypes.c_void_p()
    adapter = ctypes.c_void_p()
    output = ctypes.c_void_p()
    try:
        create_factory = ctypes.WinDLL("dxgi").CreateDXGIFactory1
        create_factory.argtypes = [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
        create_factory.restype = ctypes.c_long
        iid = _make_guid("770aae78-f26f-4dba-a829-253c83d1b387")  # IDXGIFactory1
        if create_factory(ctypes.byref(iid), ctypes.byref(factory)) < 0:
            return None
        for adapter_index in range(32):
            # IDXGIFactory1::EnumAdapters1, followed by IDXGIAdapter::EnumOutputs.
            if _vtbl_call(factory, 12, ctypes.c_long, [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)],
                          adapter_index, ctypes.byref(adapter)) < 0:
                break
            try:
                for output_index in range(32):
                    if _vtbl_call(adapter, 7, ctypes.c_long, [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)],
                                  output_index, ctypes.byref(output)) < 0:
                        break
                    try:
                        desc = _DXGIOutputDesc()
                        if _vtbl_call(output, 7, ctypes.c_long, [ctypes.POINTER(_DXGIOutputDesc)],
                                      ctypes.byref(desc)) < 0 or not desc.attached:
                            continue
                        d = desc.desktop
                        bounds = QRect(d.left, d.top, d.right - d.left, d.bottom - d.top)
                        if bounds.contains(rect):
                            # A rotated texture needs a different crop transform. Use GDI in that case.
                            if desc.rotation != 1:
                                return None
                            adapter_desc = _DXGIAdapterDesc()
                            # IDXGIAdapter::GetDesc reports the PCI vendor that owns this output.
                            _vtbl_call(adapter, 8, ctypes.c_long, [ctypes.POINTER(_DXGIAdapterDesc)],
                                       ctypes.byref(adapter_desc))
                            return _DXGICaptureSource(
                                adapter_index, output_index, rect.x() - bounds.x(), rect.y() - bounds.y(),
                                adapter_desc.vendor_id,
                            )
                    finally:
                        _com_release(output)
            finally:
                _com_release(adapter)
    except (AttributeError, OSError):
        pass
    finally:
        _com_release(factory)
    return None


def _write_wav_header(f, format_tag: int, channels: int, sample_rate: int, bits: int, data_bytes: int) -> None:
    block_align = channels * (bits // 8)
    byte_rate = sample_rate * block_align
    riff_size = 36 + data_bytes
    f.seek(0)
    f.write(
        struct.pack(
            "<4sI4s4sIHHIIHH4sI",
            b"RIFF",
            riff_size,
            b"WAVE",
            b"fmt ",
            16,
            format_tag,
            channels,
            sample_rate,
            byte_rate,
            block_align,
            bits,
            b"data",
            data_bytes,
        )
    )


class WasapiLoopbackRecorder:
    """
    Captures Windows system output audio via WASAPI Loopback into a standard WAV file.
    Runs a silent dummy render stream on the same playback endpoint so Windows keeps pumping
    hardware-clocked packets continuously during silence (eliminating A/V drift).
    """

    def __init__(self, out_wav_path: Path) -> None:
        self._out_path = out_wav_path
        self._stop_ev = threading.Event()
        self._wav_done = threading.Event()
        self._open_lock = threading.Lock()
        self._audio_start = 0.0
        self._wav_valid = False
        self._thread: threading.Thread | None = None
        self.error: str = ""
        self.bytes_written: int = 0

    @property
    def started_at(self) -> float:
        return self._audio_start

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="wasapi-loopback", daemon=True)
        self._thread.start()

    def request_stop(self) -> None:
        with self._open_lock:
            self._stop_ev.set()

    def stop(self) -> Path | None:
        self.request_stop()
        if not self._wav_done.wait(timeout=2.0):
            logging.getLogger(__name__).warning("WASAPI did not finalize its WAV before timeout")
            return None
        if self._thread is not None:
            self._thread.join(timeout=0.15)
        if self._wav_valid and self.bytes_written > 0:
            return self._out_path
        if self.error:
            logging.getLogger(__name__).warning("WASAPI: %s", self.error)
        return None

    def _run(self) -> None:
        com_inited = False
        enum_ptr = ctypes.c_void_p()
        dev_ptr = ctypes.c_void_p()
        cap_client = ctypes.c_void_p()
        cap_svc = ctypes.c_void_p()
        sil_client = ctypes.c_void_p()
        sil_render = ctypes.c_void_p()
        wf_ptr = ctypes.POINTER(_WAVEFORMATEX)()
        sil_wf_ptr = ctypes.POINTER(_WAVEFORMATEX)()
        f = None
        capture_started = False

        try:
            hr_com = _ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
            com_inited = hr_com in (0, 1)

            hr = _ole32.CoCreateInstance(
                ctypes.byref(_CLSID_MMDeviceEnumerator),
                None,
                23,  # CLSCTX_ALL
                ctypes.byref(_IID_IMMDeviceEnumerator),
                ctypes.byref(enum_ptr),
            )
            if hr < 0 or not enum_ptr:
                self.error = "无法初始化系统声设备"
                return
            # GetDefaultAudioEndpoint(eRender=0, eConsole=0)
            hr = _vtbl_call(
                enum_ptr, 4, ctypes.c_long,
                [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                0, 0, ctypes.byref(dev_ptr),
            )
            if hr != 0:
                self.error = f"无法获取默认播放设备 (hr={hr:#x})"
                return

            # Activate loopback IAudioClient
            hr = _vtbl_call(
                dev_ptr, 3, ctypes.c_long,
                [ctypes.POINTER(_GUID), wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                ctypes.byref(_IID_IAudioClient), 23, None, ctypes.byref(cap_client),
            )
            if hr != 0:
                self.error = f"激活音频客户端失败 (hr={hr:#x})"
                return

            hr = _vtbl_call(
                cap_client, 8, ctypes.c_long,
                [ctypes.POINTER(ctypes.POINTER(_WAVEFORMATEX))],
                ctypes.byref(wf_ptr),
            )
            if hr != 0 or not wf_ptr:
                self.error = f"读取音频格式失败 (hr={hr:#x})"
                return

            wf = wf_ptr.contents
            channels = int(wf.nChannels)
            sample_rate = int(wf.nSamplesPerSec)
            bits = int(wf.wBitsPerSample)
            block_align = int(wf.nBlockAlign)
            fmt_tag = int(wf.wFormatTag)
            if fmt_tag == 0xFFFE and wf.cbSize >= 22:
                raw_sub = ctypes.string_at(ctypes.addressof(wf) + ctypes.sizeof(_WAVEFORMATEX) + 6, 2)
                fmt_tag = int.from_bytes(raw_sub, "little")
            if fmt_tag not in (1, 3):
                fmt_tag = 3 if bits == 32 else 1

            # Initialize shared loopback capture (1s ring buffer)
            hr = _vtbl_call(
                cap_client, 3, ctypes.c_long,
                [ctypes.c_int, wintypes.DWORD, ctypes.c_longlong, ctypes.c_longlong, ctypes.c_void_p, ctypes.c_void_p],
                _AUDCLNT_SHAREMODE_SHARED,
                _AUDCLNT_STREAMFLAGS_LOOPBACK,
                10_000_000,
                0,
                wf_ptr,
                None,
            )
            if hr != 0:
                self.error = f"初始化系统声回环失败 (hr={hr:#x})"
                return

            hr = _vtbl_call(
                cap_client, 14, ctypes.c_long,
                [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)],
                ctypes.byref(_IID_IAudioCaptureClient),
                ctypes.byref(cap_svc),
            )
            if hr != 0:
                self.error = f"获取音频采集服务失败 (hr={hr:#x})"
                return

            # Open optional silent dummy render stream so WASAPI loopback keeps firing during silence
            try:
                if (
                    _vtbl_call(
                        dev_ptr, 3, ctypes.c_long,
                        [ctypes.POINTER(_GUID), wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                        ctypes.byref(_IID_IAudioClient), 23, None, ctypes.byref(sil_client),
                    ) == 0
                    and _vtbl_call(
                        sil_client, 8, ctypes.c_long,
                        [ctypes.POINTER(ctypes.POINTER(_WAVEFORMATEX))],
                        ctypes.byref(sil_wf_ptr),
                    ) == 0
                    and _vtbl_call(
                        sil_client, 3, ctypes.c_long,
                        [ctypes.c_int, wintypes.DWORD, ctypes.c_longlong, ctypes.c_longlong, ctypes.c_void_p, ctypes.c_void_p],
                        _AUDCLNT_SHAREMODE_SHARED, 0, 2_000_000, 0, sil_wf_ptr, None,
                    ) == 0
                    and _vtbl_call(
                        sil_client, 14, ctypes.c_long,
                        [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)],
                        ctypes.byref(_IID_IAudioRenderClient), ctypes.byref(sil_render),
                    ) == 0
                ):
                    buf_frames = wintypes.UINT(0)
                    _vtbl_call(sil_client, 4, ctypes.c_long, [ctypes.POINTER(wintypes.UINT)], ctypes.byref(buf_frames))
                    if buf_frames.value > 0:
                        r_data = ctypes.c_void_p()
                        if _vtbl_call(
                            sil_render, 3, ctypes.c_long,
                            [wintypes.UINT, ctypes.POINTER(ctypes.c_void_p)],
                            buf_frames.value, ctypes.byref(r_data),
                        ) == 0:
                            _vtbl_call(
                                sil_render, 4, ctypes.c_long,
                                [wintypes.UINT, wintypes.DWORD],
                                buf_frames.value, _AUDCLNT_BUFFERFLAGS_SILENT,
                            )
                    _vtbl_call(sil_client, 10, ctypes.c_long, [])
            except Exception:
                pass

            if self._stop_ev.is_set():
                return
            hr = _vtbl_call(cap_client, 10, ctypes.c_long, [])
            if hr != 0:
                self.error = f"启动系统声采集失败 (hr={hr:#x})"
                return

            capture_started = True
            t_start = time.perf_counter()
            with self._open_lock:
                if self._stop_ev.is_set():
                    return
                f = open(self._out_path, "wb")
            self._audio_start = t_start
            _write_wav_header(f, fmt_tag, channels, sample_rate, bits, 0)
            frames_written = 0
            have_audio_timestamp = False
            qpc_position = ctypes.c_uint64()
            pkt_len = wintypes.UINT(0)
            data_ptr = ctypes.c_void_p()
            num_frames = wintypes.UINT(0)
            flags = wintypes.DWORD(0)

            while not self._stop_ev.is_set():
                got_any = False
                while not self._stop_ev.is_set():
                    hr = _vtbl_call(
                        cap_svc, 5, ctypes.c_long,
                        [ctypes.POINTER(wintypes.UINT)],
                        ctypes.byref(pkt_len),
                    )
                    if hr != 0 or pkt_len.value == 0:
                        break
                    hr = _vtbl_call(
                        cap_svc, 3, ctypes.c_long,
                        [
                            ctypes.POINTER(ctypes.c_void_p),
                            ctypes.POINTER(wintypes.UINT),
                            ctypes.POINTER(wintypes.DWORD),
                            ctypes.c_void_p,
                            ctypes.c_void_p,
                        ],
                        ctypes.byref(data_ptr),
                        ctypes.byref(num_frames),
                        ctypes.byref(flags),
                        None,
                        ctypes.byref(qpc_position),
                    )
                    if hr != 0:
                        break
                    nf = int(num_frames.value)
                    if nf > 0:
                        # GetBuffer returns QPC for the first sample in 100 ns units.
                        packet_time = qpc_position.value / 10_000_000
                        if not have_audio_timestamp and not (flags.value & _AUDCLNT_BUFFERFLAGS_TIMESTAMP_ERROR) and abs(packet_time - t_start) < 2.0:
                            self._audio_start = packet_time - frames_written / sample_rate
                            have_audio_timestamp = True
                        nbytes = nf * block_align
                        if (flags.value & _AUDCLNT_BUFFERFLAGS_SILENT) or not data_ptr.value:
                            f.write(b"\x00" * nbytes)
                        else:
                            f.write(ctypes.string_at(data_ptr.value, nbytes))
                        frames_written += nf
                        self.bytes_written += nbytes
                        got_any = True
                    _vtbl_call(cap_svc, 4, ctypes.c_long, [wintypes.UINT], num_frames.value)

                # Safety fallback if dummy render wasn't active and no packets arrived during silence
                if not got_any:
                    elapsed = time.perf_counter() - t_start
                    expected_frames = int(elapsed * sample_rate)
                    deficit = expected_frames - frames_written
                    if deficit > int(sample_rate * 0.08):
                        pad_frames = deficit - int(sample_rate * 0.02)
                        if pad_frames > 0:
                            pad_bytes = pad_frames * block_align
                            f.write(b"\x00" * pad_bytes)
                            frames_written += pad_frames
                            self.bytes_written += pad_bytes
                    time.sleep(0.01)

            # Publish the WAV before releasing COM resources, which may block in the driver.
            _write_wav_header(f, fmt_tag, channels, sample_rate, bits, self.bytes_written)
            f.close()
            f = None
            self._wav_valid = True
            self._wav_done.set()
        except Exception as exc:
            self.error = str(exc)
        finally:
            if f is not None:
                try:
                    f.close()
                except Exception:
                    pass
            self._wav_done.set()
            if capture_started:
                _vtbl_call(cap_client, 11, ctypes.c_long, [])
            if sil_client.value:
                _vtbl_call(sil_client, 11, ctypes.c_long, [])
            if wf_ptr:
                _ole32.CoTaskMemFree(wf_ptr)
            if sil_wf_ptr:
                _ole32.CoTaskMemFree(sil_wf_ptr)
            _com_release(sil_render)
            _com_release(sil_client)
            _com_release(cap_svc)
            _com_release(cap_client)
            _com_release(dev_ptr)
            _com_release(enum_ptr)
            if com_inited:
                _ole32.CoUninitialize()


# ── Click-Through Recording Frame Overlay ────────────────────────────────────

class _RecordFrameOverlay(QWidget):
    """Static, click-through matte with a clear recording area on the selected monitor."""

    def __init__(self, logical_global_rect: QRect) -> None:
        super().__init__(None)
        self._paused = False
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        screen = QGuiApplication.screenAt(logical_global_rect.center()) or QGuiApplication.primaryScreen()
        self.setScreen(screen)
        bounds = screen.geometry()
        self.setGeometry(bounds)
        # Leave one extra logical pixel clear for rounding at fractional display scale.
        opening = logical_global_rect.translated(-bounds.topLeft()).adjusted(-1, -1, 1, 1)
        surface = QRegion(QRect(QPoint(), bounds.size()))
        self._shade = surface.subtracted(QRegion(opening))
        self._rim = self._shade.intersected(QRegion(opening.adjusted(-3, -3, 3, 3)))
        self._keyline = self._rim.intersected(QRegion(opening.adjusted(-2, -2, 2, 2)))
        if not self._shade.isEmpty():
            self.setMask(self._shade)

    def has_shade(self) -> bool:
        return not self._shade.isEmpty()

    def set_paused(self, paused: bool) -> None:
        if self._paused != paused:
            self._paused = paused
            self.update(self._rim)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setClipRegion(self._shade.intersected(event.region()))
        tint = QLinearGradient(0, 0, 0, self.height())
        tint.setColorAt(0, QColor(112, 118, 128, 157))
        tint.setColorAt(1, QColor(53, 58, 67, 168))
        painter.fillRect(self.rect(), tint)

        painter.setClipRegion(self._rim.intersected(event.region()))
        painter.fillRect(self.rect(), QColor(24, 27, 32, 140))
        painter.setClipRegion(self._keyline.intersected(event.region()))
        color = QColor("#FFBD55") if self._paused else QColor("#FF7168")
        painter.fillRect(self.rect(), color)
        painter.end()


# ── Apple-Style Floating Recording Control Bar ───────────────────────────────

class _RecordControlBar(FloatingSurface):
    pause_toggled = Signal()
    stop_clicked = Signal()
    cancel_clicked = Signal()

    def __init__(self, fmt: str, with_audio: bool, anchor_rect: QRect) -> None:
        super().__init__(None)
        self._anchor = QRect(anchor_rect)
        self._excluded_from_capture = False
        self._drag_offset: QPoint | None = None
        self._elapsed_second = -1

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 6, 12, 14)

        self._card = QFrame()
        self._card.setObjectName("RecBar")
        outer.addWidget(self._card)

        lay = QHBoxLayout(self._card)
        lay.setContentsMargins(12, 7, 8, 7)
        lay.setSpacing(8)

        self._dot = ApplePulseDot(size=16)
        lay.addWidget(self._dot)

        status = QVBoxLayout()
        status.setSpacing(0)
        self._time_lbl = QLabel("00:00")
        self._time_lbl.setObjectName("RecTime")
        status.addWidget(self._time_lbl)
        self._status_lbl = QLabel("准备中")
        self._status_lbl.setObjectName("RecStatus")
        status.addWidget(self._status_lbl)
        lay.addLayout(status)

        badge_text = "GIF" if fmt == "gif" else ("MP4 · 声" if with_audio else "MP4")
        self._badge = QLabel(badge_text)
        self._badge.setObjectName("RecBadge")
        lay.addWidget(self._badge)

        sep = QFrame()
        sep.setFixedSize(1, 16)
        sep.setStyleSheet("background: rgba(15, 23, 42, 20);")
        lay.addWidget(sep)

        self._btn_pause = QPushButton("暂停")
        self._btn_pause.setObjectName("RecBtn")
        self._btn_pause.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_pause.clicked.connect(self.pause_toggled)
        lay.addWidget(self._btn_pause)

        self._btn_stop = QPushButton("完成")
        self._btn_stop.setObjectName("RecStopBtn")
        self._btn_stop.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_stop.clicked.connect(self.stop_clicked)
        lay.addWidget(self._btn_stop)

        self._btn_cancel = QPushButton()
        self._btn_cancel.setIcon(close_button_icon())
        self._btn_cancel.setIconSize(QSize(14, 14))
        self._btn_cancel.setAccessibleName("放弃本次录制")
        self._btn_cancel.setObjectName("RecCancelBtn")
        self._btn_cancel.setToolTip("放弃本次录制")
        self._btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_cancel.clicked.connect(self.cancel_clicked)
        lay.addWidget(self._btn_cancel)

        self.setStyleSheet(
            """
            QFrame#RecBar {
                background-color: rgba(252, 252, 254, 246);
                border: 1px solid rgba(15, 23, 42, 26);
                border-radius: 18px;
            }
            QLabel#RecTime {
                color: #1D1D1F;
                font-family: "Consolas", "Segoe UI";
                font-size: 13px;
                font-weight: 700;
            }
            QLabel#RecStatus {
                color: #63636A;
                font-family: "Microsoft YaHei UI";
                font-size: 11px;
                font-weight: 500;
            }
            QLabel#RecBadge {
                background: rgba(118, 118, 128, 22);
                color: #48484A;
                border-radius: 7px;
                padding: 2px 7px;
                font-family: "Microsoft YaHei UI";
                font-size: 10.5px;
                font-weight: 600;
            }
            QPushButton#RecBtn {
                background: transparent;
                color: #3A3A3C;
                border: none;
                border-radius: 8px;
                padding: 4px 10px;
                font-family: "Microsoft YaHei UI";
                font-size: 11.5px;
                font-weight: 500;
            }
            QPushButton#RecBtn:hover {
                background: rgba(15, 23, 42, 12);
                color: #1D1D1F;
            }
            QPushButton#RecBtn:pressed {
                background: rgba(15, 23, 42, 20);
            }
            QPushButton#RecBtn:disabled {
                color: #9A9AA1;
            }
            QPushButton#RecStopBtn {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #FF453A, stop:1 #FF3B30);
                color: #FFFFFF;
                border: none;
                border-radius: 9px;
                padding: 4px 12px;
                font-family: "Microsoft YaHei UI";
                font-size: 11.5px;
                font-weight: 600;
            }
            QPushButton#RecStopBtn:hover {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #F2392E, stop:1 #E02B20);
            }
            QPushButton#RecStopBtn:pressed {
                background: #CC241B;
            }
            QPushButton#RecStopBtn:disabled {
                background: #AEAEB2;
            }
            QPushButton#RecCancelBtn {
                background: transparent;
                color: #8E8E93;
                border: none;
                border-radius: 8px;
                padding: 4px 7px;
                font-family: "Segoe UI", "Microsoft YaHei UI";
                font-size: 11.5px;
            }
            QPushButton#RecCancelBtn:hover {
                background: rgba(255, 59, 48, 18);
                color: #FF3B30;
            }
            """
        )
        self.ensurePolished()
        for label, longest in ((self._time_lbl, "9999:59"), (self._status_lbl, "正在生成 GIF…")):
            label.setFixedWidth(label.fontMetrics().horizontalAdvance(longest) + 2)
        self._btn_pause.setFixedSize(self._btn_pause.sizeHint().width(), 32)
        self._btn_stop.setText("重试保存")
        self._btn_stop.setFixedSize(self._btn_stop.sizeHint().width(), 32)
        self._btn_stop.setText("完成")
        self._btn_cancel.setFixedSize(30, 32)
        self.setFixedSize(self.sizeHint())

    def show_near_selection(self) -> None:
        self._excluded_from_capture = _exclude_from_capture(self)
        anchor = self._anchor
        primary = QGuiApplication.screenAt(anchor.center()) or QGuiApplication.primaryScreen()
        screens = [primary] + [screen for screen in QGuiApplication.screens() if screen != primary]
        gap = 3
        for screen in screens:
            area = screen.availableGeometry().adjusted(6, 6, -6, -6)
            spaces = (
                area.adjusted(0, max(0, anchor.bottom() + gap + 1 - area.top()), 0, 0),
                area.adjusted(0, 0, 0, min(0, anchor.top() - gap - 1 - area.bottom())),
                area.adjusted(max(0, anchor.right() + gap + 1 - area.left()), 0, 0, 0),
                area.adjusted(0, 0, min(0, anchor.left() - gap - 1 - area.right()), 0),
            ) if area.intersects(anchor) else (area,)
            for space in spaces:
                if space.width() >= self.width() and space.height() >= self.height():
                    self.move(self._clamp_position(anchor.center() - self.rect().center(), space))
                    self.show()
                    return

        if self._excluded_from_capture:
            area = primary.availableGeometry().adjusted(6, 6, -6, -6)
            self.move(self._clamp_position(QPoint(anchor.center().x() - self.width() // 2, area.bottom()), area))
            self.show()

    def _clamp_position(self, pos: QPoint, area: QRect) -> QPoint:
        return QPoint(
            max(area.left(), min(pos.x(), area.right() - self.width() + 1)),
            max(area.top(), min(pos.y(), area.bottom() - self.height() + 1)),
        )

    def update_elapsed(self, secs: float) -> None:
        total = max(0, int(secs))
        if total != self._elapsed_second:
            self._elapsed_second = total
            self._time_lbl.setText(f"{total // 60:02d}:{total % 60:02d}")

    def set_finalizing(self, msg: str) -> None:
        self._status_lbl.setText(msg)
        self._btn_pause.setEnabled(False)
        self._btn_stop.setEnabled(False)
        self._btn_cancel.setEnabled(False)
        self._dot.set_mode("processing")

    def set_recording(self, paused: bool, capture_backend: str, hardware_encoding: bool) -> None:
        self._status_lbl.setText("已暂停" if paused else "录制中")
        capture_name = "显卡捕获" if capture_backend == "dxgi" else "兼容捕获"
        encoder_name = "显卡编码" if hardware_encoding else "CPU 编码"
        self._status_lbl.setToolTip(f"{capture_name} · {encoder_name}")
        self._btn_pause.setText("继续" if paused else "暂停")
        self._btn_pause.setEnabled(True)
        self._btn_stop.setEnabled(True)
        self._btn_cancel.setEnabled(True)
        self._dot.set_mode("paused" if paused else "recording")

    def set_save_failed(self) -> None:
        # A full-screen recording can hide the bar on systems without capture exclusion.
        # Once no recording is active, the recovery controls can safely appear anywhere.
        if not self.isVisible():
            screen = QGuiApplication.screenAt(self._anchor.center()) or QGuiApplication.primaryScreen()
            area = screen.availableGeometry()
            self.move(self._clamp_position(area.center() - self.rect().center(), area))
            self.show()
        self._status_lbl.setText("保存失败")
        self._status_lbl.setToolTip("原始录制分段已保留")
        self._btn_pause.setEnabled(False)
        self._btn_stop.setText("重试保存")
        self._btn_stop.setToolTip("选择目录并重试保存")
        self._btn_stop.setEnabled(True)
        self._btn_cancel.setToolTip("关闭，保留原始分段")
        self._btn_cancel.setEnabled(True)
        self._dot.set_mode("paused")

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # type: ignore[override]
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            cursor = event.globalPosition().toPoint()
            screen = QGuiApplication.screenAt(cursor) or self.screen()
            pos = self._clamp_position(cursor - self._drag_offset, screen.availableGeometry())
            if self._excluded_from_capture or not self._anchor.intersects(QRect(pos, self.size())):
                self.move(pos)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # type: ignore[override]
        self._drag_offset = None
        super().mouseReleaseEvent(event)


# ── QQ-Style Apple-Light Loop Preview Window (MP4 + Synced Audio / GIF) ──────

_winmm = ctypes.WinDLL("winmm")
_winmm.mciSendStringW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.UINT, wintypes.HANDLE]
_winmm.mciSendStringW.restype = wintypes.DWORD


def _mci(cmd: str) -> int:
    try:
        buf = ctypes.create_unicode_buffer(256)
        return int(_winmm.mciSendStringW(cmd, buf, 256, None))
    except Exception:
        return -1


@lru_cache(maxsize=48)
def _make_edit_icon(kind: str, color: str = "#48484A", size: int = 14) -> QIcon:
    pm = QPixmap(size * 2, size * 2)
    pm.setDevicePixelRatio(2.0)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.scale(size / 18.0, size / 18.0)
    c = QColor(color)
    pen = QPen(c, 1.65, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)

    if kind == "play":
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(c)
        p.drawPolygon(QPolygonF([QPointF(5, 3), QPointF(5, 15), QPointF(15, 9)]))
    elif kind == "pause":
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(c)
        p.drawRoundedRect(QRectF(5, 3, 3, 12), 1, 1)
        p.drawRoundedRect(QRectF(10, 3, 3, 12), 1, 1)
    elif kind == "scissors":
        # Clean Apple SF-style scissors glyph
        p.drawEllipse(QRectF(2.5, 3.0, 4.2, 4.2))
        p.drawEllipse(QRectF(2.5, 10.8, 4.2, 4.2))
        p.drawLine(QPointF(6.3, 6.2), QPointF(15.2, 13.0))
        p.drawLine(QPointF(6.3, 11.8), QPointF(15.2, 5.0))
    elif kind == "crop":
        # Clean Apple SF-style crop glyph
        p.drawLine(QPointF(5.2, 2.2), QPointF(5.2, 12.8))
        p.drawLine(QPointF(5.2, 12.8), QPointF(15.8, 12.8))
        p.drawLine(QPointF(2.2, 5.2), QPointF(12.8, 5.2))
        p.drawLine(QPointF(12.8, 5.2), QPointF(12.8, 15.8))
    elif kind == "mute_on":
        # Speaker with slash (muted)
        sp = QPainterPath()
        sp.moveTo(2.4, 6.8)
        sp.lineTo(5.2, 6.8)
        sp.lineTo(9.0, 3.7)
        sp.lineTo(9.0, 14.3)
        sp.lineTo(5.2, 11.2)
        sp.lineTo(2.4, 11.2)
        sp.closeSubpath()
        p.drawPath(sp)
        p.drawLine(QPointF(12.0, 6.6), QPointF(15.6, 11.4))
        p.drawLine(QPointF(15.6, 6.6), QPointF(12.0, 11.4))
    elif kind == "mute_off":
        # Speaker with wave (sound kept)
        sp = QPainterPath()
        sp.moveTo(2.4, 6.8)
        sp.lineTo(5.2, 6.8)
        sp.lineTo(9.0, 3.7)
        sp.lineTo(9.0, 14.3)
        sp.lineTo(5.2, 11.2)
        sp.lineTo(2.4, 11.2)
        sp.closeSubpath()
        p.drawPath(sp)
        p.drawArc(QRectF(8.8, 5.8, 4.4, 6.4), -52 * 16, 104 * 16)
        p.drawArc(QRectF(10.2, 3.6, 5.6, 10.8), -52 * 16, 104 * 16)
    elif kind == "reset":
        p.drawArc(QRectF(3.2, 3.2, 11.6, 11.6), 45 * 16, 285 * 16)
        p.drawLine(QPointF(12.6, 3.0), QPointF(13.6, 6.2))
        p.drawLine(QPointF(13.6, 6.2), QPointF(10.3, 6.4))

    p.end()
    return QIcon(pm)


class _ThumbStripWorker(QThread):
    """Extracts a lightweight horizontal strip of preview thumbnails for the trim timeline."""

    thumbs_ready = Signal(list)  # list[QImage]

    def __init__(
        self,
        ffmpeg_exe: str,
        media_path: Path,
        duration_secs: float,
        count: int = 10,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._ffmpeg = ffmpeg_exe
        self._path = Path(media_path)
        self._duration = max(0.2, float(duration_secs))
        self._count = max(4, min(14, int(count)))

    def _extract(self, args: list[str], timeout: float) -> bytes:
        if self.isInterruptionRequested() or timeout <= 0:
            return b""
        deadline = time.monotonic() + timeout
        with subprocess.Popen(
            [self._ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", *args],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=_CREATE_NO_WINDOW,
        ) as proc:
            try:
                while not self.isInterruptionRequested():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        return proc.communicate(timeout=min(0.1, remaining))[0]
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
        return b""

    def _frame_at(self, timestamp: float, timeout: float, *, fast: bool = False) -> QImage:
        data = self._extract(
            ["-ss", f"{timestamp:.6f}", *(["-noaccurate_seek"] if fast else []),
             "-threads", "2", "-i", str(self._path),
             "-map", "0:v:0", "-an", "-filter_threads", "1",
             "-vf", "scale=-2:44:flags=fast_bilinear", "-frames:v", "1",
             "-f", "image2pipe", "-c:v", "mjpeg", "-threads", "1", "pipe:1"],
            timeout,
        )
        return QImage.fromData(data)

    def _gif_frames(self) -> list[QImage]:
        # GIF frames can depend on all previous frames. Decode the animation once.
        with tempfile.TemporaryDirectory(prefix="snapai_thumbs_") as folder:
            output = Path(folder)
            self._extract(
                ["-i", str(self._path), "-an", "-filter_threads", "1",
                 "-vf", f"fps={self._count / self._duration:.9f},scale=-2:44:flags=fast_bilinear",
                 "-frames:v", str(self._count), "-q:v", "6", "-threads", "1",
                 str(output / "tile_%02d.jpg")],
                6.0,
            )
            return [QImage(str(output / f"tile_{i + 1:02d}.jpg")) for i in range(self._count)]

    def run(self) -> None:
        imgs = [QImage() for _ in range(self._count)]
        try:
            if self._path.suffix.lower() == ".gif":
                imgs = self._gif_frames()
            else:
                # Sample each slot independently. A corrupt or slow seek keeps its own
                # slot empty rather than shifting the rest of the strip in time.
                for i in range(self._count):
                    if self.isInterruptionRequested():
                        return
                    timestamp = self._duration * (i + 0.5) / self._count
                    image = self._frame_at(timestamp, 0.8)
                    imgs[i] = self._frame_at(timestamp, 0.35, fast=True) if image.isNull() else image
            if not any(not im.isNull() for im in imgs):
                imgs[0] = self._frame_at(0.0, 1.2)
        except OSError:
            pass
        if not self.isInterruptionRequested():
            self.thumbs_ready.emit(imgs if any(not im.isNull() for im in imgs) else [])


class _TrimTimelineWidget(QWidget):
    """Apple QuickTime / iOS Photos style filmstrip trim timeline with dual handles & playhead."""

    range_changed = Signal(float, float)  # (start_ratio, end_ratio) in [0.0, 1.0]
    range_drag_finished = Signal(float, float, str)  # (start_ratio, end_ratio, which "left"|"right")
    scrub_started = Signal()
    scrub_moved = Signal(float)
    scrub_finished = Signal(float)

    _HANDLE_W = 13
    _V_PAD = 4

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._thumbs: list[QImage] = []
        self._start = 0.0
        self._end = 1.0
        self._playhead = 0.0
        self._min_span = 0.04
        self._key_step = 0.05
        self._drag_mode: str = ""  # "" | "left" | "right" | "playhead"
        self._hover_part: str = ""
        self._thumb_opacity: float = 0.0
        self._thumb_fade_anim: QVariantAnimation | None = None
        self.setFixedHeight(58)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName("剪辑时间轴")
        self.setToolTip("点击定位，拖动两端调整片段。方向键定位，Shift + 方向键调整起点，Ctrl + 方向键调整终点。")

    def set_duration_hint(self, duration_secs: float) -> None:
        dur = max(0.2, float(duration_secs))
        self._min_span = min(0.5, max(0.0001, 0.25 / dur))
        self._key_step = min(0.25, 1.0 / dur)

    def set_thumbs(self, imgs: list[QImage]) -> None:
        self._thumbs = list(imgs)
        if self._thumb_fade_anim is not None:
            self._thumb_fade_anim.stop()
            self._thumb_fade_anim.deleteLater()
            self._thumb_fade_anim = None
        if self._thumbs and animations_enabled():
            self._thumb_opacity = 0.0
            anim = QVariantAnimation(self)
            anim.setDuration(240)
            anim.setStartValue(0.0)
            anim.setEndValue(1.0)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            anim.valueChanged.connect(self._on_thumb_fade)
            self._thumb_fade_anim = anim
            anim.start()
        else:
            self._thumb_opacity = 1.0 if self._thumbs else 0.0
        self.update()

    def _on_thumb_fade(self, val) -> None:
        self._thumb_opacity = float(val)
        self.update()

    def set_range(self, start: float, end: float) -> None:
        self._start = max(0.0, min(1.0 - self._min_span, float(start)))
        self._end = max(self._start + self._min_span, min(1.0, float(end)))
        self._playhead = max(self._start, min(self._end, self._playhead))
        self.update()

    def reset_range(self) -> None:
        self._start = 0.0
        self._end = 1.0
        self._playhead = 0.0
        self.update()

    def set_playhead(self, ratio: float) -> None:
        if self._drag_mode == "playhead":
            return
        new_pos = max(0.0, min(1.0, float(ratio)))
        old_x = self._ratio_to_x(self._playhead)
        new_x = self._ratio_to_x(new_pos)
        self._playhead = new_pos
        if round(old_x) != round(new_x) or (self._thumb_opacity < 1 and self._thumbs):
            for x in (old_x, new_x):
                self.update(round(x) - 6, 0, 13, self.height())

    @property
    def start_ratio(self) -> float:
        return self._start

    @property
    def end_ratio(self) -> float:
        return self._end

    def _track_rect(self) -> QRectF:
        return QRectF(
            float(self._HANDLE_W),
            float(self._V_PAD),
            max(10.0, float(self.width() - self._HANDLE_W * 2)),
            max(10.0, float(self.height() - self._V_PAD * 2)),
        )

    def _x_to_ratio(self, x: float) -> float:
        tr = self._track_rect()
        return max(0.0, min(1.0, (x - tr.left()) / max(1.0, tr.width())))

    def _ratio_to_x(self, r: float) -> float:
        tr = self._track_rect()
        return tr.left() + max(0.0, min(1.0, r)) * tr.width()

    def _hit_test(self, x: float) -> str:
        x0 = self._ratio_to_x(self._start)
        x1 = self._ratio_to_x(self._end)
        hw = float(self._HANDLE_W)
        if x0 - hw - 4.0 <= x <= x0 + 5.0:
            return "left"
        if x1 - 5.0 <= x <= x1 + hw + 4.0:
            return "right"
        return "playhead"

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        x = float(event.position().x())
        mode = self._hit_test(x)
        self._drag_mode = mode
        if mode == "playhead":
            r = max(self._start, min(self._end, self._x_to_ratio(x)))
            self._playhead = r
            self.scrub_started.emit()
            self.scrub_moved.emit(r)
            self.update()
        else:
            self.scrub_started.emit()
            self._apply_handle_drag(x)
        event.accept()

    def mouseMoveEvent(self, event) -> None:  # type: ignore[override]
        x = float(event.position().x())
        if not self._drag_mode:
            hit = self._hit_test(x)
            if hit != self._hover_part:
                self._hover_part = hit
                self.update()
            if hit in ("left", "right"):
                self.setCursor(Qt.CursorShape.SizeHorCursor)
            else:
                self.setCursor(Qt.CursorShape.PointingHandCursor)
            super().mouseMoveEvent(event)
            return

        if self._drag_mode == "playhead":
            r = max(self._start, min(self._end, self._x_to_ratio(x)))
            self._playhead = r
            self.scrub_moved.emit(r)
            self.update()
        else:
            self._apply_handle_drag(x)
        event.accept()

    def mouseReleaseEvent(self, event) -> None:  # type: ignore[override]
        if not self._drag_mode:
            super().mouseReleaseEvent(event)
            return
        mode = self._drag_mode
        self._drag_mode = ""
        if mode == "playhead":
            self.scrub_finished.emit(self._playhead)
        else:
            self.range_drag_finished.emit(self._start, self._end, mode)
        event.accept()

    def _apply_handle_drag(self, x: float) -> None:
        r = self._x_to_ratio(x)
        if self._drag_mode == "left":
            self._start = max(0.0, min(self._end - self._min_span, r))
            self._playhead = self._start
            self.range_changed.emit(self._start, self._end)
            self.scrub_moved.emit(self._start)
        elif self._drag_mode == "right":
            self._end = min(1.0, max(self._start + self._min_span, r))
            self._playhead = self._end
            self.range_changed.emit(self._start, self._end)
            self.scrub_moved.emit(self._end)
        self.update()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        if key not in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Home, Qt.Key.Key_End):
            super().keyPressEvent(event)
            return
        delta = (-1 if key == Qt.Key.Key_Left else 1) * self._key_step
        modifiers = event.modifiers()
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Right) and modifiers & (
            Qt.KeyboardModifier.ShiftModifier | Qt.KeyboardModifier.ControlModifier
        ):
            self._drag_mode = "left" if modifiers & Qt.KeyboardModifier.ShiftModifier else "right"
            edge = self._start if self._drag_mode == "left" else self._end
            self.scrub_started.emit()
            self._apply_handle_drag(self._ratio_to_x(edge + delta))
            edge, self._drag_mode = self._drag_mode, ""
            self.range_drag_finished.emit(self._start, self._end, edge)
        else:
            if key == Qt.Key.Key_Home:
                target = self._start
            elif key == Qt.Key.Key_End:
                target = self._end
            else:
                target = self._playhead + delta
            self.set_playhead(max(self._start, min(self._end, target)))
            self.scrub_started.emit()
            self.scrub_finished.emit(self._playhead)
        event.accept()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        tr = self._track_rect()
        hw = float(self._HANDLE_W)
        x0 = self._ratio_to_x(self._start)
        x1 = self._ratio_to_x(self._end)
        xp = self._ratio_to_x(max(self._start, min(self._end, self._playhead)))

        # 1. Rounded filmstrip background & thumbnails
        strip_clip = QPainterPath()
        strip_clip.addRoundedRect(tr, 6.0, 6.0)
        p.save()
        p.setClipPath(strip_clip)
        p.fillRect(tr, QColor("#1C1C1E"))

        if self._thumbs:
            p.save()
            p.setOpacity(max(0.0, min(1.0, self._thumb_opacity)))
            n = len(self._thumbs)
            cell_w = tr.width() / n
            for i, im in enumerate(self._thumbs):
                if im.isNull():
                    continue
                cell = QRectF(tr.left() + i * cell_w, tr.top(), cell_w + 0.8, tr.height())
                # Center-crop aspect-fill inside each filmstrip tile
                iw, ih = float(im.width()), float(im.height())
                if iw > 0 and ih > 0:
                    scale = max(cell.width() / iw, cell.height() / ih)
                    sw, sh = cell.width() / scale, cell.height() / scale
                    sx, sy = (iw - sw) * 0.5, (ih - sh) * 0.5
                    p.drawImage(cell, im, QRectF(sx, sy, sw, sh))
            p.restore()
        else:
            # Subtle loading stripes before thumbnails arrive
            p.setPen(QPen(QColor(255, 255, 255, 16), 1.0))
            step = tr.width() / 8.0
            for i in range(1, 8):
                lx = tr.left() + i * step
                p.drawLine(QPointF(lx, tr.top()), QPointF(lx, tr.bottom()))

        # 2. Dimmed overlays outside active trim range
        if x0 > tr.left():
            p.fillRect(QRectF(tr.left(), tr.top(), x0 - tr.left(), tr.height()), QColor(0, 0, 0, 150))
        if x1 < tr.right():
            p.fillRect(QRectF(x1, tr.top(), tr.right() - x1, tr.height()), QColor(0, 0, 0, 150))
        p.restore()

        # Subtle outline around full track
        p.setPen(QPen(QColor(15, 23, 42, 34), 1.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(tr.adjusted(0.5, 0.5, -0.5, -0.5), 6.0, 6.0)

        # 3. Apple-blue trim frame (top/bottom bars + tactile left/right pill handles)
        accent = QColor("#007AFF")
        left_col = QColor("#1A8CFF") if (self._drag_mode == "left" or self._hover_part == "left") else accent
        right_col = QColor("#1A8CFF") if (self._drag_mode == "right" or self._hover_part == "right") else accent
        bar_h = 3.0
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(accent)
        p.drawRect(QRectF(x0 - 1.0, tr.top(), (x1 - x0) + 2.0, bar_h))
        p.drawRect(QRectF(x0 - 1.0, tr.bottom() - bar_h, (x1 - x0) + 2.0, bar_h))

        # Left handle (rounded on outer left)
        lh = QRectF(x0 - hw, tr.top(), hw, tr.height())
        lp = QPainterPath()
        lp.moveTo(lh.right(), lh.top())
        lp.lineTo(lh.left() + 6.0, lh.top())
        lp.quadTo(lh.left(), lh.top(), lh.left(), lh.top() + 6.0)
        lp.lineTo(lh.left(), lh.bottom() - 6.0)
        lp.quadTo(lh.left(), lh.bottom(), lh.left() + 6.0, lh.bottom())
        lp.lineTo(lh.right(), lh.bottom())
        lp.closeSubpath()
        p.fillPath(lp, left_col)

        # Right handle (rounded on outer right)
        rh = QRectF(x1, tr.top(), hw, tr.height())
        rp = QPainterPath()
        rp.moveTo(rh.left(), rh.top())
        rp.lineTo(rh.right() - 6.0, rh.top())
        rp.quadTo(rh.right(), rh.top(), rh.right(), rh.top() + 6.0)
        rp.lineTo(rh.right(), rh.bottom() - 6.0)
        rp.quadTo(rh.right(), rh.bottom(), rh.right() - 6.0, rh.bottom())
        rp.lineTo(rh.left(), rh.bottom())
        rp.closeSubpath()
        p.fillPath(rp, right_col)

        # Crisp white vertical grip ticks inside handles
        p.setPen(QPen(QColor("#FFFFFF"), 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        cy = tr.center().y()
        p.drawLine(QPointF(lh.center().x(), cy - 6.5), QPointF(lh.center().x(), cy + 6.5))
        p.drawLine(QPointF(rh.center().x(), cy - 6.5), QPointF(rh.center().x(), cy + 6.5))

        # 4. Crisp white playhead needle with soft dark halo
        ph_top = tr.top() - 2.0
        ph_bot = tr.bottom() + 2.0
        p.setPen(QPen(QColor(0, 0, 0, 120), 4.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(QPointF(xp, ph_top), QPointF(xp, ph_bot))
        p.setPen(QPen(QColor("#FFFFFF"), 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(QPointF(xp, ph_top), QPointF(xp, ph_bot))
        p.end()


class _MediaStageWidget(QWidget):
    """Rounded crisp media viewport supporting playback toggle and interactive Apple-style video crop."""

    clicked = Signal()
    context_menu_requested = Signal(QPoint)
    crop_changed = Signal(QRectF)  # normalized QRectF in [0..1, 0..1]

    _HANDLE_MARGIN = 10.0

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._image = QImage()
        self._paused = False
        self._src_w = 640
        self._src_h = 360
        self._crop_mode = False
        self._show_crop_preview = False
        self._crop_norm = QRectF(0.0, 0.0, 1.0, 1.0)
        self._drag_kind = ""  # "" | "move" | "draw" | edges e.g. "lt", "r", "rb"
        self._drag_origin = QPointF()
        self._orig_crop = QRectF()
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_source_size(self, w: int, h: int) -> None:
        self._src_w = max(16, int(w))
        self._src_h = max(16, int(h))
        self.update()

    def set_frame(self, img: QImage) -> None:
        self._image = img
        self.update()

    def set_paused(self, paused: bool) -> None:
        self._paused = paused
        self.update()

    def set_crop_preview(self, visible: bool) -> None:
        self._show_crop_preview = visible
        self.update()

    def set_crop_mode(self, enabled: bool) -> None:
        self._crop_mode = bool(enabled)
        self._drag_kind = ""
        if not self._crop_mode:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.update()

    def reset_crop(self) -> None:
        self._crop_norm = QRectF(0.0, 0.0, 1.0, 1.0)
        self.crop_changed.emit(QRectF(self._crop_norm))
        self.update()

    def has_active_crop(self) -> bool:
        r = self._crop_norm
        return r.left() > 0.005 or r.top() > 0.005 or r.right() < 0.995 or r.bottom() < 0.995

    def crop_pixels(self) -> tuple[int, int, int, int] | None:
        if not self.has_active_crop():
            return None
        cx = int(round(self._crop_norm.left() * self._src_w))
        cy = int(round(self._crop_norm.top() * self._src_h))
        cw = int(round(self._crop_norm.width() * self._src_w))
        ch = int(round(self._crop_norm.height() * self._src_h))
        cx = max(0, min(cx, self._src_w - 16))
        cy = max(0, min(cy, self._src_h - 16))
        cw = max(16, min(cw, self._src_w - cx)) & ~1
        ch = max(16, min(ch, self._src_h - cy)) & ~1
        if cw >= self._src_w - 2 and ch >= self._src_h - 2:
            return None
        return (cx, cy, max(16, cw), max(16, ch))

    def _video_display_rect(self) -> QRectF:
        r = QRectF(self.rect())
        if not self._image.isNull() and self._image.width() > 0 and self._image.height() > 0:
            iw, ih = float(self._image.width()), float(self._image.height())
        else:
            iw, ih = float(self._src_w), float(self._src_h)
        scale = min(r.width() / iw, r.height() / ih)
        dw, dh = iw * scale, ih * scale
        dx = r.left() + (r.width() - dw) * 0.5
        dy = r.top() + (r.height() - dh) * 0.5
        return QRectF(dx, dy, dw, dh)

    def _crop_display_rect(self, vr: QRectF) -> QRectF:
        return QRectF(
            vr.left() + self._crop_norm.left() * vr.width(),
            vr.top() + self._crop_norm.top() * vr.height(),
            self._crop_norm.width() * vr.width(),
            self._crop_norm.height() * vr.height(),
        )

    def _hit_crop_edges(self, pos: QPointF, cr: QRectF) -> str:
        m = self._HANDLE_MARGIN
        edges = ""
        if abs(pos.x() - cr.left()) <= m and cr.top() - m <= pos.y() <= cr.bottom() + m:
            edges += "l"
        elif abs(pos.x() - cr.right()) <= m and cr.top() - m <= pos.y() <= cr.bottom() + m:
            edges += "r"
        if abs(pos.y() - cr.top()) <= m and cr.left() - m <= pos.x() <= cr.right() + m:
            edges += "t"
        elif abs(pos.y() - cr.bottom()) <= m and cr.left() - m <= pos.x() <= cr.right() + m:
            edges += "b"
        if edges:
            return edges
        if self.has_active_crop() and cr.contains(pos):
            return "move"
        return "draw"

    def _cursor_for_crop_hit(self, hit: str) -> Qt.CursorShape:
        if hit in ("lt", "rb"):
            return Qt.CursorShape.SizeFDiagCursor
        if hit in ("rt", "lb"):
            return Qt.CursorShape.SizeBDiagCursor
        if hit in ("l", "r"):
            return Qt.CursorShape.SizeHorCursor
        if hit in ("t", "b"):
            return Qt.CursorShape.SizeVerCursor
        if hit == "move":
            return Qt.CursorShape.SizeAllCursor
        return Qt.CursorShape.CrossCursor

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        if event.button() == Qt.MouseButton.RightButton:
            self.context_menu_requested.emit(event.globalPosition().toPoint())
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            if not self._crop_mode:
                self.clicked.emit()
                event.accept()
                return
            pos = event.position()
            vr = self._video_display_rect()
            cr = self._crop_display_rect(vr)
            self._drag_kind = self._hit_crop_edges(pos, cr)
            self._drag_origin = pos
            self._orig_crop = QRectF(self._crop_norm)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # type: ignore[override]
        if not self._crop_mode:
            super().mouseMoveEvent(event)
            return
        pos = event.position()
        vr = self._video_display_rect()
        if not self._drag_kind:
            cr = self._crop_display_rect(vr)
            self.setCursor(self._cursor_for_crop_hit(self._hit_crop_edges(pos, cr)))
            super().mouseMoveEvent(event)
            return

        vw = max(1.0, vr.width())
        vh = max(1.0, vr.height())
        min_w = min(1.0, max(18.0 / vw, 16.0 / self._src_w))
        min_h = min(1.0, max(18.0 / vh, 16.0 / self._src_h))

        if self._drag_kind == "move":
            dx = (pos.x() - self._drag_origin.x()) / vw
            dy = (pos.y() - self._drag_origin.y()) / vh
            nx = max(0.0, min(1.0 - self._orig_crop.width(), self._orig_crop.left() + dx))
            ny = max(0.0, min(1.0 - self._orig_crop.height(), self._orig_crop.top() + dy))
            self._crop_norm = QRectF(nx, ny, self._orig_crop.width(), self._orig_crop.height())
        elif self._drag_kind == "draw":
            x0 = max(0.0, min(1.0, (self._drag_origin.x() - vr.left()) / vw))
            y0 = max(0.0, min(1.0, (self._drag_origin.y() - vr.top()) / vh))
            x1 = max(0.0, min(1.0, (pos.x() - vr.left()) / vw))
            y1 = max(0.0, min(1.0, (pos.y() - vr.top()) / vh))
            lx, rx = min(x0, x1), max(x0, x1)
            ty, by = min(y0, y1), max(y0, y1)
            if rx - lx >= min_w and by - ty >= min_h:
                self._crop_norm = QRectF(lx, ty, rx - lx, by - ty)
        else:
            l = self._orig_crop.left()
            t = self._orig_crop.top()
            r_edge = self._orig_crop.right()
            b_edge = self._orig_crop.bottom()
            nx = max(0.0, min(1.0, (pos.x() - vr.left()) / vw))
            ny = max(0.0, min(1.0, (pos.y() - vr.top()) / vh))
            if "l" in self._drag_kind:
                l = min(r_edge - min_w, nx)
            if "r" in self._drag_kind:
                r_edge = max(l + min_w, nx)
            if "t" in self._drag_kind:
                t = min(b_edge - min_h, ny)
            if "b" in self._drag_kind:
                b_edge = max(t + min_h, ny)
            self._crop_norm = QRectF(l, t, r_edge - l, b_edge - t)

        self.crop_changed.emit(QRectF(self._crop_norm))
        self.update()
        event.accept()

    def mouseReleaseEvent(self, event) -> None:  # type: ignore[override]
        if self._drag_kind:
            self._drag_kind = ""
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        r = QRectF(self.rect())
        clip = QPainterPath()
        clip.addRoundedRect(r, 10.0, 10.0)
        p.save()
        p.setClipPath(clip)
        p.fillRect(r, QColor("#14161B"))

        vr = self._video_display_rect()
        if not self._image.isNull():
            p.drawImage(vr, self._image)
        elif not self._paused:
            p.setFont(QFont("Microsoft YaHei UI", 11))
            p.setPen(QColor("#BBC5D6"))
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, "正在载入预览…")

        if self._crop_mode or (self._show_crop_preview and self.has_active_crop()):
            cr = self._crop_display_rect(vr)
            # Darken cropped-out area cleanly
            scrim = QColor(0, 0, 0, 138 if self._crop_mode else 95)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(scrim)
            p.drawRect(QRectF(vr.left(), vr.top(), vr.width(), max(0.0, cr.top() - vr.top())))
            p.drawRect(QRectF(vr.left(), cr.bottom(), vr.width(), max(0.0, vr.bottom() - cr.bottom())))
            p.drawRect(QRectF(vr.left(), cr.top(), max(0.0, cr.left() - vr.left()), cr.height()))
            p.drawRect(QRectF(cr.right(), cr.top(), max(0.0, vr.right() - cr.right()), cr.height()))

            if self._crop_mode:
                # Subtle rule-of-thirds guides
                p.setPen(QPen(QColor(255, 255, 255, 72), 0.8))
                for k in (1.0 / 3.0, 2.0 / 3.0):
                    p.drawLine(QPointF(cr.left() + cr.width() * k, cr.top()), QPointF(cr.left() + cr.width() * k, cr.bottom()))
                    p.drawLine(QPointF(cr.left(), cr.top() + cr.height() * k), QPointF(cr.right(), cr.top() + cr.height() * k))

                # Crisp white crop border
                p.setPen(QPen(QColor(255, 255, 255, 235), 1.4))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRect(cr)

                # Bold Apple-white L-brackets at 4 corners
                arm = min(14.0, cr.width() * 0.25, cr.height() * 0.25)
                p.setPen(QPen(QColor("#FFFFFF"), 3.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
                for (cx, cy, sx, sy) in (
                    (cr.left(), cr.top(), 1.0, 1.0),
                    (cr.right(), cr.top(), -1.0, 1.0),
                    (cr.left(), cr.bottom(), 1.0, -1.0),
                    (cr.right(), cr.bottom(), -1.0, -1.0),
                ):
                    p.drawLine(QPointF(cx, cy), QPointF(cx + sx * arm, cy))
                    p.drawLine(QPointF(cx, cy), QPointF(cx, cy + sy * arm))

                # Live pixel size badge
                cpx = self.crop_pixels()
                bw, bh = (cpx[2], cpx[3]) if cpx is not None else (self._src_w, self._src_h)
                badge_txt = f"{bw} × {bh}"
                p.setFont(QFont("Consolas", 9, QFont.Weight.DemiBold))
                fm = p.fontMetrics()
                tw = fm.horizontalAdvance(badge_txt) + 14
                th = 20
                bx = min(cr.left() + 8.0, vr.right() - tw - 6.0)
                by = cr.top() + 8.0 if cr.height() > 42 else max(vr.top() + 6.0, cr.top() - th - 6.0)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(15, 23, 42, 185))
                p.drawRoundedRect(QRectF(bx, by, tw, th), 6.0, 6.0)
                p.setPen(QColor("#FFFFFF"))
                p.drawText(QRectF(bx, by, tw, th), Qt.AlignmentFlag.AlignCenter, badge_txt)
            else:
                p.setPen(QPen(QColor(0, 122, 255, 210), 1.4, Qt.PenStyle.DashLine))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRect(cr)

        if self._paused and not self._crop_mode:
            cx, cy = r.center().x(), r.center().y()
            # Apple frosted glass pause badge
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(0, 0, 0, 62))
            p.drawEllipse(QPointF(cx, cy + 2.0), 27.0, 27.0)
            p.setBrush(QColor(255, 255, 255, 218))
            p.setPen(QPen(QColor(255, 255, 255, 240), 1.2))
            p.drawEllipse(QPointF(cx, cy), 25.0, 25.0)
            tri = QPolygonF(
                [
                    QPointF(cx - 6.5, cy - 10.0),
                    QPointF(cx - 6.5, cy + 10.0),
                    QPointF(cx + 11.0, cy),
                ]
            )
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#1D1D1F"))
            p.drawPolygon(tri)

        p.restore()
        p.setPen(QPen(QColor(15, 23, 42, 32), 1.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(r.adjusted(0.5, 0.5, -0.5, -0.5), 10.0, 10.0)
        p.end()


def _preview_decode_command(
    ffmpeg: str, source: Path, seconds: float, width: int, height: int, fps: float | None = None,
) -> list[str]:
    gif = source.suffix.lower() == ".gif"
    seek = ["-ss", f"{seconds:.4f}"] if seconds > 0 else []
    scale = f"scale={width}:{height}:flags=bilinear"
    filters = [f"fps={fps:.6f}", scale] if fps is not None else [scale]
    return [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
        *([] if gif else seek), "-threads", "2", "-i", str(source), *(seek if gif else []),
        "-map", "0:v:0", "-an", "-filter_threads", "1", "-vf", ",".join(filters),
        *(["-frames:v", "1"] if fps is None else []),
        "-f", "rawvideo", "-pix_fmt", "rgba" if gif else "rgb24", "-threads", "1", "pipe:1",
    ]


class _MP4PlaybackWorker(QThread):
    def __init__(self, command: list[str], start: float, fps: float, frame_bytes: int) -> None:
        super().__init__()
        self._command = command
        self._start = start
        self._fps = fps
        self._frame_bytes = frame_bytes
        self._proc: subprocess.Popen[bytes] | None = None
        self._stop = threading.Event()
        self.frames: queue.Queue[tuple[float, bytes] | None] = queue.Queue(maxsize=6)

    def cancel(self) -> None:
        self._stop.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def _offer(self, frame: tuple[float, bytes] | None) -> bool:
        while not self._stop.is_set():
            try:
                self.frames.put(frame, timeout=0.04)
                return True
            except queue.Full:
                continue
        return False

    def run(self) -> None:
        try:
            with subprocess.Popen(
                self._command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=_CREATE_NO_WINDOW,
            ) as proc:
                self._proc = proc
                try:
                    index = 0
                    while not self._stop.is_set():
                        data = proc.stdout.read(self._frame_bytes)
                        if len(data) < self._frame_bytes:
                            break
                        if not self._offer((self._start + index / self._fps, data)):
                            break
                        index += 1
                finally:
                    if proc.poll() is None:
                        proc.terminate()
                    self._proc = None
        except OSError:
            pass
        self._offer(None)


def _preview_image(data: bytes, width: int, height: int, gif: bool) -> QImage:
    stride = width * (4 if gif else 3)
    if len(data) != stride * height:
        return QImage()
    fmt = QImage.Format.Format_RGBA8888 if gif else QImage.Format.Format_RGB888
    return QImage(data, width, height, stride, fmt).copy()


class _PreviewFrameWorker(QThread):
    decoded = Signal(float, QImage)

    def __init__(self, ffmpeg: str, path: Path, sec: float, width: int, height: int) -> None:
        super().__init__()
        self._ffmpeg, self._path, self._sec = ffmpeg, path, sec
        self._width, self._height = width, height

    def run(self) -> None:
        image = QImage()
        width, height = self._width, self._height
        gif = self._path.suffix.lower() == ".gif"
        try:
            if self.isInterruptionRequested():
                return
            with subprocess.Popen(
                _preview_decode_command(self._ffmpeg, self._path, self._sec, width, height),
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=_CREATE_NO_WINDOW,
            ) as proc:
                deadline = time.monotonic() + (4.0 if gif else 1.2)
                while True:
                    if self.isInterruptionRequested() or time.monotonic() >= deadline:
                        proc.kill()
                        proc.communicate()
                        data = b""
                        break
                    try:
                        data, _ = proc.communicate(timeout=0.04)
                        break
                    except subprocess.TimeoutExpired:
                        continue
                if proc.returncode == 0:
                    image = _preview_image(data, width, height, gif)
        except (OSError, subprocess.SubprocessError):
            pass
        if not self.isInterruptionRequested():
            self.decoded.emit(self._sec, image)


class _PreviewAudioWorker(QThread):
    extracted = Signal(object)

    def __init__(self, ffmpeg: str, source: Path) -> None:
        super().__init__()
        self._ffmpeg, self._source = ffmpeg, source

    def run(self) -> None:
        directory = None
        try:
            directory = tempfile.TemporaryDirectory(prefix="snapai_prev_", ignore_cleanup_errors=True)
            wav = Path(directory.name) / "preview.wav"
            with subprocess.Popen(
                [
                    self._ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(self._source), "-vn", "-ac", "2", "-ar", "44100", "-f", "wav", str(wav),
                ],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=_CREATE_NO_WINDOW,
            ) as proc:
                deadline = time.monotonic() + 6.0
                while proc.poll() is None:
                    if self.isInterruptionRequested() or time.monotonic() >= deadline:
                        proc.kill()
                        break
                    time.sleep(0.04)
                ok = proc.wait() == 0
            if ok and not self.isInterruptionRequested() and wav.stat().st_size > 44:
                self.extracted.emit(directory)
                return
        except OSError:
            pass
        if directory is not None:
            directory.cleanup()
        self.extracted.emit(None)


class _PlaybackSlider(QSlider):
    seek_committed = Signal(int)

    def _position_at(self, x: float) -> None:
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        style = self.style()
        groove = style.subControlRect(QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderGroove, self)
        handle = style.subControlRect(QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderHandle, self)
        span = max(1, groove.width() - handle.width())
        position = round(x - groove.left() - handle.width() / 2)
        self.setSliderPosition(
            QStyle.sliderValueFromPosition(self.minimum(), self.maximum(), position, span, option.upsideDown)
        )

    def mousePressEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        self.setSliderDown(True)
        self._position_at(event.position().x())
        event.accept()

    def mouseMoveEvent(self, event) -> None:
        if self.isSliderDown():
            self._position_at(event.position().x())
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.isSliderDown():
            self._position_at(event.position().x())
            self.setSliderDown(False)
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        old = self.value()
        super().keyPressEvent(event)
        if old != self.value():
            self.seek_committed.emit(self.value())

    def wheelEvent(self, event) -> None:
        event.ignore()


class RecordPreviewWindow(FloatingSurface):
    """
    QQ-style floating loop preview card for recorded MP4 (with synced system audio) and GIF,
    with expandable Apple QuickTime-style lightweight editing (trim, crop, speed, mute, MP4->GIF).
    """

    closed = Signal(object)

    def __init__(
        self,
        out_path: Path,
        duration_secs: float,
        anchor_rect: QRect,
        ffmpeg_exe: str | None = None,
        parent: QWidget | None = None,
        media_info: dict[str, Any] | None = None,
        *,
        hardware_encoder: str | None = None,
    ) -> None:
        super().__init__(parent)
        self._hardware_encoder = hardware_encoder
        self._orig_path = Path(out_path)
        self._out_path = Path(out_path)
        self._edit_seq = 0
        self._is_gif = self._out_path.suffix.lower() == ".gif"
        self._ffmpeg = ffmpeg_exe or find_ffmpeg()
        self._pinned = True
        self._drag_offset: QPoint | None = None
        self._playing = animations_enabled()
        self._muted = False
        self._scrubbing = False
        self._closed_flag = False
        self._did_entrance = False
        self._pending_replace_source = False
        self._resume_after_failed_edit = False

        # Lightweight editor state
        self._edit_mode = False
        self._edit_speed = 1.0
        self._edit_mute = False
        self._edit_busy = False
        self._closing_for_quit = False
        self._trim_start = 0.0  # ratio [0..1]
        self._trim_end = 1.0  # ratio [0..1]
        self._thumbs_loaded_for: Path | None = None
        self._thumb_worker: _ThumbStripWorker | None = None
        self._edit_worker: _EditMediaWorker | None = None
        self._pending_seek_timer = QTimer(self)
        self._pending_seek_timer.setSingleShot(True)
        self._pending_seek_timer.setInterval(55)
        self._pending_seek_sec: float | None = None
        self._seek_worker: _PreviewFrameWorker | None = None
        self._seek_target: float | None = None
        self._seek_cache: dict[float, QImage] = {}
        self._pending_seek_timer.timeout.connect(self._flush_pending_seek)

        # Media metadata
        self._info: dict[str, Any] = {}
        self._duration = 1.0
        self._has_audio = False
        self._play_fps = 30.0
        self._src_w = 640
        self._src_h = 360
        self._stage_w = 480
        self._stage_h = 270
        self._dec_w = 480
        self._dec_h = 270
        screen = QGuiApplication.screenAt(anchor_rect.center()) or QGuiApplication.primaryScreen()
        self._preview_screen_area = screen.availableGeometry().size() if screen else QSize(1280, 720)
        self._preview_dpr = screen.devicePixelRatio() if screen else 1.0
        self._compute_media_metrics(duration_secs, media_info)
        self._original_info = self._info

        # Streaming MP4 + MCI audio state
        self._playback_worker: _MP4PlaybackWorker | None = None
        self._next_frame: tuple[float, bytes] | None = None
        self._playback_frames: queue.Queue[tuple[float, bytes] | None] | None = None
        self._stream_eof = False
        self._clock_ready = False
        self._clock_at: float | None = None
        self._clock_sec = 0.0
        self._cur_sec = 0.0
        self._audio_tmp_dir: tempfile.TemporaryDirectory | None = None
        self._audio_worker: _PreviewAudioWorker | None = None
        self._mci_alias = f"snapai_prev_{uuid.uuid4().hex[:10]}"
        self._audio_ready = False

        # GIF QMovie state
        self._movie: QMovie | None = None
        self._gif_stream_preview = False

        self._apply_window_flags()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

        self._build_ui()
        self._position_near(anchor_rect)

        self._frame_timer = QTimer(self)
        self._frame_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._frame_timer.setInterval(15)
        self._frame_timer.timeout.connect(self._on_mp4_frame_tick)

        self._start_active_player()
        self._play_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Space), self)
        self._play_shortcut.setAutoRepeat(False)
        self._play_shortcut.activated.connect(self.toggle_play)

    def _compute_media_metrics(self, fallback_dur: float, media_info: dict[str, Any] | None) -> None:
        self._is_gif = self._out_path.suffix.lower() == ".gif"
        self._info = media_info or _probe_media_info(self._out_path, self._ffmpeg, fallback_dur)
        self._duration = max(0.1, float(self._info["duration"]))
        self._has_audio = bool(self._info["has_audio"] and not self._is_gif)
        self._play_fps = min(30.0, max(1.0, float(self._info["fps"])))
        mw = max(16, int(self._info["width"]))
        mh = max(16, int(self._info["height"]))
        self._src_w, self._src_h = mw, mh

        self._stage_w = max(300, min(744, self._preview_screen_area.width() - 84))
        height_limit = max(152, min(424, self._preview_screen_area.height() - 335))
        self._stage_h = max(152, min(height_limit, round(self._stage_w * mh / mw)))

    def _fit_stage_to_screen(self) -> None:
        self.layout().activate()
        panel_space = self._edit_panel.sizeHint().height() + self._edit_panel.parentWidget().layout().spacing()
        chrome = self.sizeHint().height() - self._stage.height() + panel_space
        available = self._preview_screen_area.height() - chrome - 26
        self._stage_h = min(self._stage_h, max(90, available))
        self._stage.setFixedSize(self._stage_w, self._stage_h)

        # Keep the decoded resolution bounded by the space actually available for video.
        dpr = min(1.5, self._preview_dpr)
        scale = min(self._stage_w * dpr / self._src_w, self._stage_h * dpr / self._src_h, 1.0)
        self._dec_w = max(16, int(round(self._src_w * scale)) & ~1)
        self._dec_h = max(16, int(round(self._src_h * scale)) & ~1)

    def _start_active_player(self) -> None:
        self._gif_stream_preview = False
        if self._is_gif:
            self._init_gif_player()
        else:
            self._init_mp4_player()
        self._sync_play_button()
        self._stage.set_paused(not self._playing)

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

    def _format_badge_text(self) -> str:
        try:
            size_bytes = self._out_path.stat().st_size
        except OSError:
            size_bytes = 0
        size_mb = size_bytes / (1024 * 1024)
        size_txt = f"{size_mb:.1f}MB" if size_mb >= 0.1 else f"{max(1, size_bytes // 1024)}KB"
        ext = "GIF" if self._is_gif else ("MP4 · 含声" if self._has_audio else "MP4")
        return f"{ext}  ·  {self._src_w} × {self._src_h}  ·  {size_txt}"

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 10, 12, 14)

        self._card = QFrame()
        self._card.setObjectName("PreviewCard")
        outer.addWidget(self._card)

        lay = QVBoxLayout(self._card)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # ── 1. Header bar (draggable) ─────────────────────────────────────
        self._header_bar = QFrame()
        self._header_bar.setObjectName("PrevHeader")
        hlay = QHBoxLayout(self._header_bar)
        hlay.setContentsMargins(18, 12, 14, 12)
        hlay.setSpacing(8)

        heading = QVBoxLayout()
        heading.setSpacing(2)
        title = QLabel("录屏预览")
        title.setObjectName("PrevTitle")
        heading.addWidget(title)

        self._badge = QLabel(self._format_badge_text())
        self._badge.setObjectName("PrevBadge")
        self._badge.setToolTip(self._out_path.name)
        heading.addWidget(self._badge)
        hlay.addLayout(heading, 1)

        self._btn_revert = QPushButton("还原原片")
        self._btn_revert.setObjectName("PrevHdrSubBtn")
        self._btn_revert.setToolTip("切回剪辑前的原始录制文件")
        self._btn_revert.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_revert.clicked.connect(self._revert_to_original)
        self._btn_revert.hide()
        hlay.addWidget(self._btn_revert)

        self._btn_edit = QPushButton("剪辑")
        self._btn_edit.setObjectName("PrevHdrBtn")
        self._btn_edit.setCheckable(True)
        self._btn_edit.setChecked(False)
        self._btn_edit.setIcon(_make_edit_icon("scissors", "#48484A", 13))
        self._btn_edit.setIconSize(QSize(13, 13))
        self._btn_edit.setToolTip("展开轻剪辑（掐头去尾 · 裁切 · 倍速 · 静音 · 转 GIF）")
        self._btn_edit.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_edit.clicked.connect(self._toggle_edit_mode)
        hlay.addWidget(self._btn_edit)

        self._btn_pin = QPushButton("置顶")
        self._btn_pin.setObjectName("PrevHdrBtn")
        self._btn_pin.setCheckable(True)
        self._btn_pin.setChecked(True)
        self._btn_pin.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_pin.clicked.connect(self._toggle_pin)
        hlay.addWidget(self._btn_pin)

        btn_close = QPushButton()
        btn_close.setIcon(close_button_icon())
        btn_close.setAccessibleName("关闭预览")
        btn_close.setObjectName("PrevCloseBtn")
        btn_close.setToolTip("关闭预览 (Esc)")
        btn_close.setFixedSize(32, 32)
        btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_close.clicked.connect(self.close)
        hlay.addWidget(btn_close)

        lay.addWidget(self._header_bar)

        # ── 2. Media Stage + Playback Controls + Expandable Edit Panel ────
        body = QFrame()
        body.setObjectName("PrevBody")
        blay = QVBoxLayout(body)
        blay.setContentsMargins(16, 12, 16, 12)
        blay.setSpacing(10)

        self._stage = _MediaStageWidget()
        self._stage.set_source_size(self._src_w, self._src_h)
        self._stage.setFixedSize(self._stage_w, self._stage_h)
        self._stage.clicked.connect(self.toggle_play)
        self._stage.context_menu_requested.connect(self._show_stage_menu)
        self._stage.crop_changed.connect(self._on_crop_changed)
        blay.addWidget(self._stage, 0, Qt.AlignmentFlag.AlignCenter)

        ctrl_row = QHBoxLayout()
        ctrl_row.setContentsMargins(2, 0, 2, 0)
        ctrl_row.setSpacing(8)

        self._btn_play = QPushButton()
        self._btn_play.setIconSize(QSize(19, 19))
        self._sync_play_button()
        self._btn_play.setObjectName("PlayCtrlBtn")
        self._btn_play.setFixedSize(38, 36)
        self._btn_play.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_play.clicked.connect(self.toggle_play)
        ctrl_row.addWidget(self._btn_play)

        self._slider = _PlaybackSlider(Qt.Orientation.Horizontal)
        self._slider.setMinimumHeight(32)
        self._slider.setSingleStep(5)
        self._slider.setPageStep(50)
        self._slider.setAccessibleName("播放进度")
        self._slider.setObjectName("PrevSlider")
        self._slider.setRange(0, 1000)
        self._slider.setValue(0)
        self._slider.setCursor(Qt.CursorShape.PointingHandCursor)
        self._slider.sliderPressed.connect(self._on_slider_pressed)
        self._slider.sliderMoved.connect(self._on_slider_moved)
        self._slider.sliderReleased.connect(self._on_slider_released)
        self._slider.seek_committed.connect(self._seek_from_slider)
        ctrl_row.addWidget(self._slider, 1)

        self._lbl_trim_info = QLabel("")
        self._lbl_trim_info.setObjectName("TrimInfoLabel")
        self._lbl_trim_info.hide()
        ctrl_row.addWidget(self._lbl_trim_info, 1)

        self._lbl_time = QLabel(f"00:00 / {self._fmt_mmss(self._duration)}")
        self._lbl_time.setObjectName("PrevTime")
        ctrl_row.addWidget(self._lbl_time)

        self._btn_mute = QPushButton()
        self._btn_mute.setIconSize(QSize(18, 18))
        self._sync_mute_button()
        self._btn_mute.setObjectName("PlayCtrlBtn")
        self._btn_mute.setFixedSize(38, 36)
        self._btn_mute.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_mute.clicked.connect(self.toggle_mute)
        self._btn_mute.setVisible(self._has_audio)
        ctrl_row.addWidget(self._btn_mute)

        blay.addLayout(ctrl_row)

        # Expandable Apple QuickTime-style Edit Panel (filmstrip trim + crop/speed/mute/GIF)
        self._edit_panel = QFrame()
        self._edit_panel.setObjectName("EditPanel")
        ep_lay = QVBoxLayout(self._edit_panel)
        ep_lay.setContentsMargins(12, 10, 12, 11)
        ep_lay.setSpacing(10)

        self._trim_bar = _TrimTimelineWidget()
        self._trim_bar.set_duration_hint(self._duration)
        self._trim_bar.range_changed.connect(self._on_trim_range_changed)
        self._trim_bar.range_drag_finished.connect(self._on_trim_drag_finished)
        self._trim_bar.scrub_started.connect(self._on_trim_scrub_started)
        self._trim_bar.scrub_moved.connect(self._on_trim_scrub_moved)
        self._trim_bar.scrub_finished.connect(self._on_trim_scrub_finished)
        ep_lay.addWidget(self._trim_bar)

        edit_controls = QHBoxLayout()
        edit_controls.setSpacing(8)
        tools_row = QHBoxLayout()
        tools_row.setSpacing(7)
        edit_controls.addLayout(tools_row, 1)
        export_row = QHBoxLayout()
        export_row.setSpacing(7)
        edit_controls.addLayout(export_row)
        if self._stage_w < 510:
            edit_controls.setDirection(QHBoxLayout.Direction.TopToBottom)
            export_row.addStretch(1)

        # Crop toggle pill + optional reset button
        self._btn_crop = QPushButton("裁切")
        self._btn_crop.setObjectName("EditTogglePill")
        self._btn_crop.setCheckable(True)
        self._btn_crop.setFixedHeight(28)
        self._btn_crop.setIcon(_make_edit_icon("crop", "#48484A", 14))
        self._btn_crop.setIconSize(QSize(14, 14))
        self._btn_crop.setToolTip("直接拖出裁切框，或拖动已有框的边缘")
        self._btn_crop.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_crop.toggled.connect(self._on_crop_toggled)
        tools_row.addWidget(self._btn_crop)

        self._btn_crop_reset = QPushButton("")
        self._btn_crop_reset.setObjectName("EditIconResetBtn")
        self._btn_crop_reset.setFixedSize(26, 26)
        self._btn_crop_reset.setIcon(_make_edit_icon("reset", "#6E6E73", 13))
        self._btn_crop_reset.setIconSize(QSize(13, 13))
        self._btn_crop_reset.setToolTip("还原完整画面")
        self._btn_crop_reset.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_crop_reset.clicked.connect(self._stage.reset_crop)
        self._btn_crop_reset.hide()
        tools_row.addWidget(self._btn_crop_reset)

        # Apple sliding segmented speed control: [ 0.5x | 1x | 1.5x | 2x ]
        self._speed_seg = AppleSegmentedControl(
            [
                ("0.5x", 0.5, "慢放 0.5 倍速"),
                ("1x", 1.0, "原速播放"),
                ("1.5x", 1.5, "加速 1.5 倍速"),
                ("2x", 2.0, "加速 2 倍速"),
            ],
            initial_index=1,
            height=28,
            font_size=11.0,
            h_padding=9,
        )
        self._speed_seg.setAccessibleName("剪辑播放速度")
        self._speed_seg.current_changed.connect(lambda _idx, val: self._set_edit_speed(float(val)))
        tools_row.addWidget(self._speed_seg)

        # Mute audio export toggle pill
        self._btn_edit_mute = QPushButton("静音")
        self._btn_edit_mute.setObjectName("EditTogglePill")
        self._btn_edit_mute.setCheckable(True)
        self._btn_edit_mute.setChecked(False)
        self._btn_edit_mute.setFixedHeight(28)
        self._btn_edit_mute.setIcon(_make_edit_icon("mute_off", "#48484A", 14))
        self._btn_edit_mute.setIconSize(QSize(14, 14))
        self._btn_edit_mute.setToolTip("导出时移除音轨（静音版）")
        self._btn_edit_mute.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_edit_mute.toggled.connect(self._on_edit_mute_toggled)
        self._btn_edit_mute.setVisible(self._has_audio)
        tools_row.addWidget(self._btn_edit_mute)

        tools_row.addStretch(1)

        self._btn_to_gif = QPushButton("转 GIF")
        self._btn_to_gif.setObjectName("EditSecBtn")
        self._btn_to_gif.setFixedHeight(28)
        self._btn_to_gif.setToolTip("将当前裁选片段另存导出为高清 GIF 动图")
        self._btn_to_gif.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_to_gif.clicked.connect(lambda: self._run_edit("gif", replace_source=False))
        self._btn_to_gif.setVisible(not self._is_gif)
        export_row.addWidget(self._btn_to_gif)

        self._btn_apply_edit = QPushButton("应用剪辑")
        self._btn_apply_edit.setObjectName("EditPrimaryBtn")
        self._btn_apply_edit.setFixedHeight(28)
        self._btn_apply_edit.setToolTip("保存剪辑并替换当前文件")
        self._btn_apply_edit.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_apply_edit.clicked.connect(lambda: self._run_edit("gif" if self._is_gif else "mp4", replace_source=True))
        export_row.addWidget(self._btn_apply_edit)

        ep_lay.addLayout(edit_controls)
        self._edit_panel.hide()
        blay.addWidget(self._edit_panel)

        lay.addWidget(body)

        # ── 3. Footer Action Bar (QQ-style quick actions) ─────────────────
        footer = QFrame()
        footer.setObjectName("PrevFooter")
        flay = QHBoxLayout(footer)
        flay.setContentsMargins(16, 10, 16, 12)
        flay.setSpacing(8)

        self._btn_delete = QPushButton("移到回收站")
        self._btn_delete.setObjectName("PrevDangerBtn")
        self._btn_delete.setToolTip("将当前文件移到系统回收站并关闭预览")
        self._btn_delete.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_delete.clicked.connect(self._delete_and_close)
        flay.addWidget(self._btn_delete)

        self._lbl_status = QLabel("已复制到剪贴板")
        self._lbl_status.setObjectName("PrevHint")
        self._lbl_status.setWordWrap(True)
        self._lbl_status.setMinimumWidth(80)
        flay.addWidget(self._lbl_status, 1)

        btn_dir = QPushButton("打开目录")
        btn_dir.setObjectName("PrevSecBtn")
        btn_dir.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_dir.clicked.connect(self._reveal_folder)
        flay.addWidget(btn_dir)

        self._btn_save_as = QPushButton("另存为")
        self._btn_save_as.setObjectName("PrevSecBtn")
        self._btn_save_as.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_save_as.clicked.connect(self._save_as)
        flay.addWidget(self._btn_save_as)

        self._btn_copy = QPushButton("复制文件")
        self._btn_copy.setObjectName("PrevPrimaryBtn")
        self._btn_copy.setToolTip("复制文件到剪贴板 (Ctrl+C)")
        self._btn_copy.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_copy.clicked.connect(self._copy_file)
        flay.addWidget(self._btn_copy)

        lay.addWidget(footer)

        self.setStyleSheet(
            """
            QFrame#PreviewCard {
                background-color: #FFFFFF;
                border: 1px solid rgba(15, 23, 42, 26);
                border-radius: 18px;
            }
            QFrame#PrevHeader {
                background: #FFFFFF;
                border-top-left-radius: 17px;
                border-top-right-radius: 17px;
                border-bottom: 1px solid rgba(15, 23, 42, 14);
            }
            QLabel#PrevTitle {
                color: #1D1D1F;
                font-family: "Microsoft YaHei UI", "Segoe UI";
                font-size: 18px;
                font-weight: 700;
            }
            QLabel#PrevBadge {
                color: #657081;
                font-family: "Microsoft YaHei UI";
                font-size: 11px;
                font-weight: 500;
            }
            QFrame#PrevBody { background: #FBFCFE; }
            QFrame#EditPanel {
                background: #F0F3F8;
                border: 1px solid rgba(15, 23, 42, 16);
                border-radius: 12px;
            }
            QPushButton#EditTogglePill {
                background: transparent;
                color: #48484A;
                border: none;
                border-radius: 8px;
                padding: 0px 9px;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
                font-weight: 500;
            }
            QPushButton#EditTogglePill:hover {
                background: rgba(15, 23, 42, 12);
                color: #1D1D1F;
            }
            QPushButton#EditTogglePill:checked {
                background: rgba(0, 122, 255, 22);
                color: #0066D6;
                font-weight: 600;
            }
            QPushButton#EditIconResetBtn {
                background: transparent;
                border: none;
                border-radius: 7px;
            }
            QPushButton#EditIconResetBtn:hover {
                background: rgba(15, 23, 42, 14);
            }
            QPushButton#EditSecBtn {
                background: #FFFFFF;
                color: #1D1D1F;
                border: 1px solid rgba(15, 23, 42, 26);
                border-radius: 14px;
                padding: 0px 12px;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
                font-weight: 500;
            }
            QPushButton#EditSecBtn:hover {
                background: #EEF2F7;
                border-color: rgba(15, 23, 42, 38);
            }
            QPushButton#EditSecBtn:pressed {
                background: #E2E7F0;
            }
            QPushButton#EditSecBtn:disabled {
                color: #AEAEB2;
                background: #F4F5F7;
            }
            QPushButton#EditPrimaryBtn {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #2277EC, stop:1 #1268E8);
                color: #FFFFFF;
                border: none;
                border-radius: 14px;
                padding: 0px 14px;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton#EditPrimaryBtn:hover {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #0B78F0, stop:1 #0066D6);
            }
            QPushButton#EditPrimaryBtn:pressed { background: #005BBF; }
            QPushButton#EditPrimaryBtn:disabled { background: #93C5FD; }
            QLabel#TrimInfoLabel {
                color: #48484A;
                font-family: "Consolas", "Microsoft YaHei UI";
                font-size: 11px;
            }
            QFrame#PrevFooter {
                background: #F8F8FA;
                border-bottom-left-radius: 17px;
                border-bottom-right-radius: 17px;
                border-top: 1px solid rgba(15, 23, 42, 14);
            }
            QLabel#PrevTime {
                color: #6E6E73;
                font-family: "Consolas", "Segoe UI";
                font-size: 11px;
            }
            QLabel#PrevHint {
                color: #8E8E93;
                font-family: "Microsoft YaHei UI";
                font-size: 11px;
            }
            QPushButton#PrevHdrBtn {
                background: transparent;
                color: #48484A;
                border: 1px solid transparent;
                border-radius: 8px;
                padding: 3px 9px;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
            }
            QPushButton#PrevHdrBtn:hover { background: rgba(15, 23, 42, 12); }
            QPushButton#PrevHdrBtn:checked {
                background: rgba(0, 122, 255, 18);
                color: #0066D6;
                border-color: rgba(0, 122, 255, 65);
                font-weight: 600;
            }
            QPushButton#PrevHdrSubBtn {
                background: transparent;
                color: #6E6E73;
                border: none;
                border-radius: 8px;
                padding: 3px 8px;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
            }
            QPushButton#PrevHdrSubBtn:hover {
                background: rgba(15, 23, 42, 10);
                color: #1D1D1F;
            }
            QPushButton#PrevCloseBtn {
                background: transparent;
                color: #8E8E93;
                border: none;
                border-radius: 8px;
                font-size: 12px;
            }
            QPushButton#PrevCloseBtn:hover {
                background: rgba(255, 59, 48, 18);
                color: #FF3B30;
            }
            QPushButton#PlayCtrlBtn {
                background: #F2F2F7;
                color: #1D1D1F;
                border: 1px solid rgba(15, 23, 42, 14);
                border-radius: 8px;
                font-size: 12px;
            }
            QPushButton#PlayCtrlBtn:hover { background: #E5E5EA; }
            QSlider#PrevSlider::groove:horizontal {
                height: 4px;
                background: rgba(118, 118, 128, 36);
                border-radius: 2px;
            }
            QSlider#PrevSlider::sub-page:horizontal {
                background: #007AFF;
                border-radius: 2px;
            }
            QSlider#PrevSlider::handle:horizontal {
                width: 13px;
                height: 13px;
                margin: -4.5px 0;
                background: #FFFFFF;
                border: 1.5px solid #007AFF;
                border-radius: 6.5px;
            }
            QPushButton#PrevPrimaryBtn {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #2277EC, stop:1 #1268E8);
                color: #FFFFFF;
                border: none;
                border-radius: 9px;
                padding: 5px 14px;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton#PrevPrimaryBtn:hover {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #0B78F0, stop:1 #0066D6);
            }
            QPushButton#PrevPrimaryBtn:pressed { background: #005BBF; }
            QPushButton#PrevSecBtn {
                background: #FFFFFF;
                color: #3A3A3C;
                border: 1px solid rgba(15, 23, 42, 24);
                border-radius: 9px;
                padding: 5px 11px;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
            }
            QPushButton#PrevSecBtn:hover {
                background: #F2F2F7;
                color: #1D1D1F;
            }
            QPushButton#PrevSecBtn:pressed {
                background: #E5E5EA;
            }
            QPushButton#PrevDangerBtn {
                background: transparent;
                color: #8E8E93;
                border: 1px solid transparent;
                border-radius: 9px;
                padding: 5px 9px;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
            }
            QPushButton#PrevDangerBtn:hover {
                background: rgba(255, 59, 48, 16);
                color: #DC2626;
                border-color: rgba(255, 59, 48, 55);
            }
            """
        )
        self._fit_stage_to_screen()
        self.adjustSize()

    @staticmethod
    def _fmt_mmss(secs: float) -> str:
        t = max(0, int(round(secs)))
        return f"{t // 60:02d}:{t % 60:02d}"

    @staticmethod
    def _fmt_precise(secs: float) -> str:
        s = max(0.0, float(secs))
        m = int(s // 60)
        rem = s - m * 60
        return f"{m:02d}:{rem:04.1f}"

    def _position_near(self, anchor: QRect) -> None:
        screen = QGuiApplication.screenAt(anchor.center()) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()
        w, h = self.width(), self.height()
        x = anchor.center().x() - w // 2
        y = anchor.center().y() - h // 2
        x = max(avail.left() + 12, min(x, avail.right() - w - 12))
        y = max(avail.top() + 12, min(y, avail.bottom() - h - 12))
        self.move(x, y)

    # ── Lightweight Editing Controls ─────────────────────────────────────

    def _trim_start_sec(self) -> float:
        return max(0.0, min(self._duration, self._trim_start * self._duration))

    def _trim_end_sec(self) -> float:
        return max(self._trim_start_sec() + 0.08, min(self._duration, self._trim_end * self._duration))

    def _update_trim_info_label(self) -> None:
        s = self._trim_start_sec()
        e = self._trim_end_sec()
        span = max(0.1, e - s)
        out_dur = span / self._edit_speed
        if abs(self._edit_speed - 1.0) > 0.01:
            txt = f"截取 {self._fmt_precise(s)} – {self._fmt_precise(e)}  ({span:.1f}s → {out_dur:.1f}s)"
        else:
            txt = f"截取 {self._fmt_precise(s)} – {self._fmt_precise(e)}  (共 {span:.1f}s)"
        self._lbl_trim_info.setText(txt)

    def _sync_preview_audio_volume(self) -> None:
        if not self._audio_ready:
            return
        silent = self._muted or (self._edit_mode and (self._edit_mute or abs(self._edit_speed - 1.0) > 0.01))
        _mci(f"setaudio {self._mci_alias} volume to {0 if silent else 1000}")

    def _clamp_inside_screen(self) -> None:
        screen = QGuiApplication.screenAt(self.frameGeometry().center()) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()
        x = max(avail.left() + 8, min(self.x(), avail.right() - self.width() - 8))
        y = max(avail.top() + 8, min(self.y(), avail.bottom() - self.height() - 8))
        if x != self.x() or y != self.y():
            self.move(x, y)

    def _toggle_edit_mode(self, checked: bool) -> None:
        self._pause_preview_clock()
        self._edit_mode = bool(checked)
        self._stage.set_crop_preview(self._edit_mode)
        self._btn_edit.setChecked(self._edit_mode)
        self._btn_edit.setText("收起剪辑" if self._edit_mode else "剪辑")
        self._btn_edit.setIcon(_make_edit_icon("scissors", "#0066D6" if self._edit_mode else "#48484A", 13))
        self._slider.setVisible(not self._edit_mode)
        self._lbl_trim_info.setVisible(self._edit_mode)

        if self._edit_mode:
            self._trim_bar.set_playhead(self._slider_ratio(self._slider.value()))
            self._update_trim_info_label()
            self._ensure_thumbs_loaded()
        else:
            if self._btn_crop.isChecked():
                self._btn_crop.setChecked(False)
            self._stage.set_crop_mode(False)

        if self._is_gif and self._movie is not None:
            self._movie.setSpeed(int(round((self._edit_speed if self._edit_mode else 1.0) * 100)))
        self._resume_preview_clock()
        self._sync_preview_audio_volume()

        set_panel_expanded(self._edit_panel, self._edit_mode)
        self.adjustSize()
        self._clamp_inside_screen()

    def _ensure_thumbs_loaded(self) -> None:
        if not self._ffmpeg or self._thumbs_loaded_for == self._out_path:
            return
        if self._thumb_worker is not None:
            return
        worker = _ThumbStripWorker(self._ffmpeg, self._out_path, self._duration, count=10, parent=self)
        worker.thumbs_ready.connect(self._on_thumbs_ready)
        self._thumb_worker = worker
        background_tasks().start(worker)

    def _on_thumbs_ready(self, imgs: list) -> None:
        if self.sender() is not self._thumb_worker:
            return
        self._thumb_worker = None
        if self._closed_flag:
            return
        if imgs:
            self._thumbs_loaded_for = self._out_path
            self._trim_bar.set_thumbs(imgs)

    def _on_trim_range_changed(self, start_r: float, end_r: float) -> None:
        self._trim_start = start_r
        self._trim_end = end_r
        self._update_trim_info_label()

    def _on_trim_scrub_started(self) -> None:
        self._scrubbing = True
        if self._is_gif and self._movie is not None:
            self._movie.setPaused(True)
        else:
            self._pause_preview_clock()
            self._frame_timer.stop()

    def _on_trim_scrub_moved(self, ratio: float) -> None:
        target = ratio * self._duration
        if self._is_gif and self._movie is not None:
            total = max(1, self._movie.frameCount())
            self._set_playback_label(f"第 {round(ratio * (total - 1)) + 1} / {total} 帧")
        else:
            self._set_playback_label(f"{self._fmt_mmss(target)} / {self._fmt_mmss(self._duration)}")
        if self._movie is not None:
            self._pending_seek_sec = target
            if not self._pending_seek_timer.isActive():
                self._pending_seek_timer.start()
        else:
            self._queue_preview_seek(target)

    def _set_playback_label(self, text: str) -> None:
        if self._lbl_time.text() != text:
            self._lbl_time.setText(text)

    def _flush_pending_seek(self) -> None:
        if self._pending_seek_sec is None or self._closed_flag:
            return
        if self._movie is not None:
            sec, self._pending_seek_sec = self._pending_seek_sec, None
            if self._movie is not None and self._scrubbing:
                frame = round((sec / self._duration) * max(0, self._movie.frameCount() - 1))
                if frame != self._movie.currentFrameNumber():
                    self._movie.jumpToFrame(frame)
            return
        if not self._ffmpeg or self._seek_worker is not None:
            return
        sec, self._pending_seek_sec = self._pending_seek_sec, None
        cached = self._seek_cache.get(sec)
        if cached is not None:
            self._show_seek_frame(sec, cached)
            return
        worker = _PreviewFrameWorker(self._ffmpeg, self._out_path, sec, self._dec_w, self._dec_h)
        worker.decoded.connect(self._on_preview_frame)
        self._seek_worker = worker
        background_tasks().start(worker, QThread.Priority.LowPriority)

    def _show_seek_frame(self, sec: float, image: QImage) -> None:
        self._cur_sec = sec
        self._stage.set_frame(image)

    def _queue_preview_seek(self, seconds: float, *, immediate: bool = False) -> None:
        final_frame = max(0.0, self._duration - 1.0 / max(1.0, float(self._info.get("fps", 30.0))))
        sec = min(max(0.0, seconds), final_frame)
        rate = max(1.0, float(self._info.get("fps", 30.0)))
        self._seek_target = self._pending_seek_sec = round(sec * rate) / rate
        if immediate:
            self._flush_pending_seek()
        elif not self._pending_seek_timer.isActive():
            self._pending_seek_timer.start()

    def _on_preview_frame(self, sec: float, image: QImage) -> None:
        if self.sender() is not self._seek_worker:
            return
        self._seek_worker = None
        if self._closed_flag:
            return
        if not image.isNull():
            if len(self._seek_cache) >= 12:
                del self._seek_cache[next(iter(self._seek_cache))]
            self._seek_cache[sec] = image
            if self._scrubbing or (not self._playing and sec == self._seek_target):
                self._show_seek_frame(sec, image)
        elif not self._scrubbing and sec == self._seek_target:
            self._lbl_status.setText("该位置的画面读取失败，可拖到附近再试")
        self._flush_pending_seek()

    def _on_trim_scrub_finished(self, ratio: float) -> None:
        self._pending_seek_timer.stop()
        self._pending_seek_sec = None
        self._scrubbing = False
        if self._is_gif and self._movie is not None:
            total = max(1, self._movie.frameCount())
            idx = max(0, min(total - 1, int(round(ratio * (total - 1)))))
            if idx != self._movie.currentFrameNumber():
                self._movie.jumpToFrame(idx)
            self._slider.setValue(idx)
            self._set_playback_label(f"第 {idx + 1} / {total} 帧")
            self._movie.setPaused(not self._playing)
        else:
            target = ratio * self._duration
            self._set_playback_label(f"{self._fmt_mmss(target)} / {self._fmt_mmss(self._duration)}")
            self._slider.setValue(round(ratio * self._slider.maximum()))
            if self._edit_mode:
                self._trim_bar.set_playhead(ratio)
            if self._playing:
                self._start_mp4_stream(target)
            else:
                self._stop_mp4_stream()
                self._queue_preview_seek(target, immediate=True)

    def _on_trim_drag_finished(self, start_r: float, end_r: float, which: str) -> None:
        self._trim_start = start_r
        self._trim_end = end_r
        self._update_trim_info_label()
        # Resume looping cleanly from trim start (or show exact end frame if paused)
        resume_r = start_r if self._playing else (end_r if which == "right" else start_r)
        self._trim_bar.set_playhead(resume_r)
        self._on_trim_scrub_finished(resume_r)

    def _on_crop_toggled(self, checked: bool) -> None:
        self._btn_crop.setIcon(_make_edit_icon("crop", "#0066D6" if checked else "#48484A", 14))
        if checked and self._playing:
            self.toggle_play()
        self._stage.set_crop_mode(checked)

    def _on_crop_changed(self, _rect: QRectF) -> None:
        has_crop = self._stage.has_active_crop()
        self._btn_crop_reset.setVisible(has_crop)

    def _set_edit_speed(self, spd: float) -> None:
        self._pause_preview_clock()
        self._edit_speed = spd
        if self._speed_seg.current_value != spd:
            self._speed_seg.set_current_value(spd, animate=True)
        self._update_trim_info_label()
        if self._is_gif and self._movie is not None:
            self._movie.setSpeed(int(round(spd * 100)))
        self._resume_preview_clock()
        self._sync_preview_audio_volume()

    def _on_edit_mute_toggled(self, checked: bool) -> None:
        self._edit_mute = bool(checked)
        self._btn_edit_mute.setIcon(
            _make_edit_icon("mute_on" if checked else "mute_off", "#0066D6" if checked else "#48484A", 14)
        )
        self._sync_preview_audio_volume()

    def _set_edit_busy(self, busy: bool, msg: str = "") -> None:
        self._edit_busy = busy
        for w in (
            self._btn_apply_edit,
            self._btn_to_gif,
            self._btn_edit,
            self._btn_play,
            self._slider,
            self._trim_bar,
            self._btn_crop,
            self._btn_crop_reset,
            self._btn_edit_mute,
            self._btn_revert,
            self._btn_copy,
            self._btn_save_as,
            self._btn_delete,
            self._speed_seg,
        ):
            w.setEnabled(not busy)
        if msg:
            self._lbl_status.setText(msg)

    def _run_edit(self, target_fmt: str, replace_source: bool = False) -> None:
        if self._edit_busy or not self._ffmpeg:
            return
        crop_px = self._stage.crop_pixels()
        s_sec = self._trim_start_sec()
        e_sec = self._trim_end_sec()
        is_trimmed = s_sec > 0.02 or e_sec < self._duration - 0.02
        speed_changed = abs(self._edit_speed - 1.0) > 0.01
        mute_changed = bool(self._has_audio and self._edit_mute and target_fmt == "mp4")
        fmt_changed = (target_fmt == "gif") != self._is_gif

        if not (is_trimmed or crop_px is not None or speed_changed or mute_changed or fmt_changed):
            self._lbl_status.setText("还没有调整裁剪、画面、倍速或静音选项")
            return

        ext = "gif" if target_fmt == "gif" else "mp4"
        self._pending_replace_source = replace_source
        self._resume_after_failed_edit = self._playing
        self._edit_seq += 1
        suffix = "_clip" if target_fmt == "gif" and not self._is_gif else "_edit"
        base_path = self._out_path if replace_source else self._orig_path
        out_path = base_path.with_name(f"{base_path.stem}{suffix}{self._edit_seq}.{ext}")
        while out_path.exists():
            self._edit_seq += 1
            out_path = base_path.with_name(f"{base_path.stem}{suffix}{self._edit_seq}.{ext}")

        if self._playing:
            self.toggle_play()
        self._set_edit_busy(True, "正在导出 GIF…" if target_fmt == "gif" else "正在处理剪辑…")
        if replace_source:
            self._release_media()

        worker = _EditMediaWorker(
            ffmpeg_exe=self._ffmpeg,
            src_path=self._out_path,
            out_path=out_path,
            target_fmt=target_fmt,
            duration_secs=self._duration,
            start_sec=s_sec,
            end_sec=e_sec,
            crop_px=crop_px,
            speed=self._edit_speed,
            has_audio=self._has_audio,
            mute_audio=self._edit_mute,
            src_fps=float(self._info.get("fps", 30.0)),
            replace_source=replace_source,
            hardware_encoder=self._hardware_encoder,
        )
        worker.finished_ok.connect(self._on_edit_finished)
        worker.failed.connect(self._on_edit_failed)
        self._edit_worker = worker
        background_tasks().start(worker)

    def _on_edit_finished(self, new_path_str: str, expected_dur: float, replaced: bool, info: dict) -> None:
        self._edit_worker = None
        replace_source, self._pending_replace_source = self._pending_replace_source, False
        if self._closed_flag:
            return

        self._set_edit_busy(False)
        final_path = Path(new_path_str)
        self._load_media(final_path, expected_dur, auto_copy=True, media_info=info)
        if replaced:
            status = "剪辑已应用，旧内容已替换"
        elif replace_source:
            status = "源文件被占用或已变动，剪辑已另存"
        else:
            status = "已导出 GIF" if final_path.suffix.lower() == ".gif" else "剪辑完成"
        self._lbl_status.setText(f"✓ {status}，可直接 Ctrl+V 发送")

    def _on_edit_failed(self, err: str) -> None:
        self._edit_worker = None
        replace_source, self._pending_replace_source = self._pending_replace_source, False
        if self._closed_flag:
            return
        self._set_edit_busy(False, err)
        if replace_source:
            self._playing = self._resume_after_failed_edit
            self._start_active_player()

    def _revert_to_original(self) -> None:
        if self._edit_busy or not self._orig_path.exists():
            return
        self._load_media(self._orig_path, self._duration, auto_copy=True, media_info=self._original_info)
        self._lbl_status.setText("已还原原片，可直接 Ctrl+V 发送")

    def _load_media(
        self, new_path: Path, fallback_dur: float, auto_copy: bool = False,
        media_info: dict[str, Any] | None = None,
    ) -> None:
        center = self.frameGeometry().center()
        self._release_media()
        self._out_path = Path(new_path)
        self._compute_media_metrics(fallback_dur, media_info)
        if self._out_path == self._orig_path:
            self._original_info = self._info

        # Reset editor knobs cleanly for the newly loaded media
        self._trim_start = 0.0
        self._trim_end = 1.0
        self._edit_speed = 1.0
        self._edit_mute = False
        self._muted = False
        self._thumbs_loaded_for = None
        self._trim_bar.set_thumbs([])
        self._trim_bar.set_duration_hint(self._duration)
        self._trim_bar.reset_range()

        self._btn_crop.setChecked(False)
        self._stage.set_crop_mode(False)
        self._stage.set_source_size(self._src_w, self._src_h)
        self._stage.set_frame(QImage())
        self._stage.reset_crop()
        self._stage.setFixedSize(self._stage_w, self._stage_h)

        self._speed_seg.set_current_value(1.0, animate=False, emit=False)
        self._btn_edit_mute.blockSignals(True)
        self._btn_edit_mute.setChecked(False)
        self._btn_edit_mute.setIcon(_make_edit_icon("mute_off", "#48484A", 14))
        self._btn_edit_mute.blockSignals(False)
        self._btn_edit_mute.setVisible(self._has_audio)
        self._btn_to_gif.setVisible(not self._is_gif)
        self._btn_mute.setVisible(self._has_audio)
        self._sync_mute_button()
        self._btn_revert.setVisible(self._out_path != self._orig_path and self._orig_path.exists())
        self._badge.setText(self._format_badge_text())
        self._badge.setToolTip(self._out_path.name)
        self._lbl_time.setText(f"00:00 / {self._fmt_mmss(self._duration)}")
        self._slider.setRange(0, 1000)
        self._slider.setValue(0)

        if self._edit_mode:
            self._btn_edit.setChecked(False)
            self._toggle_edit_mode(False)

        self._fit_stage_to_screen()
        self._playing = animations_enabled()
        self._start_active_player()

        if auto_copy and self._out_path.exists():
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(str(self._out_path))])
            QApplication.clipboard().setMimeData(mime)

        self.adjustSize()
        self._position_near(QRect(center.x() - 1, center.y() - 1, 2, 2))

    # ── GIF Player (Qt QMovie) ───────────────────────────────────────────

    def _init_gif_player(self) -> None:
        mv = QMovie(str(self._out_path), parent=self)
        mv.setScaledSize(QSize(self._dec_w, self._dec_h))
        total = mv.frameCount()
        small_cache = 0 < total * self._dec_w * self._dec_h * 4 <= 64 * 1024 * 1024
        if not small_cache and self._ffmpeg:
            mv.deleteLater()
            self._gif_stream_preview = True
            self._slider.setRange(0, 1000)
            if self._playing:
                self._start_mp4_stream(0.0)
            else:
                self._queue_preview_seek(0.0, immediate=True)
            return
        if small_cache:
            mv.setCacheMode(QMovie.CacheMode.CacheAll)
        mv.frameChanged.connect(self._on_gif_frame)
        self._movie = mv
        if total > 1:
            self._slider.setRange(0, total - 1)
        if self._playing:
            mv.start()
        else:
            mv.jumpToFrame(0)

    def _on_gif_frame(self, frame_idx: int) -> None:
        if self._movie is None:
            return
        total = max(1, self._movie.frameCount())
        if self._edit_mode and not self._scrubbing and total > 1:
            start_f = max(0, min(total - 1, int(round(self._trim_start * (total - 1)))))
            end_f = max(start_f, min(total - 1, int(round(self._trim_end * (total - 1)))))
            if frame_idx > end_f or frame_idx < start_f:
                self._movie.jumpToFrame(start_f)
                return

        img = self._movie.currentImage()
        if not img.isNull():
            self._stage.set_frame(img)
        if not self._scrubbing and total > 1:
            self._slider.blockSignals(True)
            self._slider.setValue(max(0, min(total - 1, frame_idx)))
            self._slider.blockSignals(False)
            if self._edit_mode:
                self._trim_bar.set_playhead(frame_idx / float(max(1, total - 1)))
        self._set_playback_label(f"第 {frame_idx + 1} / {total} 帧")

    # ── MP4 Player (FFmpeg rawvideo stream + WinMM MCI audio) ────────────

    def _init_mp4_player(self) -> None:
        if self._has_audio and self._ffmpeg:
            self._extract_preview_audio()
        if self._playing:
            self._start_mp4_stream(0.0)
        elif self._ffmpeg and self._out_path.exists():
            self._queue_preview_seek(0.0, immediate=True)
        else:
            self._show_preview_error()

    def _extract_preview_audio(self) -> None:
        worker = _PreviewAudioWorker(self._ffmpeg, self._out_path)
        worker.extracted.connect(self._on_preview_audio)
        self._audio_worker = worker
        background_tasks().start(worker)

    def _on_preview_audio(self, directory: tempfile.TemporaryDirectory | None) -> None:
        if self.sender() is not self._audio_worker:
            return
        self._audio_worker = None
        if directory is None or self._closed_flag:
            return
        wav = Path(directory.name) / "preview.wav"
        if _mci(f'open "{wav}" type waveaudio alias {self._mci_alias}') != 0:
            return
        _mci(f"set {self._mci_alias} time format milliseconds")
        self._audio_tmp_dir = directory
        self._audio_ready = True
        self._sync_preview_audio_volume()
        if self._clock_at is not None:
            self._start_preview_audio(self._playback_time())

    def _preview_speed(self) -> float:
        return self._edit_speed if self._edit_mode else 1.0

    def _playback_time(self) -> float:
        if self._clock_at is None:
            return self._clock_sec
        return self._clock_sec + (time.monotonic() - self._clock_at) * self._preview_speed()

    def _start_preview_audio(self, seconds: float) -> None:
        if self._audio_ready and abs(self._preview_speed() - 1.0) < 0.01:
            _mci(f"play {self._mci_alias} from {round(seconds * 1000)}")

    def _pause_preview_clock(self) -> None:
        if self._clock_at is not None:
            self._clock_sec = self._playback_time()
            self._clock_at = None
            if self._audio_ready:
                _mci(f"pause {self._mci_alias}")

    def _resume_preview_clock(self) -> None:
        if self._clock_ready and self._clock_at is None and self._playing and not self._scrubbing:
            self._clock_at = time.monotonic()
            self._start_preview_audio(self._clock_sec)

    def _stop_mp4_stream(self) -> None:
        self._frame_timer.stop()
        self._pause_preview_clock()
        worker, self._playback_worker = self._playback_worker, None
        if worker is not None:
            worker.cancel()
        self._next_frame = None
        self._playback_frames = None
        self._stream_eof = False
        self._clock_ready = False

    def _start_mp4_stream(self, start_sec: float) -> None:
        self._stop_mp4_stream()
        if not self._ffmpeg or not self._out_path.exists():
            self._show_preview_error()
            return
        frame_span = 1.0 / max(1.0, float(self._info.get("fps", 30.0)))
        start = max(0.0, min(start_sec, self._duration - frame_span))
        self._clock_sec = start
        width, height = self._dec_w, self._dec_h
        command = _preview_decode_command(self._ffmpeg, self._out_path, start, width, height, self._play_fps)
        channels = 4 if self._gif_stream_preview else 3
        worker = _MP4PlaybackWorker(command, start, self._play_fps, width * height * channels)
        worker.finished.connect(self._on_playback_worker_finished)
        self._playback_worker = worker
        self._playback_frames = worker.frames
        background_tasks().start(worker)
        self._frame_timer.start()

    def _on_playback_worker_finished(self) -> None:
        if self.sender() is self._playback_worker:
            self._playback_worker = None

    def _on_mp4_frame_tick(self) -> None:
        if not self._playing or self._scrubbing:
            return
        frames = self._playback_frames
        target = self._playback_time()
        end = self._trim_end_sec() if self._edit_mode else self._duration
        if self._clock_at is not None and target >= end:
            self._start_mp4_stream(self._trim_start_sec() if self._edit_mode else 0.0)
            return

        newest = None
        if frames is not None:
            for _ in range(frames.maxsize + 1):
                if self._next_frame is None:
                    try:
                        self._next_frame = frames.get_nowait()
                    except queue.Empty:
                        break
                    if self._next_frame is None:
                        self._stream_eof = True
                        break
                if self._next_frame[0] > target + 0.008:
                    break
                newest, self._next_frame = self._next_frame, None

        if newest is None:
            if self._stream_eof and self._clock_at is None:
                self._show_preview_error()
            return
        ts, data = newest
        if self._clock_at is None:
            self._clock_sec = ts
            self._clock_ready = True
            self._resume_preview_clock()
        elif target - ts > 0.85 and not self._stream_eof:
            # Skip the lagging decode backlog after a sustained UI stall.
            self._start_mp4_stream(target)
            return
        self._cur_sec = min(self._duration, ts)
        width, height = self._dec_w, self._dec_h
        frame = _preview_image(data, width, height, self._gif_stream_preview)
        self._stage.set_frame(frame)
        ratio = min(1.0, max(0.0, self._cur_sec / max(0.1, self._duration)))
        self._slider.blockSignals(True)
        self._slider.setValue(int(round(ratio * 1000)))
        self._slider.blockSignals(False)
        if self._edit_mode:
            self._trim_bar.set_playhead(ratio)
        self._set_playback_label(f"{self._fmt_mmss(self._cur_sec)} / {self._fmt_mmss(self._duration)}")

    # ── Playback Controls ────────────────────────────────────────────────

    def _sync_play_button(self) -> None:
        label = "暂停" if self._playing else "播放"
        self._btn_play.setAccessibleName(label)
        self._btn_play.setToolTip(f"{label}（空格）")
        self._btn_play.setIcon(_make_edit_icon("pause" if self._playing else "play", size=19))

    def _sync_mute_button(self) -> None:
        label = "取消静音" if self._muted else "静音预览"
        self._btn_mute.setAccessibleName(label)
        self._btn_mute.setToolTip(label)
        self._btn_mute.setIcon(_make_edit_icon("mute_on" if self._muted else "mute_off", size=18))

    def toggle_play(self) -> None:
        if self._edit_busy:
            return
        self._playing = not self._playing
        self._sync_play_button()
        self._stage.set_paused(not self._playing)
        if self._movie is not None:
            if self._playing and self._movie.state() == QMovie.MovieState.NotRunning:
                self._movie.start()
            else:
                self._movie.setPaused(not self._playing)
        else:
            if self._playing:
                target = self._seek_target if self._seek_target is not None else self._cur_sec
                if self._edit_mode and (
                    target < self._trim_start_sec() or target >= self._trim_end_sec() - 0.05
                ):
                    self._start_mp4_stream(self._trim_start_sec())
                elif self._playback_frames is None:
                    self._start_mp4_stream(target)
                else:
                    self._frame_timer.start()
                    self._resume_preview_clock()
                self._seek_target = None
            else:
                self._pause_preview_clock()
                self._frame_timer.stop()

    def toggle_mute(self) -> None:
        if not self._has_audio:
            return
        self._muted = not self._muted
        self._sync_mute_button()
        self._sync_preview_audio_volume()

    def _slider_ratio(self, value: int) -> float:
        return value / max(1, self._slider.maximum())

    def _on_slider_pressed(self) -> None:
        self._on_trim_scrub_started()

    def _on_slider_moved(self, value: int) -> None:
        self._on_trim_scrub_moved(self._slider_ratio(value))

    def _on_slider_released(self) -> None:
        self._on_trim_scrub_finished(self._slider_ratio(self._slider.value()))

    def _seek_from_slider(self, value: int) -> None:
        self._on_slider_pressed()
        self._on_trim_scrub_finished(self._slider_ratio(value))

    def _show_preview_error(self) -> None:
        self._stop_mp4_stream()
        self._frame_timer.stop()
        self._playing = False
        self._stage.set_paused(True)
        self._sync_play_button()
        if self._audio_ready:
            _mci(f"pause {self._mci_alias}")
        self._lbl_status.setText("预览载入失败，可右键用系统播放器打开")

    # ── Actions & Chrome ─────────────────────────────────────────────────

    def _toggle_pin(self, checked: bool) -> None:
        self._pinned = checked
        pos = self.pos()
        self._apply_window_flags()
        self.move(pos)
        self.show()
        self.raise_()
        self.activateWindow()

    def _copy_file(self) -> None:
        if not self._out_path.exists():
            return
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(self._out_path))])
        QApplication.clipboard().setMimeData(mime)
        self._lbl_status.setText("已复制文件，可直接粘贴")

    def _save_as(self) -> None:
        if self._edit_busy or not self._out_path.exists():
            return
        filt = "GIF 动图 (*.gif)" if self._is_gif else "MP4 视频 (*.mp4)"
        dest, _ = QFileDialog.getSaveFileName(self, "另存为", str(self._out_path), filt)
        if not dest:
            return
        source, target = self._out_path, Path(dest)
        if source == target:
            self._lbl_status.setText("文件已在所选位置")
            return

        def _save() -> None:
            if source.resolve() == target.resolve():
                return
            staging = _staging_path(target)
            try:
                shutil.copy2(source, staging)
                os.replace(staging, target)
            finally:
                _remove_staging_file(staging)

        self._set_edit_busy(True, "正在另存…")
        worker = _OperationWorker(_save)
        worker.completed.connect(self._on_save_as_finished)
        background_tasks().start(worker)

    def _on_save_as_finished(self, error: str) -> None:
        if self._closed_flag:
            return
        self._set_edit_busy(False, f"另存失败 · {error}" if error else "已另存文件")

    def _reveal_folder(self) -> None:
        try:
            subprocess.Popen(["explorer.exe", f"/select,{self._out_path}"], creationflags=_CREATE_NO_WINDOW)
        except Exception:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._out_path.parent)))

    def _open_external(self) -> None:
        if self._playing:
            self.toggle_play()
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._out_path)))

    def _delete_and_close(self) -> None:
        if self._edit_busy:
            return
        was_playing = self._playing
        source = self._out_path
        self._release_media()
        self._set_edit_busy(True, "正在移到回收站…")

        def _move_to_trash() -> None:
            # The decoder may still be releasing its input handle.
            file = QFile(str(source))
            for _ in range(4):
                if not source.exists() or file.moveToTrash():
                    return
                time.sleep(0.1)
            raise OSError(file.errorString())

        worker = _OperationWorker(_move_to_trash)
        worker.completed.connect(self._on_trash_finished)
        self._trash_was_playing = was_playing
        background_tasks().start(worker)

    def _on_trash_finished(self, error: str) -> None:
        if self._closed_flag:
            return
        self._set_edit_busy(False)
        if not error:
            self.close()
            return
        self._lbl_status.setText(f"移到回收站失败 · {error}")
        self._playing = self._trash_was_playing
        self._start_active_player()

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        if not self._did_entrance:
            self._did_entrance = True
            animate_window_pop_in(self, dy=0, duration=145, start_opacity=0.7)

    def _show_stage_menu(self, gpos: QPoint) -> None:
        if self._edit_busy:
            return
        menu = QMenu(self)
        menu.setStyleSheet(APPLE_MENU_QSS)
        act_pp = QAction("暂停 (空格)" if self._playing else "继续播放 (空格)", menu)
        act_pp.triggered.connect(self.toggle_play)
        menu.addAction(act_pp)
        act_ed = QAction("退出剪辑模式" if self._edit_mode else "展开轻剪辑", menu)
        act_ed.triggered.connect(lambda: (self._btn_edit.setChecked(not self._edit_mode), self._toggle_edit_mode(not self._edit_mode)))
        menu.addAction(act_ed)
        act_ext = QAction("用系统默认播放器打开", menu)
        act_ext.triggered.connect(self._open_external)
        menu.addAction(act_ext)
        act_cp = QAction("复制文件 (Ctrl+C)", menu)
        act_cp.triggered.connect(self._copy_file)
        menu.addAction(act_cp)
        act_dir = QAction("打开所在目录", menu)
        act_dir.triggered.connect(self._reveal_folder)
        menu.addAction(act_dir)
        menu.exec(gpos)

    def _release_media(self) -> None:
        if self._thumb_worker is not None:
            self._thumb_worker.requestInterruption()
            self._thumb_worker = None
        self._pending_seek_timer.stop()
        self._pending_seek_sec = None
        if self._seek_worker is not None:
            self._seek_worker.requestInterruption()
            self._seek_worker = None
        self._seek_target = None
        self._seek_cache.clear()
        self._scrubbing = False
        self._frame_timer.stop()
        if self._audio_worker is not None:
            self._audio_worker.requestInterruption()
            self._audio_worker = None
        self._stop_mp4_stream()
        if self._audio_ready:
            _mci(f"stop {self._mci_alias}")
            _mci(f"close {self._mci_alias}")
            self._audio_ready = False
        if self._audio_tmp_dir is not None:
            self._audio_tmp_dir.cleanup()
            self._audio_tmp_dir = None
        if self._movie is not None:
            self._movie.stop()
            self._movie.setFileName("")
            self._movie.deleteLater()
            self._movie = None

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self._edit_busy:
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape:
            if self._edit_mode and self._btn_crop.isChecked():
                self._btn_crop.setChecked(False)
            elif self._edit_mode:
                self._btn_edit.setChecked(False)
                self._toggle_edit_mode(False)
            else:
                self.close()
        elif event.key() == Qt.Key.Key_Space:
            self.toggle_play()
        elif event.modifiers() & Qt.KeyboardModifier.ControlModifier and event.key() == Qt.Key.Key_C:
            self._copy_file()
        else:
            super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        if event.button() == Qt.MouseButton.LeftButton and self._header_bar.geometry().contains(
            self._card.mapFrom(self, event.position().toPoint())
        ):
            stop_window_motion(self)
            self.setWindowOpacity(1.0)
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # type: ignore[override]
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # type: ignore[override]
        self._drag_offset = None
        super().mouseReleaseEvent(event)

    def prepare_for_quit(self) -> None:
        self._closing_for_quit = True
        if self._edit_worker is not None:
            self._edit_worker.prepare_for_quit()
        self.close()

    def closeEvent(self, event) -> None:  # type: ignore[override]
        if self._edit_busy and not self._closing_for_quit:
            event.ignore()
            return
        self._closed_flag = True
        stop_window_motion(self)
        self._release_media()
        self.closed.emit(self)
        super().closeEvent(event)


# ── Main Recording Session Coordinator ───────────────────────────────────────

class _OperationWorker(QThread):
    completed = Signal(str)

    def __init__(self, operation: Callable[[], None]) -> None:
        super().__init__()
        self._operation = operation

    def run(self) -> None:
        try:
            self._operation()
        except Exception as exc:
            self.completed.emit(str(exc))
        else:
            self.completed.emit("")


class ScreenRecordSession(QObject):
    finished = Signal(str)  # output file path (empty if cancelled/error)
    preview_ready = Signal(object)  # RecordPreviewWindow
    error_occurred = Signal(str)

    def __init__(
        self,
        logical_global_rect: QRect,
        physical_rect: QRect,
        fmt: str,
        with_audio: bool,
        save_dir: str,
        fps: int = 30,
        draw_mouse: bool = True,
        parent: QObject | None = None,
        *,
        prefer_dxgi: bool = True,
    ) -> None:
        super().__init__(parent)
        self._logical_rect = QRect(logical_global_rect)
        self._phys_rect = QRect(physical_rect)
        self._fmt = "gif" if fmt == "gif" else "mp4"
        self._with_audio = bool(with_audio and self._fmt == "mp4")
        self._fps = max(10, min(60, int(fps or (15 if self._fmt == "gif" else 30))))
        self._draw_mouse = bool(draw_mouse)
        self._try_dxgi = prefer_dxgi
        self._try_hardware_encoding = prefer_dxgi and self._fmt == "mp4"
        self._capture_backend = "gdi"
        self._hardware_encoder: str | None = None
        self._save_dir = Path(save_dir or (Path.home() / "Pictures"))

        self._ffmpeg = find_ffmpeg()
        self._temp_dir = Path(tempfile.mkdtemp(prefix="snapai_rec_"))
        self._video_segs: list[Path] = []
        self._video_routes: dict[Path, tuple[str, str | None]] = {}
        self._audio_segs: list[Path] = []
        self._audio_offsets: dict[str, float] = {}
        self._seg_index = 0

        self._proc: subprocess.Popen[bytes] | None = None
        self._segment_log: Path | None = None
        self._segment_video: Path | None = None
        self._audio_rec: WasapiLoopbackRecorder | None = None

        self._state = "idle"
        self._pending_stop: str | None = None
        self._quit_after_save = False
        self._closing = threading.Event()
        self._accum_secs = 0.0
        self._seg_started_at = 0.0

        self._frame = _RecordFrameOverlay(self._logical_rect)
        self._bar = _RecordControlBar(self._fmt, self._with_audio, self._logical_rect)
        self._bar.pause_toggled.connect(self.toggle_pause)
        self._bar.stop_clicked.connect(self.stop_and_save)
        self._bar.cancel_clicked.connect(self.cancel)

        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(500)
        self._tick_timer.timeout.connect(self._on_tick)

    def start(self) -> bool:
        if not self._ffmpeg:
            self._cleanup_temp()
            self._teardown_ui()
            self.error_occurred.emit("未检测到 ffmpeg，无法录制屏幕。")
            return False

        if self._frame.has_shade():
            self._frame.show()
            _exclude_from_capture(self._frame)
        self._bar.set_finalizing("正在启动…")
        self._bar.show_near_selection()
        self.raise_controls()
        self._transition("starting", self._start_segment)
        return True

    def raise_controls(self) -> None:
        if self._bar.isVisible():
            self._bar.raise_()

    def _transition(self, state: str, operation: Callable[[], None]) -> None:
        self._state = state
        worker = _OperationWorker(operation)
        worker.completed.connect(self._on_segment_transition)
        background_tasks().start(worker)

    def _capture_input(self, source: _DXGICaptureSource | None, d3d11_frames: bool = False) -> list[str]:
        size = f"{self._phys_rect.width()}x{self._phys_rect.height()}"
        mouse = str(int(self._draw_mouse))
        # Report the first capture timestamp before resetting the segment to zero.
        # This keeps audio alignment independent of probe and encoder startup delays.
        clock = "T" if source is None else "RTCTIME/1000000"
        clock_filter = f"setpts='PTS-STARTPTS+0*if(eq(N,0),print({clock},16),0)'"
        if source is None:
            return [
                *(["-copyts"] if self._with_audio else []),
                "-f", "gdigrab", "-framerate", str(self._fps), "-draw_mouse", mouse,
                "-offset_x", str(self._phys_rect.x()), "-offset_y", str(self._phys_rect.y()),
                "-video_size", size, "-i", "desktop",
                *(["-vf", clock_filter] if self._with_audio else []),
            ]
        graph = (
            f"ddagrab=output_idx={source.output}:framerate={self._fps}:draw_mouse={mouse}"
            f":video_size={size}:offset_x={source.x}:offset_y={source.y}"
        )
        if self._with_audio:
            graph += "," + clock_filter
        if not d3d11_frames:
            graph += ",hwdownload,format=bgra"
        return [
            "-init_hw_device", f"d3d11va=desktop:{source.adapter}", "-filter_hw_device", "desktop",
            "-filter_complex", graph + "[screen]", "-map", "[screen]",
        ]

    @staticmethod
    def _capture_log(log: Path | None) -> str:
        try:
            if log is not None:
                with log.open("rb") as fh:
                    fh.seek(max(0, log.stat().st_size - 1500))
                    lines = fh.read(1500).decode("utf-8", errors="replace").splitlines()
                    return "\n".join(line for line in lines if not line.startswith("[Eval @")).strip()
        except OSError:
            pass
        return ""

    def _video_clock_start(self, log_path: Path, started: float, first_report: str) -> float:
        observed = time.perf_counter()
        if self._with_audio:
            try:
                with log_path.open("r", encoding="utf-8", errors="replace") as log:
                    for line in log.read(4096).splitlines():
                        if not line.startswith("[Eval @"):
                            continue
                        value = line.partition("]")[2].strip()
                        if not value.replace(".", "", 1).isdigit():
                            continue
                        stamp = float(value)
                        if stamp > 1_000_000_000:
                            stamp += observed - time.time()
                        if started - 0.05 <= stamp <= observed + 0.05:
                            return stamp
            except OSError:
                pass
        stamp = next((line[12:] for line in first_report.splitlines() if line.startswith("out_time_us=")), "")
        elapsed = int(stamp) / 1_000_000 if stamp.lstrip("-").isdigit() else 0.0
        return max(started, observed - max(0.0, elapsed))

    def _launch_capture(self, video: Path, source: _DXGICaptureSource | None, encoder: str | None) -> None:
        backend = "dxgi" if source is not None else "gdi"
        d3d11_frames = source is not None and encoder in _D3D11_H264_ENCODERS
        log_path = video.with_suffix(f".{backend}.log")
        progress = video.with_suffix(f".{backend}.progress")
        cmd = [
            str(self._ffmpeg), "-y", "-hide_banner", "-loglevel", "error",
            *self._capture_input(source, d3d11_frames),
            *_h264_options(encoder, 20 if self._fmt == "mp4" else 18, live=True, d3d11_frames=d3d11_frames),
            "-video_track_timescale", "90000",
        ]
        if source is not None or encoder is not None:
            # Complete fragments survive a lost duplication device or a killed process.
            cmd += [
                "-movflags", "+empty_moov+default_base_moof", "-frag_duration", "500000",
                "-flush_packets", "1",
            ]
        cmd += ["-nostats", "-stats_period", "0.15", "-progress", str(progress), str(video)]
        self._segment_log = log_path
        self._segment_video = video
        self._capture_backend = backend
        self._hardware_encoder = encoder
        started = time.perf_counter()
        audio_path = video.with_suffix(".wav")
        try:
            with log_path.open("wb") as log:
                self._proc = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                    stderr=log, creationflags=_CREATE_NO_WINDOW,
                )
            if self._with_audio:
                self._audio_rec = WasapiLoopbackRecorder(audio_path)
                self._audio_rec.start()
            deadline = started + (2.5 if source is not None else 4.0)
            while self._proc.poll() is None and time.perf_counter() < deadline:
                try:
                    with progress.open("r", encoding="ascii", errors="ignore") as fh:
                        reported = fh.read(4096)
                except OSError:
                    reported = ""
                if any(line.startswith("frame=") and line[6:].strip().isdigit()
                       and int(line[6:]) > 0 for line in reported.splitlines()):
                    first_report = reported.split("progress=", 1)[0]
                    self._seg_started_at = self._video_clock_start(log_path, started, first_report)
                    self._video_segs.append(video)
                    self._video_routes[video] = (backend, encoder)
                    return
                if self._pending_stop == "discard":
                    break
                time.sleep(0.03)
        except OSError as exc:
            detail = str(exc)
        else:
            detail = self._capture_log(log_path) or "未收到首帧，请检查选区和显示器状态"
        self._stop_current_segment()
        _remove_staging_file(video)
        _remove_staging_file(audio_path)
        raise RuntimeError(detail)

    def _start_segment(self) -> None:
        dxgi = _find_dxgi_capture(self._phys_rect) if self._try_dxgi else None
        sources = (dxgi, None) if dxgi is not None else (None,)
        errors = []
        for source in sources:
            vendor = source.vendor_id if source is not None else 0
            hardware = _DXGI_H264_ENCODERS.get(vendor, "h264_mf")
            encoders = (hardware, None) if self._try_hardware_encoding else (None,)
            for encoder in encoders:
                if self._pending_stop == "discard":
                    return
                video = self._temp_dir / f"seg_{self._seg_index:03d}.mp4"
                self._seg_index += 1
                try:
                    self._launch_capture(video, source, encoder)
                except RuntimeError as exc:
                    logging.getLogger(__name__).warning("Capture startup failed (%s): %s", encoder or "CPU", exc)
                    capture_name = "显卡捕获" if source is not None else "兼容捕获"
                    encoder_name = "显卡编码" if encoder is not None else "CPU 编码"
                    errors.append(f"{capture_name} / {encoder_name}：{exc}")
                else:
                    # Reuse the working combination when starting the next paused segment.
                    self._try_dxgi = source is not None
                    self._try_hardware_encoding = encoder is not None
                    return
        raise RuntimeError("录屏未能启动：" + "；".join(errors))

    def _stop_current_segment(self) -> None:
        video_start = self._seg_started_at
        self._seg_started_at = 0.0
        if video_start > 0:
            self._accum_secs += max(0.0, time.perf_counter() - video_start)

        audio_rec = self._audio_rec
        self._audio_rec = None
        if audio_rec is not None:
            audio_rec.request_stop()

        proc = self._proc
        video = self._segment_video
        self._proc = None
        self._segment_video = None
        try:
            if proc is not None and proc.poll() is None:
                try:
                    if proc.stdin:
                        proc.stdin.write(b"q\n")
                        proc.stdin.flush()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
        finally:
            if proc is not None:
                for stream in (proc.stdin, proc.stderr):
                    if stream is not None:
                        stream.close()
            if audio_rec is not None:
                audio_path = audio_rec.stop()
                if audio_path is not None and video_start:
                    self._audio_segs.append(audio_path)
                    self._audio_offsets[audio_path.stem] = audio_rec.started_at - video_start
        if proc is not None and proc.returncode and video is not None and video in self._video_routes:
            try:
                _video_segment_duration(find_ffprobe(str(self._ffmpeg)), str(self._ffmpeg), video)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                self._video_segs.remove(video)
                del self._video_routes[video]
                audio = video.with_suffix(".wav")
                if audio in self._audio_segs:
                    self._audio_segs.remove(audio)
                    self._audio_offsets.pop(audio.stem, None)

    def _on_tick(self) -> None:
        if self._state != "recording":
            return
        if self._proc is not None and self._proc.poll() is not None:
            self._tick_timer.stop()
            if self._hardware_encoder is not None or self._capture_backend == "dxgi":
                if self._hardware_encoder is not None:
                    self._try_hardware_encoding = False
                    self._bar.set_finalizing("正在切换 CPU 编码…")
                else:
                    self._try_dxgi = False
                    self._bar.set_finalizing("正在切换录屏方式…")

                def restart_segment() -> None:
                    self._stop_current_segment()
                    if self._pending_stop is None:
                        self._start_segment()

                self._transition("resuming", restart_segment)
            else:
                detail = self._capture_log(self._segment_log)
                self._bar.set_finalizing("正在收尾…")

                def stop_failed_segment() -> None:
                    self._stop_current_segment()
                    raise RuntimeError(f"录屏进程意外退出：{detail or '请检查选区是否在屏幕内'}")

                self._transition("stopping", stop_failed_segment)
            return
        elapsed = max(0.0, time.perf_counter() - self._seg_started_at)
        self._bar.update_elapsed(self._accum_secs + elapsed)

    def _on_segment_transition(self, error: str) -> None:
        state = self._state
        intent, self._pending_stop = self._pending_stop, None
        if intent == "discard":
            if self._proc is not None:
                self._request_stop("discard")
            else:
                self._cleanup_temp()
                self._finish("")
            return
        if error:
            if not self._video_segs:
                self._cleanup_temp()
                self.error_occurred.emit(error)
                self._finish("")
            else:
                self._on_finalize_failed(f"{error}。原始分段保留在 {self._temp_dir}")
            return
        if intent == "save":
            if self._proc is not None:
                self._request_stop("save")
            else:
                self._start_finalizing()
            return

        paused = state == "pausing"
        self._state = "paused" if paused else "recording"
        self._frame.set_paused(paused)
        self._bar.set_recording(paused, self._capture_backend, self._hardware_encoder is not None)
        self._bar.update_elapsed(self._accum_secs)
        if not paused:
            self._tick_timer.start()

    def toggle_pause(self) -> None:
        if self._state == "recording":
            self._tick_timer.stop()
            self._bar.set_finalizing("正在暂停…")
            self._transition("pausing", self._stop_current_segment)
        elif self._state == "paused":
            self._bar.set_finalizing("正在继续…")
            self._transition("resuming", self._start_segment)

    def _request_stop(self, intent: str) -> None:
        self._pending_stop = intent
        self._tick_timer.stop()
        self._frame.hide()
        self._bar.set_finalizing("正在收尾…")
        self._transition("stopping", self._stop_current_segment)

    def stop_and_save(self) -> None:
        if self._state in ("saving", "stopping", "closed"):
            return
        if self._state == "failed":
            directory = QFileDialog.getExistingDirectory(self._bar, "重试保存到", str(self._save_dir))
            if directory and self._state == "failed":
                self._save_dir = Path(directory)
                self._start_finalizing()
        elif self._state in ("starting", "pausing", "resuming"):
            self._pending_stop = "save"
        else:
            self._request_stop("save")

    def _start_finalizing(self) -> None:
        self._state = "saving"
        self._bar.set_finalizing("正在生成 GIF…" if self._fmt == "gif" else "保存中…")
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        out_path = self._save_dir / f"SnapHint_Rec_{ts}.{self._fmt}"
        worker = _FinalizeWorker(
            ffmpeg_exe=str(self._ffmpeg),
            fmt=self._fmt,
            video_segments=list(self._video_segs),
            audio_segments=list(self._audio_segs),
            out_path=out_path,
            temp_dir=self._temp_dir,
            duration_secs=max(0.1, self._accum_secs),
            gif_fps=self._fps,
            with_audio=self._with_audio,
            normalize_video=len(set(self._video_routes.values())) > 1,
            audio_offsets=dict(self._audio_offsets),
            closing=self._closing,
        )
        worker.finished_ok.connect(self._on_finalize_ok)
        worker.failed.connect(self._on_finalize_failed)
        worker.notice.connect(self._on_finalize_notice)
        background_tasks().start(worker)

    def _on_finalize_notice(self, message: str) -> None:
        self.error_occurred.emit(message)

    def _on_finalize_ok(self, out_path_str: str, duration: float, info: dict) -> None:
        if self._quit_after_save:
            self._finish(out_path_str)
            return
        self._bar.hide()
        out_path = Path(out_path_str)

        # Copy recorded file to Windows clipboard as CF_HDROP for instant Ctrl+V pasting
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(out_path))])
        QApplication.clipboard().setMimeData(mime)

        preview = RecordPreviewWindow(
            out_path=out_path,
            duration_secs=duration,
            anchor_rect=self._logical_rect,
            ffmpeg_exe=self._ffmpeg,
            media_info=info,
            hardware_encoder=self._hardware_encoder,
        )
        preview.show()
        preview.raise_()
        preview.activateWindow()
        self.preview_ready.emit(preview)
        self._finish(out_path_str)

    def _on_finalize_failed(self, err: str) -> None:
        if self._quit_after_save:
            self.error_occurred.emit(err)
            self._finish("")
            return
        self._state = "failed"
        self._frame.hide()
        self._bar.set_save_failed()
        self.error_occurred.emit(err)

    def _finish(self, output: str) -> None:
        self._state = "closed"
        self._teardown_ui()
        self.finished.emit(output)

    def cancel(self) -> None:
        if self._state in ("saving", "stopping", "closed"):
            return
        if self._state == "failed":
            self._finish("")
        elif self._state in ("starting", "pausing", "resuming"):
            self._pending_stop = "discard"
        else:
            self._request_stop("discard")

    def prepare_for_quit(self) -> None:
        self._closing.set()
        self._quit_after_save = True
        if self._state == "failed":
            self._finish("")
        else:
            self.stop_and_save()

    def _teardown_ui(self) -> None:
        self._tick_timer.stop()
        for window in (self._frame, self._bar):
            window.close()
            window.deleteLater()

    def _cleanup_temp(self) -> None:
        shutil.rmtree(self._temp_dir, ignore_errors=True)
