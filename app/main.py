"""
每日新聞自動化推播系統 - 主程式入口
Daily News Automation System - Main Entry Point

功能：
  1. 並行從多個 RSS Feed 來源抓取每日新聞 (台灣、日本、歐美、東南亞、國際財經)
  2. 批次透過 Google Cloud Translation API（免費額度內）翻譯外文標題為繁體中文
  3. 格式化為推播訊息並透過 Telegram Bot 發送
  4. 支援 Cloud Run Service (/trigger 同步執行)、Cloud Run Job (單次執行) 與本地排程模式

使用方式：
  - 單次執行：python -m app.main
  - 排程模式：python -m app.main --schedule
  - 服務模式：python -m app.main --server  (Cloud Run Service 設定 PORT 時自動啟用)
"""

import argparse
import hmac
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict
from urllib.parse import parse_qs, urlparse

# 載入 .env 環境變數（本地開發用；生產環境由雲端平台管理）
from dotenv import load_dotenv

load_dotenv()

# 匯入自定義模組
from app.analyzer import DailyEconomyAnalyzer
from app.notifier import TelegramNotifier
from app.scrapers import NEWS_SOURCES, fetch_all_news
from app.utils import format_news_report, setup_logging

# 設定 logger
logger = logging.getLogger(__name__)

# 防止 /trigger 在高併發或重試時同時重複執行
_job_lock = threading.Lock()


def run_daily_job() -> Dict:
    """
    執行每日新聞抓取、批次翻譯與推播任務。
    此函數為核心業務邏輯，可被 Cloud Run Service / Cloud Run Job / 排程器呼叫。
    """
    start_time = time.monotonic()
    logger.info("=" * 50)
    logger.info("🚀 開始執行每日新聞抓取任務...")
    logger.info("=" * 50)

    # ====== 階段一：並行抓取新聞並一次性批次翻譯 ======
    news_data = fetch_all_news(NEWS_SOURCES)
    total_articles = sum(len(articles) for articles in news_data.values())

    # ====== 階段二：格式化報告 & 產生獨立的各國經濟股市與對台影響分析 ======
    report = format_news_report(news_data)
    logger.info(f"📝 新聞報告已產生 (共 {total_articles} 筆新聞，{len(report)} 字元)")

    analysis_report = None
    try:
        analysis_report = DailyEconomyAnalyzer().generate_report(news_data)
        logger.info(f"📊 每日經濟股市與對台影響分析已產生 ({len(analysis_report)} 字元)")
    except Exception as e:
        logger.error(f"⚠️ 產生每日經濟股市分析失敗（不影響新聞推播）: {e}")

    # ====== 階段三：推播通知 ======
    notifiers = []

    if os.getenv("TELEGRAM_TOKEN"):
        notifiers.append(("Telegram", TelegramNotifier()))
    else:
        logger.warning("⚠️ 未設定 TELEGRAM_TOKEN，跳過 Telegram 推播")

    if not notifiers:
        logger.warning("⚠️ 沒有任何推播管道被啟用！請至少設定一組 Token。")
        logger.info("以下為本次產生的新聞報告與分析內容：")
        print("\n" + report + "\n")
        if analysis_report:
            print("\n" + analysis_report + "\n")
        elapsed = round(time.monotonic() - start_time, 2)
        return {
            "success": True,
            "total_articles": total_articles,
            "analysis_generated": bool(analysis_report),
            "notified": 0,
            "elapsed_seconds": elapsed,
            "note": "dry-run (no notifier configured)",
        }

    success_count = 0
    analysis_notified = 0
    for name, notifier in notifiers:
        logger.info(f"📤 正在透過 {name} 發送每日新聞推播...")
        news_ok = notifier.send(report)
        if news_ok:
            success_count += 1
        else:
            logger.error(f"❌ {name} 每日新聞推播失敗")

        if analysis_report:
            logger.info(f"📤 正在透過 {name} 發送獨立的每日經濟股市與對台影響分析...")
            if notifier.send(analysis_report):
                analysis_notified += 1
            else:
                logger.error(f"❌ {name} 每日經濟股市分析推播失敗")

    elapsed = round(time.monotonic() - start_time, 2)
    logger.info(
        f"✅ 每日新聞任務完成！新聞推播 {success_count}/{len(notifiers)}、"
        f"經濟股市分析推播 {analysis_notified}/{len(notifiers)} (耗時 {elapsed}s)。"
    )
    return {
        "success": success_count == len(notifiers),
        "total_articles": total_articles,
        "analysis_generated": bool(analysis_report),
        "notified": success_count,
        "analysis_notified": analysis_notified,
        "elapsed_seconds": elapsed,
    }


def start_scheduler() -> None:
    """
    啟動 APScheduler 排程器，設定每日 08:00 (Asia/Taipei) 自動執行新聞推播。
    適用於長時間運行的容器化部署場景。
    """
    from apscheduler.schedulers.blocking import BlockingScheduler
    from apscheduler.triggers.cron import CronTrigger

    scheduler = BlockingScheduler()
    trigger = CronTrigger(hour=8, minute=0, timezone="Asia/Taipei")
    scheduler.add_job(run_daily_job, trigger=trigger, id="daily_news_job", name="每日新聞推播")

    logger.info("⏰ 排程器已啟動！每日 08:00 (Asia/Taipei) 將自動執行新聞推播。")
    logger.info("   按 Ctrl+C 可停止排程器。")

    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        logger.info("🛑 排程器已手動停止。")
        scheduler.shutdown()


def create_request_handler():
    """建立 Cloud Run Service 使用的 HTTP RequestHandler 類別。"""

    class RequestHandler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, payload: Dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _is_authorized(self, parsed_url) -> bool:
            """若環境變數設定了 TRIGGER_SECRET，則驗證 Header 或 query token。"""
            expected = os.getenv("TRIGGER_SECRET", "").strip()
            if not expected:
                return True

            header_token = self.headers.get("X-Trigger-Secret", "").strip()
            query_token = parse_qs(parsed_url.query).get("token", [""])[0].strip()
            provided = header_token or query_token
            return bool(provided) and hmac.compare_digest(provided, expected)

        def _handle_trigger(self, parsed_url) -> None:
            if not self._is_authorized(parsed_url):
                logger.warning("拒絕未授權的 /trigger 請求")
                self._send_json(403, {"status": "forbidden", "error": "Invalid trigger secret"})
                return

            if not _job_lock.acquire(blocking=False):
                logger.warning("任務已在執行中，略過重複的 /trigger 請求")
                self._send_json(409, {"status": "conflict", "message": "Job is already running"})
                return

            try:
                # 同步執行直到完成再回傳 HTTP 回應，避免 Cloud Run Service
                # 在回應後立即對容器 CPU 節流，導致背景執行緒的抓取與翻譯中斷！
                result = run_daily_job()
                status_code = 200 if result.get("success") else 500
                self._send_json(status_code, {"status": "ok" if status_code == 200 else "error", **result})
            except Exception as e:
                logger.exception(f"/trigger 執行發生未預期錯誤: {e}")
                self._send_json(500, {"status": "error", "error": str(e)})
            finally:
                _job_lock.release()

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/health"):
                self._send_json(
                    200,
                    {"status": "running", "message": "TaskNews Service is running. Use /trigger to run job."},
                )
            elif parsed.path == "/trigger":
                self._handle_trigger(parsed)
            else:
                self._send_json(404, {"status": "not_found"})

        def do_POST(self):
            # 讀取並丟棄請求內容（如 Eventarc / Pub/Sub JSON payload），避免連線提前中斷
            content_length = int(self.headers.get("Content-Length", "0") or 0)
            if content_length > 0:
                self.rfile.read(content_length)

            parsed = urlparse(self.path)
            # 支援 Eventarc / Pub/Sub 與 GCP Console「測試」按鈕預設呼叫的 POST /，以及 POST /trigger
            if parsed.path in ("/", "/trigger"):
                self._handle_trigger(parsed)
            else:
                self._send_json(404, {"status": "not_found"})

        def log_message(self, format, *args):
            logger.info("HTTP %s - %s", self.address_string(), format % args)

    return RequestHandler


def start_server() -> None:
    """
    啟動多執行緒 Web Server，用於 Cloud Run Service 等需要監聽 HTTP Port 的環境。
    提供 / 與 /health 健康檢查，以及 GET/POST /trigger 同步觸發抓取推播任務。
    """
    port = int(os.environ.get("PORT", 8080))
    server = ThreadingHTTPServer(("0.0.0.0", port), create_request_handler())
    logger.info(f"🌐 Web Server 啟動，監聽 Port {port} (Cloud Run Service 模式)")
    if not os.getenv("TRIGGER_SECRET"):
        logger.info("💡 提示：可選填環境變數 TRIGGER_SECRET 以保護 /trigger 端點。")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("🛑 Web Server 已停止。")
        server.server_close()


def lambda_handler(event, context):
    """AWS Lambda 入口點（保留相容性）。"""
    setup_logging()
    result = run_daily_job()
    return {"statusCode": 200 if result["success"] else 500, "body": json.dumps(result)}


if __name__ == "__main__":
    setup_logging()

    parser = argparse.ArgumentParser(description="每日新聞自動化推播系統")
    parser.add_argument(
        "--schedule",
        action="store_true",
        help="啟用排程模式（每日 08:00 自動執行）",
    )
    parser.add_argument(
        "--server",
        action="store_true",
        help="啟動 Web Server 模式 (支援 HTTP 端點觸發)",
    )
    args = parser.parse_args()

    # 自動偵測：若環境變數有 PORT（Cloud Run Service）或帶 --server 參數，啟動 Web Server
    if args.server or "PORT" in os.environ:
        start_server()
    elif args.schedule:
        start_scheduler()
    else:
        run_daily_job()
