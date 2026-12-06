"""
新聞抓取策略模組 (News Scraper Module)
使用策略模式 (Strategy Pattern)，方便未來新增新聞來源。
遵循 SOLID 原則中的「開放封閉原則 (OCP)」：只需繼承 NewsScraper 即可新增來源，無需修改現有邏輯。
"""

import logging
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional

import feedparser
import requests

from app.translator import (
    BaseTranslator,
    DEFAULT_USER_AGENT,
    FallbackTranslator,
    clean_text,
)

# 設定模組級別的 logger
logger = logging.getLogger(__name__)

# 模組級預設翻譯器（優先使用 Google Cloud Translation API，失敗時自動降級）
default_translator: BaseTranslator = FallbackTranslator()

# RSS HTTP 請求設定
RSS_REQUEST_TIMEOUT = 10
RSS_HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "application/rss+xml, application/xml, application/atom+xml, text/xml;q=0.9, */*;q=0.8",
}


class NewsScraper(ABC):
    """新聞抓取器抽象基類 (Abstract Base Class)"""

    @abstractmethod
    def fetch(self) -> List[Dict[str, str]]:
        """抓取新聞列表，回傳格式為 [{"title": "...", "link": "...", "source": "..."}]"""
        pass


class RSSScraper(NewsScraper):
    """
    RSS Feed 抓取器
    透過 requests (含 timeout 與 User-Agent) 抓取後交由 feedparser 解析，
    並支援批次翻譯標題為繁體中文。
    """

    def __init__(
        self,
        url: str,
        limit: int = 10,
        translate_to_zh: bool = False,
        name: str = "",
        translator: Optional[BaseTranslator] = None,
    ):
        """
        Args:
            url: RSS Feed 的 URL
            limit: 最多回傳的新聞數量 (預設 10 筆)
            translate_to_zh: 是否將標題翻譯為繁體中文 (預設 False)
            name: 新聞來源名稱（選填，將顯示在推播中）
            translator: 自訂翻譯器實例（未提供時使用模組預設翻譯器）
        """
        self.url = url
        self.limit = limit
        self.translate_to_zh = translate_to_zh
        self.name = name
        self._translator = translator

    @property
    def translator(self) -> BaseTranslator:
        return self._translator if self._translator is not None else default_translator

    def _translate_title(self, title: str) -> str:
        """將單筆標題翻譯為繁體中文（保留向後相容介面）。"""
        if not title or not title.strip():
            return title
        return self.translator.translate(title)

    def fetch_raw(self) -> List[Dict[str, str]]:
        """
        僅抓取並解析 RSS Feed，不進行翻譯。
        若解析或網路請求失敗，記錄日誌並回傳空列表（優雅降級）。
        """
        try:
            logger.info(f"正在抓取 RSS Feed: {self.url}")
            resp = requests.get(
                self.url,
                headers=RSS_HEADERS,
                timeout=RSS_REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)

            if feed.bozo and feed.bozo_exception:
                logger.warning(f"RSS Feed 解析遇到問題 ({self.url}): {feed.bozo_exception}")

            if not feed.entries:
                logger.warning(f"RSS Feed 沒有任何新聞條目: {self.url}")
                return []

            results: List[Dict[str, str]] = []
            is_google_news_rss = self.url.startswith("https://news.google.com/rss/")
            for entry in feed.entries[: self.limit]:
                raw_title = getattr(entry, "title", "無標題")
                title = clean_text(raw_title) or "無標題"
                # Google News RSS 標題尾端常附帶 " - 媒體名稱"，去除以避免與來源標籤重複
                if is_google_news_rss and " - " in title:
                    title = title.rsplit(" - ", 1)[0].strip() or title
                link = getattr(entry, "link", "#") or "#"

                article: Dict[str, str] = {"title": title, "link": link}
                if self.name:
                    article["source"] = self.name
                results.append(article)

            logger.info(f"成功從 {self.name or self.url} 抓取到 {len(results)} 筆新聞")
            return results

        except Exception as e:
            logger.error(f"抓取 RSS Feed 失敗 ({self.url}): {e}")
            return []

    def fetch(self) -> List[Dict[str, str]]:
        """解析 RSS Feed，若啟用翻譯則一次性批次翻譯後回傳。"""
        results = self.fetch_raw()
        if results and self.translate_to_zh:
            titles = [a["title"] for a in results]
            translated_titles = self.translator.translate_batch(titles)
            for article, zh_title in zip(results, translated_titles):
                article["title"] = zh_title
        return results


class MultiRSSScraper(NewsScraper):
    """
    多來源 RSS Feed 抓取器
    並行從多個 RSS 來源各抓取 N 筆新聞，先去重並截斷至上限，
    最後才對最終要推播的標題進行一次性批次翻譯（節省額度與時間）。
    """

    def __init__(
        self,
        sources: List[Dict],
        total_limit: int = 10,
        translate_to_zh: bool = False,
        translator: Optional[BaseTranslator] = None,
    ):
        """
        Args:
            sources: RSS 來源清單，格式為 [{"url": "...", "limit": N, "name": "來源名稱"}]
            total_limit: 最終回傳的新聞總數上限
            translate_to_zh: 是否將標題翻譯為繁體中文 (預設 False)
            translator: 自訂翻譯器實例
        """
        self.sources = sources
        self.total_limit = total_limit
        self.translate_to_zh = translate_to_zh
        self._translator = translator

    @property
    def translator(self) -> BaseTranslator:
        return self._translator if self._translator is not None else default_translator

    def fetch_raw_with_flags(self) -> List[tuple]:
        """
        並行抓取所有子來源並去重截斷，回傳 [(article_dict, should_translate), ...]，
        保留原本 sources 的順序。
        """
        if not self.sources:
            return []

        source_results: Dict[int, List[tuple]] = {}

        def _fetch_one(idx: int, source: Dict) -> tuple:
            should_translate = source.get("translate_to_zh", self.translate_to_zh)
            scraper = RSSScraper(
                url=source["url"],
                limit=source.get("limit", 5),
                translate_to_zh=False,
                name=source.get("name", ""),
                translator=self._translator,
            )
            articles = scraper.fetch_raw()
            return idx, [(article, should_translate) for article in articles]

        max_workers = min(len(self.sources), 6)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [
                executor.submit(_fetch_one, idx, src)
                for idx, src in enumerate(self.sources)
            ]
            for future in as_completed(futures):
                try:
                    idx, items = future.result()
                    source_results[idx] = items
                except Exception as e:
                    logger.error(f"子來源抓取例外: {e}")

        merged: List[tuple] = []
        seen_titles = set()
        for idx in range(len(self.sources)):
            for article, should_translate in source_results.get(idx, []):
                key = article["title"].lower()
                if key not in seen_titles:
                    seen_titles.add(key)
                    merged.append((article, should_translate))

        logger.info(f"多來源彙整完成，共取得 {len(merged)} 筆不重複新聞（取前 {self.total_limit} 筆）")
        return merged[: self.total_limit]

    def fetch(self) -> List[Dict[str, str]]:
        """並行抓取、去重截斷後，對需要翻譯的新聞進行一次性批次翻譯。"""
        items = self.fetch_raw_with_flags()
        if not items:
            return []

        indices_to_translate = [i for i, (_, flag) in enumerate(items) if flag]
        if indices_to_translate:
            titles = [items[i][0]["title"] for i in indices_to_translate]
            translated = self.translator.translate_batch(titles)
            for idx, zh_title in zip(indices_to_translate, translated):
                items[idx][0]["title"] = zh_title

        return [article for article, _ in items]


def fetch_all_news(
    news_sources: Dict[str, NewsScraper],
    translator: Optional[BaseTranslator] = None,
) -> Dict[str, List[Dict[str, str]]]:
    """
    並行抓取所有分類的新聞，並將所有需要翻譯的外文標題彙整為「單次批次翻譯」呼叫。
    相較於逐條翻譯，大幅減少翻譯 API 呼叫次數與總執行時間。
    """
    active_translator = translator if translator is not None else default_translator
    categories = list(news_sources.keys())
    raw_by_category: Dict[str, List[tuple]] = {cat: [] for cat in categories}

    def _fetch_category(category: str, scraper: NewsScraper) -> tuple:
        logger.info(f"📡 正在抓取分類: {category}")
        if isinstance(scraper, MultiRSSScraper):
            items = scraper.fetch_raw_with_flags()
        elif isinstance(scraper, RSSScraper):
            articles = scraper.fetch_raw()
            items = [(a, scraper.translate_to_zh) for a in articles]
        else:
            # 支援其他自訂 NewsScraper 子類（直接呼叫 fetch，不再重複翻譯）
            articles = scraper.fetch()
            items = [(a, False) for a in articles]
        logger.info(f"   → {category} 取得 {len(items)} 筆新聞")
        return category, items

    max_workers = min(len(news_sources), 5) or 1
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [
            executor.submit(_fetch_category, cat, scraper)
            for cat, scraper in news_sources.items()
        ]
        for future in as_completed(futures):
            try:
                category, items = future.result()
                raw_by_category[category] = items
            except Exception as e:
                logger.error(f"分類抓取失敗: {e}")

    # 收集所有分類中需要翻譯的標題，一次批次翻譯
    targets: List[Dict[str, str]] = []
    for cat in categories:
        for article, should_translate in raw_by_category[cat]:
            if should_translate:
                targets.append(article)

    if targets:
        titles_to_translate = [a["title"] for a in targets]
        logger.info(f"🔤 開始一次性批次翻譯共 {len(titles_to_translate)} 筆外文新聞標題...")
        translated_titles = active_translator.translate_batch(titles_to_translate)
        for article, zh_title in zip(targets, translated_titles):
            article["title"] = zh_title

    return {
        cat: [article for article, _ in raw_by_category[cat]]
        for cat in categories
    }


# ==========================================
# 預設新聞來源設定
# ==========================================
# 使用官方 RSS Feed 作為資料來源，遵循各網站的 robots.txt 規範
NEWS_SOURCES: Dict[str, NewsScraper] = {
    "🇹🇼 台灣新聞 TOP 10": MultiRSSScraper(
        sources=[
            {"url": "https://feeds.feedburner.com/rsscna/politics", "limit": 5, "name": "中央通訊社"},
            {"url": "https://news.pts.org.tw/xml/newsfeed.xml", "limit": 5, "name": "公視新聞"},
        ],
        total_limit=10,
        translate_to_zh=False,
    ),
    "🇯🇵 日本新聞 TOP 10": MultiRSSScraper(
        sources=[
            {"url": "https://www.nhk.or.jp/rss/news/cat0.xml", "limit": 5, "name": "NHK NEWS WEB"},
            {
                "url": "https://news.google.com/rss/search?q=site:nikkei.com+when:2d&hl=ja&gl=JP&ceid=JP:ja",
                "limit": 5,
                "name": "日本經濟新聞",
            },
        ],
        total_limit=10,
        translate_to_zh=True,
    ),
    "🇺🇸 美國新聞 TOP 10": MultiRSSScraper(
        sources=[
            {
                "url": "https://news.google.com/rss/search?q=site:apnews.com+when:2d&hl=en-US&gl=US&ceid=US:en",
                "limit": 3,
                "name": "美聯社 AP",
            },
            {"url": "https://feeds.bloomberg.com/politics/news.rss", "limit": 3, "name": "Bloomberg"},
            {"url": "https://feeds.npr.org/1001/rss.xml", "limit": 2, "name": "NPR"},
            {"url": "https://www.pbs.org/newshour/feeds/rss/headlines", "limit": 2, "name": "PBS News"},
        ],
        total_limit=10,
        translate_to_zh=True,
    ),
    "🌏 東南亞新聞 TOP 10": MultiRSSScraper(
        sources=[
            {
                "url": "https://www.channelnewsasia.com/api/v1/rss-outbound-feed?_format=xml&category=6511",
                "limit": 3,
                "name": "CNA 亞洲新聞台",
            },
            {
                "url": "https://news.google.com/rss/search?q=site:zaobao.com.sg+when:2d&hl=zh-CN&gl=SG&ceid=SG:zh-Hans",
                "limit": 3,
                "name": "聯合早報",
            },
            {
                "url": "https://news.google.com/rss/search?q=site:benarnews.org+when:7d&hl=en&gl=SG&ceid=SG:en",
                "limit": 2,
                "name": "BenarNews",
            },
            {"url": "https://asia.nikkei.com/rss/feed/nar", "limit": 2, "name": "Nikkei Asia"},
        ],
        total_limit=10,
        translate_to_zh=True,
    ),
    "💰 國際財經新聞 TOP 10": RSSScraper(
        url="https://feeds.bloomberg.com/markets/news.rss",
        limit=10,
        translate_to_zh=True,
        name="Bloomberg Markets",
    ),
}
