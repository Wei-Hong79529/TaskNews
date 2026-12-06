"""
測試模組：Cloud Run Service HTTP Server (/trigger 同步執行、鎖定與驗證)
"""

import io
import json
import threading
import time
from email.message import Message
from unittest.mock import patch

from app import main as app_main


def _invoke_handler(method: str, path: str, headers=None, body: bytes = b""):
    """直接呼叫 RequestHandler（無需綁定實體 TCP Port），回傳 (status_code, json_body)。"""
    handler_cls = app_main.create_request_handler()
    handler = handler_cls.__new__(handler_cls)
    handler.path = path
    handler.command = method
    handler.request_version = "HTTP/1.1"
    handler.client_address = ("127.0.0.1", 0)
    handler.wfile = io.BytesIO()
    handler.rfile = io.BytesIO(body)

    msg = Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    if body and "Content-Length" not in msg:
        msg["Content-Length"] = str(len(body))
    handler.headers = msg

    status_holder = {}

    def fake_send_response(code, message=None):
        status_holder["code"] = code

    handler.send_response = fake_send_response
    handler.send_header = lambda k, v: None
    handler.end_headers = lambda: None

    if method == "GET":
        handler.do_GET()
    elif method == "POST":
        handler.do_POST()
    else:
        raise ValueError(f"Unsupported method: {method}")

    raw_body = handler.wfile.getvalue().decode("utf-8")
    return status_holder["code"], json.loads(raw_body)


class TestCloudRunTriggerServer:
    def test_health_endpoint(self):
        status, body = _invoke_handler("GET", "/")
        assert status == 200
        assert body["status"] == "running"

        status2, body2 = _invoke_handler("GET", "/health")
        assert status2 == 200
        assert body2["status"] == "running"

    def test_unknown_path_returns_404(self):
        status, body = _invoke_handler("GET", "/unknown")
        assert status == 404
        assert body["status"] == "not_found"

    @patch.dict("os.environ", {"TRIGGER_SECRET": ""})
    @patch("app.main.run_daily_job")
    def test_trigger_executes_synchronously(self, mock_job):
        finished = {"done": False}

        def slow_job():
            time.sleep(0.05)
            finished["done"] = True
            return {"success": True, "total_articles": 10, "notified": 1, "elapsed_seconds": 0.05}

        mock_job.side_effect = slow_job
        status, body = _invoke_handler("GET", "/trigger")

        assert status == 200
        assert finished["done"] is True
        assert body["status"] == "ok"
        assert body["total_articles"] == 10

    @patch.dict("os.environ", {"TRIGGER_SECRET": ""})
    @patch("app.main.run_daily_job")
    def test_post_root_triggers_job_for_eventarc(self, mock_job):
        """測試 Eventarc / GCP Console 測試按鈕發送的 POST / 能正常觸發推播"""
        mock_job.return_value = {"success": True, "total_articles": 40, "notified": 1, "elapsed_seconds": 2.5}
        pubsub_payload = json.dumps({"message": {"data": "RGV2ZWxvcGVy"}}).encode("utf-8")
        status, body = _invoke_handler(
            "POST",
            "/",
            headers={"Content-Type": "application/json", "ce-type": "google.cloud.pubsub.topic.v1.messagePublished"},
            body=pubsub_payload,
        )
        assert status == 200
        assert body["status"] == "ok"
        assert body["total_articles"] == 40
        mock_job.assert_called_once()

    @patch.dict("os.environ", {"TRIGGER_SECRET": "my-secret"})
    @patch("app.main.run_daily_job")
    def test_trigger_secret_enforcement(self, mock_job):
        mock_job.return_value = {"success": True, "total_articles": 5, "notified": 1, "elapsed_seconds": 0.1}

        # 未帶密鑰應回傳 403
        status, _ = _invoke_handler("POST", "/trigger")
        assert status == 403
        mock_job.assert_not_called()

        # Header 帶正確密鑰應回傳 200
        status, body = _invoke_handler(
            "POST",
            "/trigger",
            headers={"X-Trigger-Secret": "my-secret"},
        )
        assert status == 200
        assert body["status"] == "ok"

        # Query string 帶正確密鑰也可通過
        status, _ = _invoke_handler("GET", "/trigger?token=my-secret")
        assert status == 200

    @patch.dict("os.environ", {"TRIGGER_SECRET": ""})
    def test_trigger_prevents_concurrent_duplicate_runs(self):
        started = threading.Event()
        release = threading.Event()
        first_result = {}

        def blocking_job():
            started.set()
            release.wait(timeout=3)
            return {"success": True, "total_articles": 1, "notified": 1, "elapsed_seconds": 0.1}

        def run_first():
            first_result["res"] = _invoke_handler("GET", "/trigger")

        with patch("app.main.run_daily_job", side_effect=blocking_job):
            t = threading.Thread(target=run_first)
            t.start()
            assert started.wait(timeout=2)

            # 第二個併發請求應被擋下回傳 409
            status, body = _invoke_handler("GET", "/trigger")
            assert status == 409
            assert body["status"] == "conflict"

            release.set()
            t.join(timeout=3)

        assert first_result["res"][0] == 200


class TestRunDailyJobFlow:
    @patch.dict("os.environ", {"TELEGRAM_TOKEN": "tok", "TELEGRAM_CHAT_ID": "cid"})
    @patch("app.main.TelegramNotifier")
    @patch("app.main.DailyEconomyAnalyzer")
    @patch("app.main.fetch_all_news")
    def test_sends_news_and_standalone_analysis_messages(
        self, mock_fetch, mock_analyzer_cls, mock_notifier_cls
    ):
        mock_fetch.return_value = {
            "🇹🇼 台灣新聞 TOP 10": [{"title": "新聞 A", "link": "https://a", "source": "公視新聞"}]
        }
        mock_analyzer_cls.return_value.generate_report.return_value = "📊 獨立經濟股市分析"
        mock_notifier = mock_notifier_cls.return_value
        mock_notifier.send.return_value = True

        res = app_main.run_daily_job()
        assert res["success"] is True
        assert res["analysis_generated"] is True
        assert res["notified"] == 1
        assert res["analysis_notified"] == 1
        # 驗證推播了 2 次：第 1 次每日新聞快報，第 2 次獨立的經濟股市與對台影響分析
        assert mock_notifier.send.call_count == 2
        assert "每日新聞快報" in mock_notifier.send.call_args_list[0][0][0]
        assert mock_notifier.send.call_args_list[1][0][0] == "📊 獨立經濟股市分析"
