from __future__ import annotations

import json
import os
import unittest
from collections import deque
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import httpx
from PySide6.QtCore import QRect, QUrl
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

import ai_client
import http_runtime
from ai_client import AIInPlaceTranslateWorker, AIStreamWorker, build_image_user_message
from config import AppConfig
from result_popup import ResultPopup, _md_to_html_with_copy_blocks, _with_inline_citations


_KEY = "sk-project-test-secret-123"
_OPENAI = "https://api.openai.com/v1/responses"


def _reply(text, annotations=None):
    return {
        "status": "completed",
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": annotations or []}],
            }
        ],
    }


def _sse(*events):
    content = "".join(
        f"event: {event.get('type', 'message')}\r\ndata: {json.dumps(event, ensure_ascii=False)}\r\n\r\n"
        if isinstance(event, dict) else f"data: {event}\r\n\r\n"
        for event in events
    )
    return httpx.Response(200, headers={"content-type": "text/event-stream; charset=utf-8"}, content=content)


class TestAIProtocols(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        http_runtime.close_http_clients()
        self.responses = deque()
        self.requests = []
        self.cfg = AppConfig(api_base_url="https://api.openai.com/v1", api_key=_KEY, model="gpt-6.1-terra")
        self.image = ai_client._make_probe_png()
        client_class = httpx.AsyncClient

        def handler(request):
            self.requests.append((request, json.loads(request.content)))
            self.assertTrue(self.responses, "Unexpected HTTP request")
            return self.responses.popleft()

        def create_client(**kwargs):
            self.assertTrue(kwargs.get("trust_env", True), "The shared runtime must keep system proxy support")
            return client_class(transport=httpx.MockTransport(handler), **kwargs)

        client_patch = patch.object(http_runtime.httpx, "AsyncClient", side_effect=create_client)
        client_patch.start()
        self.addCleanup(client_patch.stop)
        self.addCleanup(http_runtime.close_http_clients)

    def run_stream(self, messages, effort="off", *, web=False, cfg=None):
        worker = AIStreamWorker(cfg or self.cfg, messages, effort, enable_web_search=web)
        signals = {"content": [], "reasoning": [], "status": [], "finished": [], "errors": []}
        worker.content_delta.connect(signals["content"].append)
        worker.reasoning_delta.connect(signals["reasoning"].append)
        worker.status_hint.connect(signals["status"].append)
        worker.finished_ok.connect(lambda *args: signals["finished"].append(args))
        worker.failed.connect(signals["errors"].append)
        worker.run()
        self.app.processEvents()
        return worker, signals

    def test_openai_vision_stream_and_stateless_followup_effort_switch(self):
        messages = [build_image_user_message(self.image, "截图里在说什么？")]
        self.responses.extend([
            _sse(
                {"type": "response.output_text.delta", "delta": "屏幕"},
                {"type": "response.output_text.delta", "delta": "亮着。"},
                {"type": "response.completed", "response": _reply("屏幕亮着。")},
                "[DONE]",
            ),
            _sse({"type": "response.completed", "response": _reply("它是白色的。")}),
        ])
        worker, first = self.run_stream(messages, self.cfg.thinking_effort)
        self.assertEqual(first["content"], ["屏幕", "亮着。"])
        self.assertEqual(first["finished"], [("屏幕亮着。", "", [])])
        self.assertFalse(first["errors"])
        request, body = self.requests[0]
        self.assertEqual(str(request.url), _OPENAI)
        self.assertEqual(request.headers["authorization"], f"Bearer {_KEY}")
        self.assertEqual(body["model"], "gpt-6.1-terra")
        self.assertTrue(body["stream"])
        self.assertEqual(body["reasoning"], {"effort": "none"})
        self.assertFalse(body["store"])
        for unsupported in ("include", "max_tokens", "messages", "tools", "previous_response_id"):
            self.assertNotIn(unsupported, body)
        image, question = body["input"][0]["content"]
        self.assertEqual(image["type"], "input_image")
        self.assertTrue(image["image_url"].startswith("data:image/png;base64,"))
        self.assertEqual(question, {"type": "input_text", "text": "截图里在说什么？"})

        messages.extend([
            {"role": "assistant", "content": first["finished"][0][0], **worker.assistant_metadata},
            {"role": "user", "content": "它是什么颜色？"},
        ])
        _, second = self.run_stream(messages, "low")
        self.assertEqual(second["finished"], [("它是白色的。", "", [])])
        self.assertFalse(second["errors"])
        _, followup = self.requests[1]
        self.assertEqual(followup["reasoning"], {"effort": "low"})
        self.assertFalse(followup["store"])
        self.assertNotIn("include", followup)
        self.assertNotIn("previous_response_id", followup)
        self.assertGreater(followup["max_output_tokens"], body["max_output_tokens"])
        self.assertEqual(followup["input"], [
            body["input"][0],
            {"role": "assistant", "content": "屏幕亮着。"},
            {"role": "user", "content": "它是什么颜色？"},
        ])
        high = ai_client._build_payload(self.cfg, followup["input"][1:], "high")
        self.assertEqual(high["reasoning"], {"effort": "high"})
        self.assertGreater(high["max_output_tokens"], followup["max_output_tokens"])

    def test_openai_web_search_status_and_clickable_deduplicated_citations(self):
        text = "第一句有来源。\n第二句。"
        link = "https://example.test/reference"
        first = {
            "type": "url_citation", "title": "官方指南", "url": link,
            "start_index": 0, "end_index": len("第一句有来源。"),
        }
        second = dict(first, url="https://example.test/other", title="另一来源", end_index=len(text))
        unsafe = dict(first, url="file:///private.txt")
        self.responses.append(_sse(
            {"type": "response.web_search_call.in_progress"},
            {"type": "response.web_search_call.searching"},
            {"type": "response.output_item.added", "item": {"type": "web_search_call", "action": {"type": "open_page"}}},
            {"type": "response.web_search_call.completed"},
            {"type": "response.output_text.annotation.added", "annotation": first},
            {"type": "response.completed", "response": _reply(text, [first, second, unsafe])},
        ))
        worker, signals = self.run_stream([{"role": "user", "content": "查一下出处"}], "low", web=True)
        self.assertEqual(self.requests[0][1]["tools"], [{"type": "web_search"}])
        self.assertEqual(signals["status"], ["正在联网搜索…", "正在查阅相关网页…", "正在整理搜索结果…"])
        self.assertFalse(signals["errors"])
        expected = [("官方指南", link), ("另一来源", second["url"])]
        self.assertEqual(signals["finished"], [(text, "", expected)])
        with_anchors = _with_inline_citations(text, worker.inline_citations, expected)
        rendered = _md_to_html_with_copy_blocks(with_anchors, [])
        self.assertIn(f"href='{link}'", rendered)
        self.assertIn("第一句有来源。 <a", rendered)
        self.assertIn("第二句。 <a", rendered)
        self.assertNotIn("file://", rendered)

    def test_openai_fenced_code_is_not_changed_by_inline_citations(self):
        text = "见示例\n```python\nprint('example')\n```"
        link = "https://example.test/reference"
        result = _with_inline_citations(text, [(text.index("print") + 6, link)], [("来源", link)])
        self.assertEqual(result, text)

    def test_openai_followup_citation_is_visible_and_clickable_in_the_card(self):
        link = "https://example.test/guide"
        answer = "可以参考官方指南。"
        annotation = {"type": "url_citation", "title": "官方指南", "url": link, "end_index": len(answer)}
        self.responses.extend([
            _sse({"type": "response.completed", "response": _reply("这是首次解惑。")}),
            _sse(
                {"type": "response.web_search_call.searching"},
                {"type": "response.completed", "response": _reply(answer, [annotation])},
            ),
        ])
        with patch("result_popup.background_tasks"):
            popup = ResultPopup(self.cfg, QImage.fromData(self.image), "explain", QRect(32, 40, 320, 180))
            self.addCleanup(popup.close)
            popup._worker.run()
            self.app.processEvents()
            popup._input.setText("查一下出处")
            popup._on_send_clicked()
            popup._worker.run()
            self.app.processEvents()

        self.assertEqual(self.requests[0][1]["reasoning"]["effort"], "none")
        self.assertNotIn("tools", self.requests[0][1])
        self.assertEqual(self.requests[1][1]["reasoning"]["effort"], "low")
        self.assertEqual(self.requests[1][1]["tools"], [{"type": "web_search"}])
        self.assertIn("已参考 1 个网页", popup._status_lbl.text())
        self.assertIn("官方指南", popup._browser.toPlainText())
        self.assertIn(f'href="{link}"', popup._browser.toHtml())
        self.assertEqual(popup._messages[-1]["content"], answer)
        with patch("result_popup.QDesktopServices.openUrl") as open_url:
            popup._browser.anchorClicked.emit(QUrl(link))
        open_url.assert_called_once_with(QUrl(link))

    def test_openai_stream_truncation_disconnect_and_error_redaction(self):
        messages = [{"role": "user", "content": "说说看"}]
        self.responses.extend([
            _sse(
                {"type": "response.output_text.delta", "delta": "已经生成的文字"},
                {"type": "response.incomplete", "response": {
                    "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
                }},
            ),
            _sse({"type": "response.output_text.delta", "delta": "只收到这一半"}, "[DONE]"),
            _sse({"type": "error", "message": f"API key invalid: {_KEY} or sk-proj-***8888"}),
            _sse({"type": "response.failed", "response": {"status": "failed", "error": {"message": "额度已用完"}}}),
            httpx.Response(401, json={"error": {"message": f"Bad key {_KEY}"}}),
        ])
        _, truncated = self.run_stream(messages)
        self.assertEqual(truncated["content"], ["已经生成的文字"])
        self.assertIn("输出上限", truncated["errors"][0])
        self.assertFalse(truncated["finished"])

        _, disconnected = self.run_stream(messages)
        self.assertIn("中断", disconnected["errors"][0])
        self.assertFalse(disconnected["finished"])

        _, error = self.run_stream(messages)
        self.assertIn("[已隐藏]", error["errors"][0])
        self.assertNotIn(_KEY, error["errors"][0])
        self.assertNotIn("***8888", error["errors"][0])
        _, failed = self.run_stream(messages)
        self.assertEqual(failed["errors"], ["额度已用完"])
        _, http_error = self.run_stream(messages)
        self.assertIn("401", http_error["errors"][0])
        self.assertNotIn(_KEY, http_error["errors"][0])

    def test_openai_image_translation_and_probe_use_none(self):
        self.responses.extend([
            httpx.Response(200, json=_reply("【译文0】图中的红色按钮")),
            httpx.Response(200, json=_reply("OK")),
        ])
        worker = AIInPlaceTranslateWorker(self.cfg, self.image)
        translations, failures = [], []
        worker.finished_ok.connect(lambda *args: translations.append(args))
        worker.failed.connect(failures.append)
        with patch.object(ai_client, "local_ocr_detailed_cached", side_effect=RuntimeError("mock OCR miss")):
            worker.run()
        self.app.processEvents()
        self.assertEqual(translations, [("图中的红色按钮", "", "AI 识图精译", [])])
        self.assertFalse(failures)
        self.assertEqual(ai_client.test_api_connection(self.cfg), (True, "识图连通成功（模型返回：OK）"))
        for request, body in self.requests:
            self.assertEqual(str(request.url), _OPENAI)
            self.assertFalse(body["stream"])
            self.assertFalse(body["store"])
            self.assertEqual(body["reasoning"], {"effort": "none"})
            self.assertNotIn("include", body)
            self.assertNotIn("max_tokens", body)
            self.assertEqual(body["input"][-1]["content"][0]["type"], "input_image")
            self.assertEqual(body["input"][-1]["content"][1]["type"], "input_text")
        self.assertGreaterEqual(self.requests[1][1]["max_output_tokens"], 64)

    def test_openai_probe_handles_error_and_incomplete_response(self):
        self.responses.extend([
            httpx.Response(401, json={"error": {"message": f"Invalid {_KEY}"}}),
            httpx.Response(200, json={
                "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
            }),
        ])
        ok, error = ai_client.test_api_connection(self.cfg)
        self.assertFalse(ok)
        self.assertIn("[已隐藏]", error)
        self.assertNotIn(_KEY, error)
        ok, error = ai_client.test_api_connection(self.cfg)
        self.assertFalse(ok)
        self.assertIn("输出上限", error)

    def test_deepseek_keeps_chat_completions_thinking_search_and_metadata(self):
        cfg = AppConfig(api_base_url="https://api.deepseek.com/v1", api_key=_KEY, model="deepseek-flash")
        tool_calls = [{"id": "call_deepseek", "type": "web_search"}]
        self.responses.extend([
            _sse(
                {"choices": [{
                    "delta": {"reasoning_content": "先想一想"},
                    "server_tool_event": {"type": "call_started", "call": {
                        "action": {"type": "search", "queries": ["示例"]},
                    }},
                }]},
                {"choices": [{"delta": {
                    "server_tool_calls": tool_calls,
                    "annotations": [{"url_citation": {"title": "来源", "url": "https://example.test/"}}],
                    "content": "兼容回复",
                }, "finish_reason": "stop"}]},
                "[DONE]",
            ),
            httpx.Response(200, json={"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]}),
        ])
        worker, reports = self.run_stream([
            {"role": "assistant", "content": "上一轮", "reasoning_content": "之前的思考", "server_tool_calls": tool_calls},
            {"role": "user", "content": "继续搜索"},
        ], "low", web=True, cfg=cfg)
        self.assertEqual(worker.assistant_metadata, {"reasoning_content": "先想一想", "server_tool_calls": tool_calls})
        self.assertEqual(reports["finished"], [("兼容回复", "先想一想", [("来源", "https://example.test/")])])
        self.assertEqual(reports["status"], ["正在联网搜索：示例…"])
        self.assertFalse(reports["errors"])
        self.assertEqual(ai_client.test_api_connection(cfg), (True, "识图连通成功（模型返回：OK）"))

        request, body = self.requests[0]
        self.assertEqual(str(request.url), "https://api.deepseek.com/v1/chat/completions")
        self.assertEqual(body["max_tokens"], cfg.max_tokens + 4096)
        self.assertEqual(body["thinking"], {"type": "enabled"})
        self.assertEqual(body["reasoning_effort"], "low")
        self.assertEqual(body["tools"], [{"type": "deepseek_web_search"}])
        self.assertEqual(body["messages"][0]["reasoning_content"], "之前的思考")
        self.assertEqual(body["messages"][0]["server_tool_calls"], tool_calls)
        self.assertNotIn("max_output_tokens", body)
        self.assertEqual(self.requests[1][1]["thinking"], {"type": "disabled"})
        self.assertEqual(self.requests[1][1]["max_tokens"], 16)

    def test_compatible_proxy_stays_on_chat_completions(self):
        cfg = AppConfig(api_base_url="https://proxy.example.test/api.openai.com/v1", api_key=_KEY)
        self.responses.append(_sse(
            {"choices": [{"delta": {"content": "中转正常"}, "finish_reason": "stop"}]},
            "[DONE]",
        ))
        _, signals = self.run_stream([
            {"role": "assistant", "content": "旧内容", "reasoning_content": "旧思考", "server_tool_calls": []},
            {"role": "user", "content": "继续"},
        ], "low", web=True, cfg=cfg)
        request, body = self.requests[0]
        self.assertEqual(str(request.url), "https://proxy.example.test/api.openai.com/v1/chat/completions")
        self.assertEqual(signals["finished"], [("中转正常", "", [])])
        self.assertEqual(body["messages"][0], {"role": "assistant", "content": "旧内容"})
        for field in ("tools", "thinking", "reasoning", "max_output_tokens"):
            self.assertNotIn(field, body)


if __name__ == "__main__":
    unittest.main()
