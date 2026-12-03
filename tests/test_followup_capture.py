import json
import os
import unittest
from contextlib import contextmanager
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import httpx
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QColor, QImage, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication

import capture
import http_runtime
from config import AppConfig
from result_popup import ResultPopup


def _make_image(color: int, w: int = 80, h: int = 60) -> QImage:
    img = QImage(w, h, QImage.Format.Format_RGB32)
    img.fill(color)
    return img


def _sse(*payloads: dict) -> httpx.Response:
    body = "".join(f"data: {json.dumps(p, ensure_ascii=False)}\n\n" for p in payloads) + "data: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode("utf-8"))


@contextmanager
def _mock_transport(handler):
    real_client = httpx.AsyncClient
    try:
        with patch.object(
            http_runtime.httpx,
            "AsyncClient",
            side_effect=lambda **opts: real_client(transport=httpx.MockTransport(handler), **opts),
        ):
            yield
    finally:
        http_runtime.close_http_clients()


class TestFollowupCapture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.cfg = AppConfig(
            api_base_url="https://api.deepseek.com/v1",
            api_key="sk-test-1234567890",
            model="deepseek-flash",
            thinking_effort="off",
            followup_thinking_effort="high",
            followup_web_search=True,
        )
        self.base_img = _make_image(0xFF224466)
        self.extra_img = _make_image(0xFFCC3344, 96, 64)

    def test_pick_image_only_overlay_emits_image_on_drag_release(self):
        screen = self.app.primaryScreen()
        overlay = capture.CaptureOverlay(
            save_dir="",
            prefetch_ocr=False,
            screen=screen,
            pick_image_only=True,
        )
        self.addCleanup(overlay.close)
        picked: list[QImage] = []
        closed: list[bool] = []
        overlay.image_picked.connect(picked.append)
        overlay.closed.connect(lambda: closed.append(True))

        # Simulate drag selection
        p1 = QPointF(40, 40)
        p2 = QPointF(160, 140)
        overlay.mousePressEvent(QMouseEvent(
            QEvent.Type.MouseButtonPress, p1, p1,
            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
        ))
        overlay.mouseMoveEvent(QMouseEvent(
            QEvent.Type.MouseMove, p2, p2,
            Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
        ))
        overlay.mouseReleaseEvent(QMouseEvent(
            QEvent.Type.MouseButtonRelease, p2, p2,
            Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        ))

        self.assertEqual(len(picked), 1)
        self.assertFalse(picked[0].isNull())
        self.assertGreaterEqual(picked[0].width(), 100)
        self.assertTrue(closed)
        self.assertIsNone(overlay._toolbar_widget)

    def test_pick_image_only_escape_cancels_cleanly(self):
        screen = self.app.primaryScreen()
        overlay = capture.CaptureOverlay(
            save_dir="",
            prefetch_ocr=False,
            screen=screen,
            pick_image_only=True,
        )
        self.addCleanup(overlay.close)
        picked: list[QImage] = []
        closed: list[bool] = []
        overlay.image_picked.connect(picked.append)
        overlay.closed.connect(lambda: closed.append(True))

        overlay.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier))
        self.assertEqual(picked, [])
        self.assertTrue(closed)

    def test_popup_attach_remove_and_send_multimodal_followup(self):
        captured_bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured_bodies.append(json.loads(request.content))
            if len(captured_bodies) == 1:
                return _sse({"choices": [{"delta": {"content": "首轮回答"}, "finish_reason": "stop"}]})
            return _sse({"choices": [{"delta": {"content": "看到了第二张图"}, "finish_reason": "stop"}]})

        with _mock_transport(handler), patch("result_popup.background_tasks"):
            popup = ResultPopup(self.cfg, self.base_img, "explain", QRect(20, 20, 300, 200))
            self.addCleanup(popup.close)
            popup._worker.run()
            self.app.processEvents()

            self.assertTrue(popup._attach_bar.isHidden())
            popup.attach_followup_image(self.extra_img)
            self.assertFalse(popup._attach_bar.isHidden())
            self.assertEqual(len(popup._pending_images), 1)

            # Remove and re-attach
            popup._remove_pending_image(0)
            self.assertTrue(popup._attach_bar.isHidden())
            popup.attach_followup_image(self.extra_img)
            self.assertEqual(len(popup._pending_images), 1)

            # Send follow-up with text + attached image
            popup._input.setText("对比一下这张新图")
            popup._on_send_clicked()
            self.assertEqual(len(popup._pending_images), 0)
            self.assertTrue(popup._attach_bar.isHidden())
            popup._worker.run()
            self.app.processEvents()

        self.assertEqual(len(captured_bodies), 2)
        followup_msgs = captured_bodies[1]["messages"]
        # system + initial user(image) + initial assistant + followup user(image + text)
        self.assertEqual(followup_msgs[0]["role"], "system")
        self.assertEqual(followup_msgs[-1]["role"], "user")
        parts = followup_msgs[-1]["content"]
        self.assertIsInstance(parts, list)
        self.assertEqual(parts[0]["type"], "image_url")
        self.assertTrue(parts[0]["image_url"]["url"].startswith("data:image/"))
        self.assertEqual(parts[1]["text"], "对比一下这张新图")
        self.assertIn("data:image/png;base64,", popup._browser.toHtml())
        self.assertIn("看到了第二张图", popup._browser.toPlainText())

    def test_popup_send_image_only_without_typing_and_clipboard_paste(self):
        with patch("result_popup.background_tasks"):
            popup = ResultPopup(self.cfg, self.base_img, "explain", QRect(20, 20, 300, 200))
            self.addCleanup(popup.close)
            popup._stop_all_workers()
            popup._is_streaming = False

            # Simulate Ctrl+V with an image on the clipboard
            class _FakeClip:
                def image(self_clip):
                    return self.extra_img

            with patch.object(QApplication, "clipboard", return_value=_FakeClip()):
                ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)
                handled = popup.eventFilter(popup._input, ev)
            self.assertTrue(handled)
            self.assertEqual(len(popup._pending_images), 1)

            # Sending with empty text box still dispatches the attached screenshot
            captured = []
            popup._start_worker = lambda: captured.append(list(popup._messages))
            popup._on_send_clicked()
            self.assertEqual(len(captured), 1)
            self.assertEqual(len(popup._pending_images), 0)
            last_user = captured[0][-1]
            self.assertEqual(last_user["role"], "user")
            self.assertTrue(any(p.get("type") == "image_url" for p in last_user["content"]))


if __name__ == "__main__":
    unittest.main()
