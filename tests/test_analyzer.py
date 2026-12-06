"""
測試模組：每日各國經濟股市現況與對台影響分析 (Analyzer)
"""

from unittest.mock import MagicMock, patch

from app.analyzer import (
    DailyEconomyAnalyzer,
    MarketDataFetcher,
    _sanitize_telegram_html,
)


def _sample_market_data():
    return {
        "🇺🇸 美國市場": [
            {"symbol": "^DJI", "name": "道瓊工業", "price": 43000.0, "prev_close": 42800.0, "change": 200.0, "change_pct": 0.47},
            {"symbol": "^SOX", "name": "費城半導體", "price": 5200.0, "prev_close": 5100.0, "change": 100.0, "change_pct": 1.96},
        ],
        "🇯🇵 日本市場": [
            {"symbol": "^N225", "name": "日經 225", "price": 39500.0, "prev_close": 39200.0, "change": 300.0, "change_pct": 0.77},
            {"symbol": "JPY=X", "name": "美元/日圓", "price": 152.30, "prev_close": 151.80, "change": 0.50, "change_pct": 0.33},
        ],
        "🌏 東南亞市場": [
            {"symbol": "^STI", "name": "新加坡海峽時報", "price": 3700.0, "prev_close": 3690.0, "change": 10.0, "change_pct": 0.27},
        ],
        "🇹🇼 台灣市場": [
            {"symbol": "^TWII", "name": "台灣加權指數", "price": 23000.0, "prev_close": 22850.0, "change": 150.0, "change_pct": 0.66},
            {"symbol": "TWD=X", "name": "美元/台幣", "price": 32.15, "prev_close": 32.25, "change": -0.10, "change_pct": -0.31},
        ],
    }


def _sample_news_data():
    return {
        "🇺🇸 美國新聞 TOP 10": [
            {"title": "聯準會官員暗示今年可能維持利率穩定", "link": "https://a", "source": "美聯社 AP"},
        ],
        "💰 國際財經新聞 TOP 10": [
            {"title": "輝達 AI 晶片需求強勁帶動半導體族群上漲", "link": "https://b", "source": "Bloomberg Markets"},
        ],
    }


class TestMarketDataFetcher:
    @patch("app.analyzer.requests.get")
    def test_fetch_quote_parses_yahoo_chart_json(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "chart": {
                "result": [
                    {
                        "meta": {"regularMarketPrice": 5200.0, "chartPreviousClose": 5000.0},
                        "indicators": {"quote": [{"close": [5000.0, 5100.0, 5200.0]}]},
                    }
                ]
            }
        }
        mock_get.return_value = mock_resp

        fetcher = MarketDataFetcher()
        quote = fetcher.fetch_quote("^SOX", "費城半導體")
        assert quote is not None
        assert quote["price"] == 5200.0
        assert quote["prev_close"] == 5100.0
        assert round(quote["change_pct"], 2) == 1.96

    @patch("app.analyzer.requests.get", side_effect=Exception("timeout"))
    def test_fetch_quote_gracefully_returns_none_on_error(self, mock_get):
        fetcher = MarketDataFetcher()
        assert fetcher.fetch_quote("^SOX", "費城半導體") is None


class TestDailyEconomyAnalyzer:
    def test_sanitize_telegram_html_preserves_bold_and_escapes_unsafe_tags(self):
        raw = "### **標題**\n數值 < 5 且 <script>alert(1)</script> 與 <b>重點</b>"
        result = _sanitize_telegram_html(raw)
        assert "<b>標題</b>" in result
        assert "<b>重點</b>" in result
        assert "&lt;script&gt;" in result
        assert "<script>" not in result

    def test_rule_based_report_contains_all_regions_and_taiwan_conclusions(self):
        mock_fetcher = MagicMock()
        mock_fetcher.fetch_all.return_value = _sample_market_data()

        analyzer = DailyEconomyAnalyzer(market_fetcher=mock_fetcher, gemini_api_key="")
        report = analyzer.generate_report(_sample_news_data())

        assert "每日各國經濟股市現況與對台影響分析" in report
        assert "費城半導體" in report
        assert "日經 225" in report
        assert "新加坡海峽時報" in report
        assert "台灣加權指數" in report
        assert "對台灣的綜合影響結論" in report
        assert "1. <b>半導體與電子權值股偏多連動</b>" in report
        assert "2. <b>匯率與外資動向</b>" in report
        assert "3. <b>今日焦點【聯準會與利率政策】</b>" in report
        assert "4. <b>今日焦點【AI 與半導體供應鏈】</b>" in report

    @patch("app.analyzer.requests.post")
    def test_gemini_analysis_used_when_api_key_present(self, mock_post):
        mock_fetcher = MagicMock()
        mock_fetcher.fetch_all.return_value = _sample_market_data()

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": "<b>一、各國經濟與股市現況</b>\n美股科技領漲。\n\n<b>二、🇹🇼 對台灣的綜合影響結論</b>\n1. 有利台積電與 AI 供應鏈。"
                            }
                        ]
                    }
                }
            ]
        }
        mock_post.return_value = mock_resp

        analyzer = DailyEconomyAnalyzer(market_fetcher=mock_fetcher, gemini_api_key="fake-gemini-key")
        report = analyzer.generate_report(_sample_news_data())

        mock_post.assert_called_once()
        assert "有利台積電與 AI 供應鏈" in report
        assert "AI 輔助歸納" in report

    @patch("app.analyzer.requests.post", side_effect=Exception("Gemini 503"))
    def test_falls_back_to_rule_based_when_gemini_fails(self, mock_post):
        mock_fetcher = MagicMock()
        mock_fetcher.fetch_all.return_value = _sample_market_data()

        analyzer = DailyEconomyAnalyzer(market_fetcher=mock_fetcher, gemini_api_key="fake-gemini-key")
        report = analyzer.generate_report(_sample_news_data())

        assert "對台灣的綜合影響結論" in report
        assert "自動彙整" in report
