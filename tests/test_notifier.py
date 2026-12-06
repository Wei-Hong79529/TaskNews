"""
測試模組：推播服務 (Notifier)
"""

from unittest.mock import MagicMock, patch

from app.notifier import TelegramNotifier


class TestTelegramNotifier:
    """Telegram 推播服務測試"""

    @patch.dict("os.environ", {"TELEGRAM_TOKEN": "test_token", "TELEGRAM_CHAT_ID": "12345"})
    @patch("app.notifier.requests.post")
    def test_send_success(self, mock_post):
        """測試正常推播成功"""
        mock_post.return_value.raise_for_status = MagicMock()
        notifier = TelegramNotifier()
        result = notifier.send("Hello!")
        assert result is True
        mock_post.assert_called_once()

    @patch.dict("os.environ", {}, clear=True)
    def test_send_missing_config(self):
        """測試缺少 Token 時回傳 False"""
        notifier = TelegramNotifier()
        result = notifier.send("Hello!")
        assert result is False

    def test_split_message_short(self):
        """測試短訊息不需切分"""
        chunks = TelegramNotifier._split_message("short", max_length=4096)
        assert len(chunks) == 1

    def test_split_message_long(self):
        """測試超長無換行訊息正確切分"""
        long_msg = "a" * 10000
        chunks = TelegramNotifier._split_message(long_msg, max_length=4096)
        assert len(chunks) == 3
        assert all(len(c) <= 4096 for c in chunks)

    def test_split_message_prefers_section_boundary(self):
        """測試優先在分類區塊 (\\n\\n) 邊界切分，不把同分類切開"""
        sec1 = "━━━ 分類一 ━━━\n" + ("行1\n" * 10).strip()
        sec2 = "━━━ 分類二 ━━━\n" + ("行2\n" * 10).strip()
        text = f"{sec1}\n\n{sec2}"
        chunks = TelegramNotifier._split_message(text, max_length=len(sec1) + 5)
        assert chunks == [sec1, sec2]
