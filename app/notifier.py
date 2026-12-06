"""
推播服務模組 (Notification Service Module)
定義統一的推播介面 (Interface Segregation Principle)，
確保 Telegram 與其他推播平台實作互不干擾。
新增推播平台只需繼承 Notifier 類別即可。
"""

import logging
import os
from abc import ABC, abstractmethod
from typing import List

import requests

# 設定模組級別的 logger
logger = logging.getLogger(__name__)


class Notifier(ABC):
    """推播服務抽象基類"""

    @abstractmethod
    def send(self, message: str) -> bool:
        """
        發送推播訊息。
        Args:
            message: 要推播的訊息內容
        Returns:
            bool: 發送成功回傳 True，失敗回傳 False
        """
        pass


class TelegramNotifier(Notifier):
    """
    Telegram Bot 推播服務
    使用 Telegram Bot API 的 sendMessage 端點發送訊息。
    需要環境變數：TELEGRAM_TOKEN, TELEGRAM_CHAT_ID
    """

    def __init__(self):
        self.token = os.getenv("TELEGRAM_TOKEN")
        self.chat_id = os.getenv("TELEGRAM_CHAT_ID")

    def send(self, message: str) -> bool:
        """透過 Telegram Bot API 發送訊息"""
        if not self.token or not self.chat_id:
            logger.error("Telegram 設定不完整：缺少 TELEGRAM_TOKEN 或 TELEGRAM_CHAT_ID 環境變數")
            return False

        url = f"https://api.telegram.org/bot{self.token}/sendMessage"

        try:
            # Telegram 單則訊息長度上限為 4096 字元，超過需要分段發送
            chunks = self._split_message(message, max_length=4096)
            for chunk in chunks:
                response = requests.post(
                    url,
                    json={
                        "chat_id": self.chat_id,
                        "text": chunk,
                        "parse_mode": "HTML",
                        "disable_web_page_preview": True,  # 避免大量連結產生預覽
                    },
                    timeout=30,
                )
                response.raise_for_status()

            logger.info(f"Telegram 推播成功 (共 {len(chunks)} 則訊息)")
            return True

        except requests.exceptions.RequestException as e:
            error_msg = f"Telegram 推播失敗: {e}"
            if e.response is not None:
                error_msg += f" | 回應內容: {e.response.text}"
            logger.error(error_msg)
            return False

    @staticmethod
    def _split_message(text: str, max_length: int = 4096) -> List[str]:
        """
        將過長的訊息安全切分為多段：
        1. 優先依分類區塊（空行 \\n\\n）切分，避免同一個新聞分類被硬生生切開。
        2. 若單一區塊仍超過上限，再依行切分，避免打斷 HTML 標籤。
        """
        if len(text) <= max_length:
            return [text]

        chunks: List[str] = []
        current_blocks: List[str] = []
        current_length = 0

        def flush_current():
            nonlocal current_blocks, current_length
            if current_blocks:
                chunks.append("\n\n".join(current_blocks))
                current_blocks = []
                current_length = 0

        blocks = text.split("\n\n")
        for block in blocks:
            # 若單一區塊本身超過上限，先輸出累積的區塊，再將該區塊按行切分
            if len(block) > max_length:
                flush_current()
                chunks.extend(TelegramNotifier._split_by_lines(block, max_length))
                continue

            sep_len = 2 if current_blocks else 0
            if current_length + sep_len + len(block) > max_length:
                flush_current()
                current_blocks = [block]
                current_length = len(block)
            else:
                current_blocks.append(block)
                current_length += sep_len + len(block)

        flush_current()
        return chunks

    @staticmethod
    def _split_by_lines(text: str, max_length: int) -> List[str]:
        """按行切分過長區塊，極端單行超長時再強制截斷。"""
        chunks: List[str] = []
        current_lines: List[str] = []
        current_length = 0

        for line in text.split("\n"):
            if len(line) > max_length:
                if current_lines:
                    chunks.append("\n".join(current_lines))
                    current_lines = []
                    current_length = 0
                for i in range(0, len(line), max_length):
                    chunks.append(line[i : i + max_length])
                continue

            sep_len = 1 if current_lines else 0
            if current_length + sep_len + len(line) > max_length:
                chunks.append("\n".join(current_lines))
                current_lines = [line]
                current_length = len(line)
            else:
                current_lines.append(line)
                current_length += sep_len + len(line)

        if current_lines:
            chunks.append("\n".join(current_lines))

        return chunks
