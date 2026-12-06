"""
測試模組：新聞抓取器 (Scrapers)
"""

from unittest.mock import MagicMock, patch

from app.scrapers import MultiRSSScraper, NEWS_SOURCES, NewsScraper, RSSScraper, fetch_all_news


def _mock_http_response(content: bytes = b"<rss></rss>"):
    resp = MagicMock()
    resp.content = content
    resp.raise_for_status = MagicMock()
    return resp


class TestRSSScraper:
    """RSSScraper 單元測試"""

    @patch("app.scrapers.requests.get")
    @patch("app.scrapers.feedparser.parse")
    def test_fetch_returns_list_with_cleaned_title_and_source(self, mock_parse, mock_get):
        mock_get.return_value = _mock_http_response()
        mock_entry = MagicMock()
        mock_entry.title = "S&amp;P 500 &#39;Rally&#39;"
        mock_entry.link = "https://example.com/1"
        mock_parse.return_value.entries = [mock_entry]
        mock_parse.return_value.bozo = False

        scraper = RSSScraper(url="https://example.com/rss", limit=5, name="Test Source")
        result = scraper.fetch()
        assert len(result) == 1
        assert result[0]["title"] == "S&P 500 'Rally'"
        assert result[0]["link"] == "https://example.com/1"
        assert result[0]["source"] == "Test Source"

    @patch("app.scrapers.requests.get")
    @patch("app.scrapers.feedparser.parse")
    def test_fetch_respects_limit(self, mock_parse, mock_get):
        mock_get.return_value = _mock_http_response()
        entries = []
        for i in range(5):
            e = MagicMock()
            e.title = f"News {i}"
            e.link = f"https://example.com/{i}"
            entries.append(e)
        mock_parse.return_value.entries = entries
        mock_parse.return_value.bozo = False

        scraper = RSSScraper(url="https://example.com/rss", limit=2)
        result = scraper.fetch()
        assert len(result) == 2

    @patch("app.scrapers.requests.get", side_effect=Exception("Network error"))
    def test_fetch_handles_exception(self, mock_get):
        scraper = RSSScraper(url="https://invalid-url.example")
        assert scraper.fetch() == []

    @patch("app.scrapers.requests.get")
    @patch("app.scrapers.feedparser.parse")
    def test_fetch_handles_empty_feed(self, mock_parse, mock_get):
        mock_get.return_value = _mock_http_response()
        mock_parse.return_value.entries = []
        mock_parse.return_value.bozo = False

        scraper = RSSScraper(url="https://example.com/rss")
        assert scraper.fetch() == []

    @patch("app.scrapers.requests.get")
    @patch("app.scrapers.feedparser.parse")
    def test_fetch_translates_in_single_batch(self, mock_parse, mock_get):
        mock_get.return_value = _mock_http_response()
        e1, e2 = MagicMock(), MagicMock()
        e1.title, e1.link = "Title A", "https://example.com/a"
        e2.title, e2.link = "Title B", "https://example.com/b"
        mock_parse.return_value.entries = [e1, e2]
        mock_parse.return_value.bozo = False

        mock_translator = MagicMock()
        mock_translator.translate_batch.return_value = ["標題 A", "標題 B"]

        scraper = RSSScraper(
            url="https://example.com/rss",
            limit=5,
            translate_to_zh=True,
            translator=mock_translator,
        )
        result = scraper.fetch()
        assert [r["title"] for r in result] == ["標題 A", "標題 B"]
        mock_translator.translate_batch.assert_called_once_with(["Title A", "Title B"])

    @patch("app.scrapers.requests.get")
    @patch("app.scrapers.feedparser.parse")
    def test_strips_publisher_suffix_for_google_news_rss(self, mock_parse, mock_get):
        mock_get.return_value = _mock_http_response()
        mock_entry = MagicMock()
        mock_entry.title = "Fed keeps rates steady - Associated Press"
        mock_entry.link = "https://news.google.com/rss/articles/1"
        mock_parse.return_value.entries = [mock_entry]
        mock_parse.return_value.bozo = False

        scraper = RSSScraper(
            url="https://news.google.com/rss/search?q=site:apnews.com",
            limit=5,
            name="美聯社 AP",
        )
        result = scraper.fetch()
        assert result[0]["title"] == "Fed keeps rates steady"
        assert result[0]["source"] == "美聯社 AP"

    def test_news_sources_configured(self):
        assert len(NEWS_SOURCES) == 5
        assert "🇯🇵 日本新聞 TOP 10" in NEWS_SOURCES
        assert "🇺🇸 美國新聞 TOP 10" in NEWS_SOURCES
        assert "🌏 東南亞新聞 TOP 10" in NEWS_SOURCES
        for _, scraper in NEWS_SOURCES.items():
            assert isinstance(scraper, NewsScraper)

        jp_names = [s["name"] for s in NEWS_SOURCES["🇯🇵 日本新聞 TOP 10"].sources]
        assert jp_names == ["NHK NEWS WEB", "日本經濟新聞"]

        us_names = [s["name"] for s in NEWS_SOURCES["🇺🇸 美國新聞 TOP 10"].sources]
        assert us_names == ["美聯社 AP", "Bloomberg", "NPR", "PBS News"]

        asean_names = [s["name"] for s in NEWS_SOURCES["🌏 東南亞新聞 TOP 10"].sources]
        assert asean_names == ["CNA 亞洲新聞台", "聯合早報", "BenarNews", "Nikkei Asia"]


class TestMultiRSSScraperAndAggregation:
    @patch("app.scrapers.requests.get")
    @patch("app.scrapers.feedparser.parse")
    def test_deduplicates_and_truncates_before_translating(self, mock_parse, mock_get):
        mock_get.return_value = _mock_http_response()

        def fake_parse(content):
            feed = MagicMock()
            feed.bozo = False
            e1, e2 = MagicMock(), MagicMock()
            e1.title, e1.link = "Shared Story", "https://example.com/shared"
            e2.title, e2.link = f"Unique {content.decode()}", "https://example.com/u"
            feed.entries = [e1, e2]
            return feed

        mock_get.side_effect = [
            _mock_http_response(b"1"),
            _mock_http_response(b"2"),
        ]
        mock_parse.side_effect = fake_parse

        mock_translator = MagicMock()
        mock_translator.translate_batch.side_effect = lambda titles: [f"ZH:{t}" for t in titles]

        scraper = MultiRSSScraper(
            sources=[
                {"url": "https://a.example/rss", "limit": 2, "name": "SrcA"},
                {"url": "https://b.example/rss", "limit": 2, "name": "SrcB"},
            ],
            total_limit=2,
            translate_to_zh=True,
            translator=mock_translator,
        )
        result = scraper.fetch()
        assert len(result) == 2
        # 驗證只對去重並截斷後的 2 筆做一次批次翻譯
        mock_translator.translate_batch.assert_called_once()
        translated_arg = mock_translator.translate_batch.call_args[0][0]
        assert len(translated_arg) == 2

    def test_fetch_all_news_batches_translation_across_categories(self):
        tw_scraper = RSSScraper(url="https://tw.example/rss", translate_to_zh=False, name="CNA")
        us_scraper = RSSScraper(url="https://us.example/rss", translate_to_zh=True, name="BBC")
        fin_scraper = RSSScraper(url="https://fin.example/rss", translate_to_zh=True, name="Bloomberg")

        mock_translator = MagicMock()
        mock_translator.translate_batch.return_value = ["美股大漲", "聯準會會議"]

        with (
            patch.object(tw_scraper, "fetch_raw", return_value=[{"title": "台灣新聞", "link": "https://tw/1", "source": "CNA"}]),
            patch.object(us_scraper, "fetch_raw", return_value=[{"title": "US stocks surge", "link": "https://us/1", "source": "BBC"}]),
            patch.object(fin_scraper, "fetch_raw", return_value=[{"title": "Fed meeting", "link": "https://fin/1", "source": "Bloomberg"}]),
        ):
            result = fetch_all_news(
                {"台灣": tw_scraper, "歐美": us_scraper, "財經": fin_scraper},
                translator=mock_translator,
            )

        assert result["台灣"][0]["title"] == "台灣新聞"
        assert result["歐美"][0]["title"] == "美股大漲"
        assert result["財經"][0]["title"] == "聯準會會議"
        # 跨分類只呼叫一次批次翻譯，且不翻譯台灣新聞
        mock_translator.translate_batch.assert_called_once_with(["US stocks surge", "Fed meeting"])
