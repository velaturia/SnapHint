import json
import os
import re
import unittest
from contextlib import contextmanager
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import httpx
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

import ai_client
import http_runtime
from config import AppConfig
from local_services import GoogleTranslateWorker, OCRBlock, OCRResult
from pin_overlay import PinnedShotWindow
from result_popup import ResultPopup


@contextmanager
def ai_transport(handler):
    client = httpx.AsyncClient
    try:
        with patch.object(
            http_runtime.httpx, "AsyncClient",
            side_effect=lambda **opts: client(transport=httpx.MockTransport(handler), **opts),
        ):
            yield
    finally:
        http_runtime.close_http_clients()


def reply(content):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})


class TestScreenshotTranslation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        bounds = self.app.primaryScreen().availableGeometry()
        self.anchor = QRect(bounds).adjusted(32, 42, -32, -25)
        self.image = QImage(800, 600, QImage.Format.Format_RGB32)
        self.image.fill(Qt.GlobalColor.white)
        self.cfg = AppConfig(
            translate_engine="ai", api_base_url="https://example.invalid/v1",
            api_key="test-only", model="test-model", max_tokens=512,
        )

    def make_popup(self):
        pin = PinnedShotWindow(self.image, self.anchor, allow_overlay=True)
        self.assertTrue(pin.is_huge_capture)
        with patch("result_popup.background_tasks") as tasks:
            popup = ResultPopup(self.cfg, self.image, "translate", self.anchor, pin_window=pin)
        self.addCleanup(popup.close)
        self.addCleanup(self.app.processEvents)
        tasks.return_value.start.assert_called_once()
        return popup

    def test_large_webpage_translates_ocr_in_order_across_batches(self):
        popup = self.make_popup()
        worker = popup._local_worker
        self.assertIsInstance(worker, ai_client.AIInPlaceTranslateWorker)
        self.assertIn("正在翻译截图文字", popup._stream_placeholder())
        self.assertIsNone(popup._worker)
        blocks = [OCRBlock("已经是中文的导航栏", 0.05, 0.01, 0.3, 0.03)]
        blocks.extend(
            OCRBlock(f"Section {i}: This paragraph is about the article and its supporting evidence.",
                     0.05, i * 0.04, 0.8, 0.03)
            for i in range(1, 17)
        )
        requests = []

        def service(request):
            self.assertEqual(request.headers["authorization"], "Bearer test-only")
            system, user = json.loads(request.content)["messages"]
            self.assertEqual(system["role"], "system")
            self.assertIn("禁止描述画面", system["content"])
            self.assertIsInstance(user["content"], str)
            requested = re.findall(r"【原文(\d+)】 Section (\d+)", user["content"])
            requests.append(requested)
            return reply("\n".join(f"【译文{slot}】第 {section} 段译文" for slot, section in requested))

        with (
            ai_transport(service),
            patch("ai_client.local_ocr_detailed_cached", return_value=OCRResult("", "test")),
            patch("ai_client.merge_ocr_lines_into_blocks", return_value=blocks),
        ):
            worker.run()

        self.assertGreater(len(requests), 1)
        expected = "\n\n".join([blocks[0].text, *(f"第 {i} 段译文" for i in range(1, 17))])
        self.assertEqual(popup._last_translation, expected)
        self.assertIn("第 16 段译文", popup._browser.toPlainText())
        self.assertEqual(popup._title_lbl.text(), "翻译")

    def test_unstructured_image_explanation_is_not_displayed_as_translation(self):
        popup = self.make_popup()
        worker = popup._local_worker
        with (
            ai_transport(lambda _request: reply("这张图显示一个网页和几个菜单。")),
            patch("ai_client.local_ocr_detailed_cached", return_value=OCRResult("Read this article.", "test")),
        ):
            worker.run()
        self.assertEqual(popup._last_translation, "")
        self.assertEqual(popup._status_lbl.text(), "翻译失败")
        self.assertNotIn("这张图显示", popup._browser.toPlainText())

    def test_image_fallback_remains_available_when_ocr_has_no_text(self):
        popup = self.make_popup()

        def service(request):
            payload = json.loads(request.content)
            image = payload["messages"][1]["content"][0]["image_url"]["url"]
            self.assertTrue(image.startswith("data:image/png;base64,"))
            return reply("【译文0】这是图中原文的译文。")

        with (
            ai_transport(service),
            patch("ai_client.local_ocr_detailed_cached", return_value=OCRResult("", "test")),
        ):
            popup._local_worker.run()
        self.assertEqual(popup._last_translation, "这是图中原文的译文。")

    def test_large_google_capture_can_switch_to_the_same_ai_translation_worker(self):
        self.cfg.translate_engine = "google"
        popup = self.make_popup()
        self.assertIsInstance(popup._local_worker, GoogleTranslateWorker)
        with patch("result_popup.background_tasks"):
            popup._escalate_to_ai()
        self.assertIsInstance(popup._local_worker, ai_client.AIInPlaceTranslateWorker)
        self.assertIsNone(popup._worker)


if __name__ == "__main__":
    unittest.main()
