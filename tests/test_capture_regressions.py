import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QAccessible, QImage, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

import capture
import http_runtime
import main
from config import AppConfig
from ui_motion import AppleToggleSwitch


class TestShortcutConfiguration(unittest.TestCase):
    def controller(self, available):
        manager = Mock(current_shortcut="")

        def register(key):
            if key in available:
                manager.current_shortcut = key
                return True
            return False

        manager.register.side_effect = register
        return SimpleNamespace(
            _cfg=AppConfig(hotkey="Alt+A"),
            _hotkey_mgr=manager,
            _act_capture=Mock(),
            _tray=Mock(),
            _sync_autostart_action=Mock(),
            _refresh_tray_labels=Mock(),
        )

    def test_conflict_uses_temporary_shortcut_and_other_settings_still_save(self):
        controller = self.controller({"Ctrl+Alt+A"})
        with patch.object(main, "save_config") as save:
            main.SnapAIApp._register_initial_hotkey(controller)
            save.assert_not_called()
            self.assertEqual(controller._hotkey_mgr.current_shortcut, "Ctrl+Alt+A")
            self.assertEqual(controller._cfg.hotkey, "Alt+A")
            new_cfg = AppConfig(hotkey="Alt+A", model="another-model")
            main.SnapAIApp._save_new_config(controller, new_cfg)
            save.assert_called_once_with(new_cfg)
        controller._hotkey_mgr.stage_change.assert_not_called()

    def test_changed_shortcut_is_committed_only_after_config_save(self):
        controller = self.controller({"Alt+A"})
        events = []

        @contextmanager
        def stage_change(key):
            events.append(("stage", key))
            yield
            events.append(("commit", key))

        new_cfg = AppConfig(hotkey="Ctrl+Alt+Q")
        controller._hotkey_mgr.stage_change.side_effect = stage_change
        with patch.object(main, "save_config", side_effect=OSError("cannot save")):
            with self.assertRaisesRegex(RuntimeError, "cannot save"):
                main.SnapAIApp._save_new_config(controller, new_cfg)
        self.assertEqual(events, [("stage", "Ctrl+Alt+Q")])
        self.assertEqual(controller._cfg.hotkey, "Alt+A")


class TestCapture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        native_keys = patch.object(capture.SessionHotkeyFilter, "register_bindings")
        self.native_keys = native_keys.start()
        self.addCleanup(native_keys.stop)
        self.overlay = capture.CaptureOverlay(self.folder.name, take_focus=True)
        self.source = QImage(self.overlay.size(), QImage.Format.Format_RGB32)
        self.source.fill(Qt.GlobalColor.white)
        self.overlay._bg_image = self.source
        self.overlay._bg_pixmap = QPixmap.fromImage(self.source)
        self.overlay._dpr = 1.0
        self.overlay.show()
        self.addCleanup(self.close_overlay)

    def close_overlay(self):
        self.overlay.close()
        self.app.processEvents()

    def select(self, region):
        self.overlay._accept_selection(region)
        self.app.processEvents()

    def test_normal_capture_does_not_start_a_network_runtime(self):
        controller = SimpleNamespace(
            _quitting=False, _record_start_pending=False, _recorder=None, _overlay=None,
            _cfg=AppConfig(save_dir=self.folder.name, api_base_url="https://example.invalid/v1", api_key="test"),
            _take_prepared_toolbar=lambda: None, _on_ai_requested=Mock(), _on_record_requested=Mock(),
            _on_overlay_closed=Mock(),
        )
        with patch.object(http_runtime, "_HttpRuntime", side_effect=AssertionError("unexpected network runtime")) as runtime:
            main.SnapAIApp.start_capture(controller)
            try:
                QTest.qWait(225)
                self.assertTrue(controller._overlay.overlays[0].isVisible())
                runtime.assert_not_called()
            finally:
                controller._overlay.close_all()

    def test_click_snap_does_not_hide_a_coalesced_drag(self):
        self.overlay._hover_rect = QRect(60, 60, 460, 360)
        start, end = QPoint(95, 90), QPoint(280, 213)
        QTest.mousePress(self.overlay, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseRelease(self.overlay, Qt.MouseButton.LeftButton, pos=end)
        self.assertEqual(self.overlay._selection, QRect(start, end))
        self.assertEqual(self.overlay._render_cropped_image(), self.source.copy(QRect(start, end)))

    def test_keyboard_selects_and_adjusts_region_then_reaches_tools(self):
        first, second = QRect(80, 80, 240, 160), QRect(70, 70, 300, 200)
        self.overlay._hover_rect = first
        self.overlay._hover_candidates = [first, second]
        self.overlay.activateWindow()
        self.overlay.setFocus()
        self.app.processEvents()
        QTest.keyClick(self.overlay, Qt.Key.Key_Tab)
        QTest.keyClick(self.overlay, Qt.Key.Key_Return)
        self.assertEqual(self.overlay._selection, second)
        QTest.keyClick(self.overlay, Qt.Key.Key_Right)
        QTest.keyClick(self.overlay, Qt.Key.Key_Down, Qt.KeyboardModifier.ShiftModifier)
        self.assertEqual(self.overlay._selection, QRect(76, 70, 300, 206))
        QTest.keyClick(self.overlay, Qt.Key.Key_Tab)
        rect_tool = self.overlay._toolbar._tool_buttons["rect"]
        self.assertEqual(self.app.focusWidget(), rect_tool)
        QTest.keyClick(rect_tool, Qt.Key.Key_Return)
        self.assertTrue(rect_tool.isChecked())
        self.assertTrue(self.overlay.isVisible())
        QTest.keyClick(rect_tool, Qt.Key.Key_Escape)
        self.assertEqual(self.app.focusWidget(), self.overlay)
        self.native_keys.assert_not_called()

    def test_color_swatch_names_are_exposed_by_qt(self):
        self.select(QRect(90, 80, 300, 200))
        for code, button in self.overlay._toolbar._color_btns:
            accessible = QAccessible.queryAccessibleInterface(button)
            self.assertEqual(accessible.text(QAccessible.Text.Name), capture.COLOR_PRESETS[code])

    def test_record_minimum_uses_the_size_in_the_selection_badge(self):
        request = Mock()
        self.overlay.record_requested.connect(request)
        self.select(QRect(100, 100, 15, 160))
        toolbar = self.overlay._toolbar
        toolbar._btn_rec.click()
        start = toolbar._btn_start_rec
        self.assertFalse(start.isEnabled())
        self.assertTrue(toolbar._rec_size_hint.isVisible())
        start.click()
        request.assert_not_called()
        self.overlay._dpr = 1.25
        self.select(QRect(100, 100, 13, 160))
        toolbar._btn_rec.setChecked(False)
        toolbar._btn_rec.click()
        self.assertTrue(start.isEnabled())
        self.assertFalse(toolbar._rec_size_hint.isVisible())
        start.click()
        request.assert_called_once()

    def test_implicit_save_suffix_cannot_overwrite_without_confirmation(self):
        self.select(QRect(100, 100, 160, 120))
        existing = Path(self.folder.name) / "saved.png"
        existing.write_bytes(b"sentinel")
        with (
            patch.object(QFileDialog, "getSaveFileName", return_value=(str(existing.with_suffix("")), "PNG")),
            patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Cancel) as question,
        ):
            self.overlay._save_image()
        question.assert_called_once()
        self.assertEqual(existing.read_bytes(), b"sentinel")
        self.assertTrue(self.overlay.isVisible())
        self.assertEqual(self.overlay._selection, QRect(100, 100, 160, 120))

    def test_toggle_honors_reduced_motion(self):
        switch = AppleToggleSwitch("示例")
        with patch("ui_motion.animations_enabled", return_value=False):
            switch.click()
        self.assertTrue(switch.isChecked())
        self.assertEqual(switch.knobPos, 1.0)
        self.assertIsNone(switch._anim)


if __name__ == "__main__":
    unittest.main()
