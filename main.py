# Copyright (c) 2026 velaturia (https://github.com/velaturia/SnapHint)
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import ctypes
import hashlib
import logging
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
import sys

from PySide6.QtCore import QDir, QLockFile, QPointF, QRect, QRectF, Qt, QTimer
from PySide6.QtGui import QAction, QColor, QIcon, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QWidget

from app_paths import assets_dir
from background_tasks import background_tasks
from http_runtime import close_http_clients
from diagnostics import setup_diagnostics
from capture import CaptureSession, FloatingToolbar
from config import AppConfig, load_config, save_config, set_autostart
from hotkey import GlobalHotkeyManager
from pin_overlay import PinnedShotWindow
from recorder import RecordPreviewWindow, ScreenRecordSession
from result_popup import ResultPopup
from settings_dialog import SettingsDialog
from ui_motion import APPLE_MENU_QSS

_LEGACY_INSTANCE_KEY = "MinimalAIScreenshot_SingleInstance_v1"
_CAPTURE_COMMAND = b"capture"
APP_USER_MODEL_ID = "MinimalAIScreenshot.DesktopApp"
ASSETS_DIR = assets_dir()


def _instance_key() -> str:
    # A named pipe spans Windows sessions. Scope it to the signed-in desktop
    # so a tray instance on another desktop cannot block this one.
    session = ctypes.c_uint32()
    kernel = ctypes.windll.kernel32
    kernel.ProcessIdToSessionId(kernel.GetCurrentProcessId(), ctypes.byref(session))
    profile = str(Path.home()).casefold().encode("utf-8")
    profile_id = hashlib.blake2s(profile, digest_size=8).hexdigest()
    return f"SnapHint.v2.{profile_id}.{session.value}"


INSTANCE_KEY = _instance_key()


def _enable_dpi_awareness() -> None:
    try:
        # Per-Monitor V2 DPI awareness for razor-sharp HiDPI screenshots
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass
    try:
        # Bind process to a dedicated AppUserModelID so Windows taskbar & Start show our custom icon cleanly
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass


def _load_app_icon() -> QIcon:
    ico_path = ASSETS_DIR / "app.ico"
    if ico_path.exists():
        icon = QIcon(str(ico_path))
        if not icon.isNull():
            return icon
    png_path = ASSETS_DIR / "app.png"
    if png_path.exists():
        icon = QIcon(str(png_path))
        if not icon.isNull():
            return icon

    return QIcon(QPixmap.fromImage(_draw_app_icon(64)))


def _draw_app_icon(size: int) -> QImage:
    """Draw the selection brackets and extracted panel at an exact pixel size."""
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.scale(size / 64, size / 64)
    painter.setPen(Qt.PenStyle.NoPen)

    tile = QRectF(2.5, 2.5, 59, 59)
    painter.setPen(QPen(QColor("#C3D1E3"), 0.95))
    painter.setBrush(QColor("#F4F7FC"))
    painter.drawRoundedRect(tile, 15.5, 15.5)

    frame = QPainterPath(QPointF(13.6, 28.1))
    frame.lineTo(13.6, 19.3)
    frame.quadTo(13.6, 13.8, 19.1, 13.8)
    frame.lineTo(28.2, 13.8)
    frame.moveTo(35.8, 50.2)
    frame.lineTo(44.9, 50.2)
    frame.quadTo(50.4, 50.2, 50.4, 44.7)
    frame.lineTo(50.4, 35.9)
    painter.setPen(QPen(QColor("#42648F"), 3.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawPath(frame)

    panel = QPainterPath(QPointF(22.8, 21.6))
    panel.lineTo(39.0, 21.6)
    panel.lineTo(44.3, 26.9)
    panel.lineTo(44.3, 38.6)
    panel.quadTo(44.3, 42.4, 40.5, 42.4)
    panel.lineTo(23.5, 42.4)
    panel.quadTo(19.7, 42.4, 19.7, 38.6)
    panel.lineTo(19.7, 24.7)
    panel.quadTo(19.7, 21.6, 22.8, 21.6)
    panel.closeSubpath()

    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#A8C7ED"))
    painter.drawPath(panel)

    fold = QPainterPath(QPointF(39.0, 21.6))
    fold.lineTo(44.3, 26.9)
    fold.lineTo(41.3, 26.9)
    fold.quadTo(39.0, 26.9, 39.0, 24.6)
    fold.closeSubpath()
    painter.setBrush(QColor("#E9F2FD"))
    painter.drawPath(fold)

    if size >= 24:
        painter.setPen(QPen(QColor("#4B6C96"), 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(QPointF(25.7, 31.3), QPointF(37.8, 31.3))
        painter.drawLine(QPointF(25.7, 36.4), QPointF(33.7, 36.4))

    painter.end()
    return image


class SnapAIApp:
    def __init__(self, app: QApplication, app_icon: QIcon) -> None:
        self._app = app
        self._quitting = False
        self._record_start_pending = False
        self._followup_capture_pending = False
        self._followup_capture_target: ResultPopup | None = None
        self._followup_hidden_windows: list[QWidget] = []
        self._cfg = load_config()
        self._overlay: CaptureSession | None = None
        self._prepared_toolbar: FloatingToolbar | None = None
        self._toolbar_requested = False
        self._recorder: ScreenRecordSession | None = None
        self._rec_previews: list[RecordPreviewWindow] = []
        self._popups: list[ResultPopup] = []
        self._settings_dlg: SettingsDialog | None = None

        self._hotkey_mgr = GlobalHotkeyManager()
        self._hotkey_mgr.triggered.connect(self.start_capture)
        self._app.installNativeEventFilter(self._hotkey_mgr)

        self._tray = QSystemTrayIcon(app_icon, self._app)
        self._tray.activated.connect(self._on_tray_activated)
        self._setup_tray_menu()
        self._tray.show()

        self._register_initial_hotkey()
        QTimer.singleShot(0, self._app, self._prepare_capture_toolbar)

    def _prepare_capture_toolbar(self) -> None:
        if self._quitting or self._toolbar_requested:
            return
        toolbar = FloatingToolbar()
        toolbar.ensurePolished()
        toolbar.layout().activate()
        self._prepared_toolbar = toolbar

    def _take_prepared_toolbar(self) -> FloatingToolbar | None:
        self._toolbar_requested = True
        toolbar, self._prepared_toolbar = self._prepared_toolbar, None
        return toolbar

    def _setup_tray_menu(self) -> None:
        menu = QMenu()
        menu.setStyleSheet(APPLE_MENU_QSS)
        self._act_capture = QAction(f"立即截图 ({self._cfg.hotkey})", menu)
        self._act_capture.triggered.connect(self.start_capture)
        menu.addAction(self._act_capture)

        self._act_stop_rec = QAction("停止当前录制并保存", menu)
        self._act_stop_rec.triggered.connect(self._stop_active_recording)
        self._act_stop_rec.setVisible(False)
        menu.addAction(self._act_stop_rec)

        act_settings = QAction("设置…", menu)
        act_settings.triggered.connect(self.open_settings)
        menu.addAction(act_settings)

        self._act_autostart = QAction("开机自启", menu)
        self._act_autostart.setCheckable(True)
        self._act_autostart.setChecked(self._cfg.auto_start)
        self._act_autostart.toggled.connect(self._on_toggle_autostart)
        menu.addAction(self._act_autostart)

        menu.addSeparator()

        act_quit = QAction("退出", menu)
        act_quit.triggered.connect(self.quit)
        menu.addAction(act_quit)

        self._tray.setContextMenu(menu)
        self._refresh_tray_labels()

    def _refresh_tray_labels(self) -> None:
        active = self._hotkey_mgr.current_shortcut
        self._act_capture.setText(f"立即截图 ({active})" if active else "立即截图")
        self._tray.setToolTip(f"轻简AI截图 ({active})" if active else "轻简AI截图 · 快捷键不可用")

    def _register_initial_hotkey(self) -> None:
        preferred = self._cfg.hotkey
        if self._hotkey_mgr.register(preferred):
            self._refresh_tray_labels()
            return

        # Graceful fallback if Alt+A is currently held by WeChat/QQ.
        # Never fall back to a bare function key: a global F1 would steal every app's Help key.
        for fallback in ("Ctrl+Alt+A", "Ctrl+Shift+A", "Alt+Q"):
            if fallback != preferred and self._hotkey_mgr.register(fallback):
                self._refresh_tray_labels()
                self._tray.showMessage(
                    "轻简AI截图",
                    f"无法使用 {preferred}，本次可按 {fallback} 截图。下次启动会重新尝试首选快捷键。",
                    QSystemTrayIcon.MessageIcon.Information,
                    4000,
                )
                return

        self._refresh_tray_labels()
        self._tray.showMessage(
            "轻简AI截图",
            f"快捷键 {preferred} 注册失败，请在托盘右键「设置」中换一个快捷键。",
            QSystemTrayIcon.MessageIcon.Warning,
            4000,
        )

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.start_capture()

    def _on_toggle_autostart(self, checked: bool) -> None:
        try:
            self._save_new_config(replace(self._cfg, auto_start=checked))
        except (ValueError, RuntimeError) as exc:
            self._sync_autostart_action()
            self._tray.showMessage("设置保存失败", str(exc), QSystemTrayIcon.MessageIcon.Warning, 4000)

    def start_capture(self) -> None:
        if self._quitting or self._record_start_pending or getattr(self, "_followup_capture_pending", False):
            return
        if self._recorder is not None:
            self._recorder.raise_controls()
            return
        if self._overlay is not None:
            return
        # Always prefetch local WinRT OCR (zero network) so both Google and AI in-place translate have instant layout boxes.
        overlay = CaptureSession(
            self._cfg.save_dir, prefetch_ocr=True, take_prepared_toolbar=self._take_prepared_toolbar,
        )
        overlay.ai_requested.connect(self._on_ai_requested)
        overlay.record_requested.connect(self._on_record_requested)
        overlay.closed.connect(self._on_overlay_closed)
        self._overlay = overlay
        overlay.start()

    def _on_overlay_closed(self) -> None:
        self._overlay = None

    def _on_record_requested(
        self,
        logical_rect: QRect,
        physical_rect: QRect,
        fmt: str,
        with_audio: bool,
        fps: int,
        draw_mouse: bool,
    ) -> None:
        if self._quitting or self._recorder is not None or self._record_start_pending:
            return
        self._record_start_pending = True

        def _begin() -> None:
            self._record_start_pending = False
            if self._quitting or self._recorder is not None:
                return
            rec = ScreenRecordSession(
                logical_global_rect=logical_rect,
                physical_rect=physical_rect,
                fmt=fmt,
                with_audio=with_audio,
                save_dir=self._cfg.save_dir,
                fps=fps,
                draw_mouse=draw_mouse,
                parent=self._app,
                prefer_dxgi=self._cfg.record_capture_mode == "auto",
            )
            rec.preview_ready.connect(self._on_record_preview_ready)
            rec.finished.connect(self._on_record_finished)
            rec.error_occurred.connect(self._on_record_error)
            self._recorder = rec
            self._act_stop_rec.setVisible(True)
            self._tray.setToolTip("轻简AI截图（录制中…）")
            if not rec.start():
                rec.deleteLater()
                self._recorder = None
                self._act_stop_rec.setVisible(False)
                self._refresh_tray_labels()

        # Give Windows DWM ~80ms to clear the frozen capture overlay before grabbing frame 0
        QTimer.singleShot(80, _begin)

    def _on_record_preview_ready(self, preview: RecordPreviewWindow) -> None:
        preview.closed.connect(self._on_record_preview_closed)
        self._rec_previews.append(preview)

    def _on_record_preview_closed(self, preview: RecordPreviewWindow) -> None:
        if preview in self._rec_previews:
            self._rec_previews.remove(preview)

    def _stop_active_recording(self) -> None:
        if self._recorder is not None:
            self._recorder.stop_and_save()

    def _on_record_finished(self, _out_path: str) -> None:
        if self._recorder is not None:
            self._recorder.deleteLater()
        self._recorder = None
        self._act_stop_rec.setVisible(False)
        self._refresh_tray_labels()

    def _on_record_error(self, err: str) -> None:
        logging.getLogger(__name__).warning("Recording: %s", err)
        self._tray.showMessage(
            "轻简AI截图 · 录屏提示",
            err,
            QSystemTrayIcon.MessageIcon.Warning,
            4000,
        )

    def _on_ai_requested(
        self,
        screenshot: QImage,
        mode: str,
        anchor_rect: QRect,
        custom_prompt: str,
        has_focus_annotations: bool,
    ) -> None:
        pin = PinnedShotWindow(
            screenshot=screenshot,
            anchor_rect=anchor_rect,
            allow_overlay=(mode == "translate"),
        )
        popup = ResultPopup(
            cfg=self._cfg,
            screenshot=screenshot,
            mode=mode,
            anchor_rect=anchor_rect,
            custom_prompt=custom_prompt,
            has_focus_annotations=has_focus_annotations,
            pin_window=pin,
        )
        popup.closed.connect(self._on_popup_closed)
        popup.followup_capture_requested.connect(self._on_followup_capture_requested)
        self._popups.append(popup)
        if popup.is_deferred_hidden:
            pin.raise_()
            pin.activateWindow()
            pin.setFocus()
        else:
            popup.show()
            popup.raise_()
            popup.activateWindow()

    def _on_popup_closed(self, popup: ResultPopup) -> None:
        if popup in self._popups:
            self._popups.remove(popup)
        if self._followup_capture_target is popup:
            self._followup_capture_target = None
            self._followup_hidden_windows = [w for w in self._followup_hidden_windows if w is not popup]

    def _on_followup_capture_requested(self, popup: ResultPopup) -> None:
        if (
            self._quitting
            or self._record_start_pending
            or self._followup_capture_pending
            or self._overlay is not None
            or self._recorder is not None
        ):
            return
        self._followup_capture_pending = True
        self._followup_capture_target = popup
        hidden: list[QWidget] = []
        for win in (popup, popup.pin_window):
            if win is not None and win.isVisible():
                win.hide()
                hidden.append(win)
        self._followup_hidden_windows = hidden
        QTimer.singleShot(70, self._app, self._begin_followup_capture)

    def _restore_followup_windows(self) -> None:
        target = self._followup_capture_target
        hidden = list(self._followup_hidden_windows)
        self._followup_hidden_windows.clear()
        self._followup_capture_target = None
        for win in reversed(hidden):
            win.show()
        if target is not None and target in self._popups:
            target.show()
            target.raise_()
            target.activateWindow()
            target.focus_followup_input()

    def _begin_followup_capture(self) -> None:
        self._followup_capture_pending = False
        if self._quitting or self._followup_capture_target is None or self._overlay is not None:
            self._restore_followup_windows()
            return
        overlay = CaptureSession(self._cfg.save_dir, prefetch_ocr=False, pick_image_only=True)
        overlay.image_picked.connect(self._on_followup_image_picked)
        overlay.closed.connect(self._on_followup_overlay_closed)
        self._overlay = overlay
        overlay.start()

    def _on_followup_image_picked(self, image: QImage) -> None:
        target = self._followup_capture_target
        if target is not None and target in self._popups:
            target.attach_followup_image(image)

    def _on_followup_overlay_closed(self) -> None:
        self._overlay = None
        self._restore_followup_windows()

    def open_settings(self) -> None:
        if self._settings_dlg is not None:
            self._settings_dlg.raise_()
            self._settings_dlg.activateWindow()
            return
        dlg = SettingsDialog(self._cfg, active_shortcut=self._hotkey_mgr.current_shortcut)
        dlg.save_requested.connect(self._apply_new_config)
        dlg.finished.connect(self._on_settings_closed)
        self._settings_dlg = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _on_settings_closed(self) -> None:
        self._settings_dlg = None

    def _sync_autostart_action(self) -> None:
        blocked = self._act_autostart.blockSignals(True)
        try:
            self._act_autostart.setChecked(self._cfg.auto_start)
        finally:
            self._act_autostart.blockSignals(blocked)

    def _save_new_config(self, new_cfg: AppConfig) -> None:
        previous = self._cfg
        change_autostart = previous.auto_start != new_cfg.auto_start
        change_hotkey = new_cfg.hotkey != previous.hotkey
        hotkey_change = self._hotkey_mgr.stage_change(new_cfg.hotkey) if change_hotkey else nullcontext()
        with hotkey_change:
            if change_autostart and not set_autostart(new_cfg.auto_start):
                raise RuntimeError("Windows 拒绝修改开机自启，请检查权限后重试。")
            try:
                save_config(new_cfg)
            except (OSError, ValueError) as exc:
                detail = f"配置文件写入失败。{exc}"
                if change_autostart and not set_autostart(previous.auto_start):
                    # The registry is authoritative for this field on the next launch.
                    self._cfg = replace(previous, auto_start=new_cfg.auto_start)
                    self._sync_autostart_action()
                    detail += " 开机自启已修改，Windows 拒绝恢复原值。"
                raise RuntimeError(detail) from exc
        self._cfg = new_cfg
        self._sync_autostart_action()
        self._refresh_tray_labels()

    def _apply_new_config(self, new_cfg: AppConfig) -> None:
        dialog = self._settings_dlg
        if dialog is None:
            return
        try:
            self._save_new_config(new_cfg)
        except (ValueError, RuntimeError) as exc:
            dialog.show_save_error(str(exc))
            return
        dialog.accept()

    def quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self._prepared_toolbar = None
        self._hotkey_mgr.unregister()
        if self._overlay is not None:
            self._overlay.close_all()
        if self._recorder is not None:
            self._recorder.prepare_for_quit()
        for preview in list(self._rec_previews):
            preview.prepare_for_quit()
        for popup in list(self._popups):
            popup.close()
        if self._settings_dlg is not None:
            self._settings_dlg.close()

        tasks = background_tasks()
        if tasks.busy:
            self._tray.setToolTip("轻简AI截图（正在收尾…）")
            tasks.idle.connect(self._finish_quit)
        else:
            self._finish_quit()

    def _finish_quit(self) -> None:
        close_http_clients()
        self._tray.hide()
        self._app.quit()


def _wake_running_instance(key: str) -> bool:
    probe = QLocalSocket()
    probe.connectToServer(key)
    if not probe.waitForConnected(200):
        return False
    probe.write(_CAPTURE_COMMAND)
    probe.flush()
    if probe.bytesToWrite():
        probe.waitForBytesWritten(200)
    probe.disconnectFromServer()
    return True


def _serve_capture_trigger(server: QLocalServer, start_capture: Callable[[], None]) -> None:
    def read_command(connection: QLocalSocket) -> None:
        if connection.bytesAvailable() < len(_CAPTURE_COMMAND):
            return
        command = bytes(connection.read(len(_CAPTURE_COMMAND)))
        connection.disconnectFromServer()
        if command == _CAPTURE_COMMAND:
            start_capture()

    while server.hasPendingConnections():
        connection = server.nextPendingConnection()
        if connection is not None:
            connection.readyRead.connect(lambda conn=connection: read_command(conn))
            connection.disconnected.connect(connection.deleteLater)
            read_command(connection)


def main() -> int:
    _enable_dpi_awareness()
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("轻简AI截图")
    app_icon = _load_app_icon()
    app.setWindowIcon(app_icon)

    # Keep second-launch wake-up compatible with existing running builds.
    if _wake_running_instance(INSTANCE_KEY) or _wake_running_instance(_LEGACY_INSTANCE_KEY):
        return 0

    # On Windows two QLocalServers can both listen on the same pipe name.
    lock = QLockFile(QDir(QDir.tempPath()).filePath(f"{INSTANCE_KEY}.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(1200):
        if _wake_running_instance(INSTANCE_KEY):
            return 0
        logging.error("Could not acquire the SnapHint instance lock: %s", lock.error())
        return 1

    server = QLocalServer()
    try:
        setup_diagnostics()
        server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        if not server.listen(INSTANCE_KEY):
            logging.error("Could not listen for new SnapHint launches: %s", server.errorString())
            return 1

        controller = SnapAIApp(app, app_icon)
        server.newConnection.connect(lambda: _serve_capture_trigger(server, controller.start_capture))
        _serve_capture_trigger(server, controller.start_capture)
        return app.exec()
    finally:
        server.close()
        lock.unlock()


if __name__ == "__main__":
    sys.exit(main())
