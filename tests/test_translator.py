"""
測試模組：翻譯服務 (Translator)
"""

from unittest.mock import MagicMock, patch

import pytest

from app.translator import (
    FallbackTranslator,
    FreeWebTranslator,
    GoogleCloudTranslator,
    clean_text,
    is_valid_translation,
)


class TestValidationHelpers:
    def test_rejects_error_pages_and_mymemory_warnings(self):
        assert not is_valid_translation("Error 500 (Server Error)!!1500.That’s an error.", "Market rally")
        assert not is_valid_translation("That's an error.", "Market rally")
        assert not is_valid_translation(
            "MYMEMORY WARNING: YOU USED ALL AVAILABLE FREE TRANSLATIONS FOR TODAY.",
            "Market rally",
        )
        assert not is_valid_translation("<html><body>Blocked</body></html>", "Market rally")
        assert not is_valid_translation("   ", "Market rally")

    def test_accepts_normal_translation(self):
        assert is_valid_translation("全球市場反彈", "Global market rally")

    def test_clean_text_unescapes_html_and_normalizes_whitespace(self):
        assert clean_text("  S&amp;P 500 &#39;Rallies&#39;\n  Today ") == "S&P 500 'Rallies' Today"


class TestGoogleCloudTranslator:
    @patch("app.translator.requests.post")
    def test_batch_translate_with_api_key(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "data": {
                "translations": [
                    {"translatedText": "全球市場反彈"},
                    {"translatedText": "央行維持利率不變"},
                ]
            }
        }
        mock_post.return_value = mock_resp

        translator = GoogleCloudTranslator(api_key="test-key")
        result = translator.translate_batch(["Global market rally", "Central bank holds rates"])

        assert result == ["全球市場反彈", "央行維持利率不變"]
        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        assert kwargs["params"] == {"key": "test-key"}
        assert kwargs["json"]["format"] == "text"
        assert kwargs["json"]["target"] == "zh-TW"
        assert kwargs["json"]["q"] == ["Global market rally", "Central bank holds rates"]

    @patch("app.translator.requests.post")
    def test_batch_translate_with_adc_bearer_token(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "data": {"translations": [{"translatedText": "東京股市收紅"}]}
        }
        mock_post.return_value = mock_resp

        translator = GoogleCloudTranslator(api_key="")
        with patch.object(translator, "_get_access_token", return_value="fake-oauth-token"):
            result = translator.translate_batch(["Tokyo stocks close higher"])

        assert result == ["東京股市收紅"]
        _, kwargs = mock_post.call_args
        assert kwargs["headers"]["Authorization"] == "Bearer fake-oauth-token"

    @patch("app.translator.requests.post")
    def test_raises_on_non_200_response(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_resp.text = "Cloud Translation API has not been used in project"
        mock_post.return_value = mock_resp

        translator = GoogleCloudTranslator(api_key="test-key")
        with pytest.raises(RuntimeError, match="HTTP 403"):
            translator.translate_batch(["Hello"])


class TestFreeWebTranslator:
    @patch("app.translator.requests.get")
    def test_batch_gtx_translation(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = [[["新聞一\n", "News 1\n"], ["新聞二", "News 2"]]]
        mock_get.return_value = mock_resp

        translator = FreeWebTranslator()
        result = translator.translate_batch(["News 1", "News 2"])
        assert result == ["新聞一", "新聞二"]
        mock_get.assert_called_once()

    @patch("app.translator.requests.get")
    def test_falls_back_to_original_when_all_fail(self, mock_get):
        mock_get.side_effect = Exception("Connection timeout")
        translator = FreeWebTranslator()
        result = translator.translate_batch(["Global Market Rally"])
        assert result == ["Global Market Rally"]


class TestFallbackTranslator:
    def test_uses_primary_when_available(self):
        primary = MagicMock()
        primary.translate_batch.return_value = ["繁中標題"]
        fallback = MagicMock()

        combo = FallbackTranslator(primary=primary, fallback=fallback)
        assert combo.translate_batch(["English title"]) == ["繁中標題"]
        primary.translate_batch.assert_called_once()
        fallback.translate_batch.assert_not_called()

    def test_falls_back_when_primary_raises(self):
        primary = MagicMock()
        primary.translate_batch.side_effect = RuntimeError("API disabled")
        fallback = MagicMock()
        fallback.translate_batch.return_value = ["備援繁中標題"]

        combo = FallbackTranslator(primary=primary, fallback=fallback)
        assert combo.translate_batch(["English title"]) == ["備援繁中標題"]
        fallback.translate_batch.assert_called_once_with(["English title"], target="zh-TW")
