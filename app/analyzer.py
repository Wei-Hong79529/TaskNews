"""
每日各國經濟股市現況與對台影響分析模組 (Daily Market & Taiwan Impact Analyzer)

功能：
  1. 透過 Yahoo Finance 公開行情介面並行抓取台灣、美國、日本、東南亞主要股市指數與匯率。
  2. 整合當日各國政經與國際財經新聞，產出獨立的「每日各國經濟股市現況與對台影響結論」報告。
  3. 雙引擎分析：
     - 若設定環境變數 GEMINI_API_KEY（Google AI Studio 免費額度即可），優先使用 Gemini 產出深度財經整合分析。
     - 若未設定或呼叫失敗，自動切換至內建數據規則引擎，依據實際漲跌幅與新聞關鍵議題生成結構化對台影響結論。
"""

import html
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import requests

from app.translator import DEFAULT_USER_AGENT
from app.utils import TAIPEI_TZ

logger = logging.getLogger(__name__)

# 要追蹤的全球主要指數與關鍵匯率（按區域分組）
MARKET_WATCHLIST: Dict[str, List[Tuple[str, str]]] = {
    "🇺🇸 美國市場": [
        ("^DJI", "道瓊工業"),
        ("^GSPC", "S&P 500"),
        ("^IXIC", "那斯達克"),
        ("^SOX", "費城半導體"),
    ],
    "🇯🇵 日本市場": [
        ("^N225", "日經 225"),
        ("JPY=X", "美元/日圓"),
    ],
    "🌏 東南亞市場": [
        ("^STI", "新加坡海峽時報"),
        ("^JKSE", "印尼雅加達綜合"),
        ("^KLSE", "馬來西亞富時綜合"),
    ],
    "🇹🇼 台灣市場": [
        ("^TWII", "台灣加權指數"),
        ("TWD=X", "美元/台幣"),
    ],
}

# 總經與產業關鍵議題偵測規則（供規則引擎分析新聞脈絡）
MACRO_THEMES: List[Tuple[str, Tuple[str, ...], str]] = [
    (
        "聯準會與利率政策",
        ("聯準會", "利率", "降息", "升息", "通膨", "cpi", "fed", "央行", "債券", "殖利率"),
        "美債殖利率與利率預期變化將直接牽動外資在台股的進出節奏與高估值科技股評價。",
    ),
    (
        "AI 與半導體供應鏈",
        ("ai", "人工智慧", "晶片", "半導體", "輝達", "nvidia", "台積電", "tsmc", "晶圓", "伺服器"),
        "全球 AI 資本支出與半導體需求仍是支撐台股電子權值股與晶圓代工／伺服器供應鏈的核心動能。",
    ),
    (
        "關稅與貿易政策",
        ("關稅", "貿易", "制裁", "出口管制", "晶片禁令", "tariff", "trade", "美中"),
        "美國關稅與貿易壁壘變動可能影響台灣出口接單，並加速台商在東南亞與美墨的產能分散配置。",
    ),
    (
        "匯率與資金動向",
        ("日圓", "美元", "匯率", "台幣", "外匯", "升值", "貶值", "日銀", "boj"),
        "美元與亞幣（特別是日圓與新台幣）波動將影響台灣科技與傳產出口商的匯兌損益與外資熱錢流向。",
    ),
    (
        "能源與原物料價格",
        ("油價", "石油", "原油", "能源", "opec", "天然氣", "黃金", "大宗商品"),
        "國際油價與原物料波動會透過輸入性通膨影響台灣製造業成本及央行貨幣政策空間。",
    ),
]


class MarketDataFetcher:
    """從 Yahoo Finance 免費公開 Chart API 並行抓取全球主要指數與匯率。"""

    BASE_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"

    def __init__(self, timeout: int = 8):
        self.timeout = timeout
        self.headers = {"User-Agent": DEFAULT_USER_AGENT}

    def fetch_quote(self, symbol: str, name: str) -> Optional[Dict]:
        """抓取單一標的之最新報價與漲跌幅。"""
        try:
            resp = requests.get(
                self.BASE_URL.format(symbol=symbol),
                params={"interval": "1d", "range": "5d"},
                headers=self.headers,
                timeout=self.timeout,
            )
            if resp.status_code != 200:
                logger.warning(f"取得 {name} ({symbol}) 行情失敗: HTTP {resp.status_code}")
                return None

            data = resp.json()
            chart_results = data.get("chart", {}).get("result") or []
            if not chart_results:
                return None

            item = chart_results[0]
            meta = item.get("meta", {})
            closes = [
                c
                for c in (item.get("indicators", {}).get("quote", [{}])[0].get("close") or [])
                if c is not None
            ]

            price = meta.get("regularMarketPrice")
            if price is None and closes:
                price = closes[-1]

            prev_close = meta.get("chartPreviousClose") or meta.get("previousClose")
            if len(closes) >= 2:
                # 若 range=5d 的 chartPreviousClose 是 5 日前收盤，優先用倒數第二筆作為前一日收盤
                prev_close = closes[-2]
                if price is None:
                    price = closes[-1]

            if price is None or not prev_close:
                return None

            change = price - prev_close
            change_pct = (change / prev_close) * 100.0
            return {
                "symbol": symbol,
                "name": name,
                "price": float(price),
                "prev_close": float(prev_close),
                "change": float(change),
                "change_pct": float(change_pct),
            }
        except Exception as e:
            logger.warning(f"抓取 {name} ({symbol}) 行情例外: {e}")
            return None

    def fetch_all(
        self, watchlist: Optional[Dict[str, List[Tuple[str, str]]]] = None
    ) -> Dict[str, List[Dict]]:
        """並行抓取所有區域的指數與匯率，並保持原始區域與標的順序。"""
        target_list = watchlist if watchlist is not None else MARKET_WATCHLIST
        tasks = [
            (region, idx, symbol, name)
            for region, items in target_list.items()
            for idx, (symbol, name) in enumerate(items)
        ]
        if not tasks:
            return {}

        collected: Dict[str, Dict[int, Dict]] = {region: {} for region in target_list}
        with ThreadPoolExecutor(max_workers=min(len(tasks), 8)) as executor:
            future_map = {
                executor.submit(self.fetch_quote, symbol, name): (region, idx)
                for region, idx, symbol, name in tasks
            }
            for future in as_completed(future_map):
                region, idx = future_map[future]
                quote = future.result()
                if quote:
                    collected[region][idx] = quote

        return {
            region: [collected[region][i] for i in sorted(collected[region].keys())]
            for region in target_list
        }


def _format_quote_line(quote: Dict) -> str:
    """將單筆指數／匯率格式化為易讀文字行。"""
    pct = quote["change_pct"]
    if pct > 0.05:
        icon = "🔺"
    elif pct < -0.05:
        icon = "🔻"
    else:
        icon = "➖"

    is_fx = quote["symbol"].endswith("=X")
    price_str = f"{quote['price']:.2f}" if is_fx else f"{quote['price']:,.2f}"
    sign = "+" if pct >= 0 else ""
    return f"  • {quote['name']}：{price_str} ({icon} {sign}{pct:.2f}%)"


def _format_market_snapshot_plain(market_data: Dict[str, List[Dict]]) -> str:
    """產出純文字版行情摘要（供 Gemini Prompt 使用）。"""
    lines = []
    for region, quotes in market_data.items():
        if not quotes:
            continue
        lines.append(region)
        for q in quotes:
            sign = "+" if q["change_pct"] >= 0 else ""
            lines.append(f"- {q['name']} ({q['symbol']}): {q['price']:.2f} ({sign}{q['change_pct']:.2f}%)")
    return "\n".join(lines) if lines else "（暫無即時行情數據）"


def _sanitize_telegram_html(text: str) -> str:
    """將模型輸出整理為 Telegram HTML 安全格式，避免未支援標籤導致發送失敗。"""
    # 先移除常見 markdown 粗體語法轉為 <b>
    cleaned = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    # 移除 markdown 標題符號
    cleaned = re.sub(r"^#{1,4}\s*", "", cleaned, flags=re.MULTILINE)
    # 僅保留 <b>, </b>, <i>, </i>，其餘尖括號做跳脫保護
    placeholders = {
        "<b>": "__TG_B_OPEN__",
        "</b>": "__TG_B_CLOSE__",
        "<i>": "__TG_I_OPEN__",
        "</i>": "__TG_I_CLOSE__",
    }
    for tag, token in placeholders.items():
        cleaned = cleaned.replace(tag, token)
    cleaned = html.escape(cleaned)
    for tag, token in placeholders.items():
        cleaned = cleaned.replace(token, tag)
    return cleaned.strip()


class DailyEconomyAnalyzer:
    """
    整合全球主要股市行情與各國新聞，產出獨立的「每日各國經濟股市現況與對台影響分析」。
    """

    GEMINI_ENDPOINT = (
        "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    )

    def __init__(
        self,
        market_fetcher: Optional[MarketDataFetcher] = None,
        gemini_api_key: Optional[str] = None,
        gemini_model: Optional[str] = None,
        timeout: int = 25,
    ):
        self.market_fetcher = market_fetcher if market_fetcher is not None else MarketDataFetcher()
        self.gemini_api_key = (
            gemini_api_key if gemini_api_key is not None else os.getenv("GEMINI_API_KEY", "").strip()
        )
        self.gemini_model = (
            gemini_model
            if gemini_model is not None
            else os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
        )
        self.timeout = timeout

    def _build_gemini_prompt(
        self, news_data: Dict[str, List[Dict[str, str]]], market_data: Dict[str, List[Dict]]
    ) -> str:
        news_lines = []
        for category, articles in news_data.items():
            if not articles:
                continue
            news_lines.append(f"[{category}]")
            for a in articles[:8]:
                src = f"({a['source']})" if a.get("source") else ""
                news_lines.append(f"- {a.get('title', '')} {src}".strip())

        market_text = _format_market_snapshot_plain(market_data)
        news_text = "\n".join(news_lines) if news_lines else "（無新聞資料）"

        return (
            "你是一位資深的台灣總體經濟與跨國股市分析師。請根據以下今日全球股市數據與各國新聞標題，"
            "用「繁體中文（台灣慣用語）」撰寫一份精煉、專業、好讀的每日經濟股市分析。\n\n"
            "輸出格式要求（請直接輸出正文，不要加開場白或免責聲明，總字數控制在 550~850 字以內，"
            "可使用 <b>粗體</b> 強調小標，不要使用 Markdown 表格或 # 標題）：\n"
            "1. <b>一、各國經濟與股市現況</b>\n"
            "   分別用 1~2 句精準總結：🇺🇸 美國、🇯🇵 日本、🌏 東南亞、🇹🇼 台灣 的股市表現與核心經濟訊號。\n"
            "2. <b>二、🇹🇼 對台灣的綜合影響結論</b>\n"
            "   列出 3~4 點具體結論，涵蓋：(1) 台股與半導體／AI 供應鏈連動、(2) 匯率與外資資金動向、"
            "(3) 出口貿易／東南亞供應鏈佈局與今日關鍵風險觀察。\n\n"
            f"=== 今日全球股市與匯率數據 ===\n{market_text}\n\n"
            f"=== 今日各國與財經新聞 ===\n{news_text}\n"
        )

    def _analyze_with_gemini(
        self, news_data: Dict[str, List[Dict[str, str]]], market_data: Dict[str, List[Dict]]
    ) -> Optional[str]:
        if not self.gemini_api_key:
            return None

        url = self.GEMINI_ENDPOINT.format(model=self.gemini_model)
        prompt = self._build_gemini_prompt(news_data, market_data)
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.3,
                "maxOutputTokens": 4096,
            },
        }
        try:
            resp = requests.post(
                url,
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": self.gemini_api_key,
                },
                json=payload,
                timeout=self.timeout,
            )
            if resp.status_code != 200:
                logger.warning(f"Gemini 分析失敗 HTTP {resp.status_code}: {resp.text[:200]}")
                return None

            data = resp.json()
            candidates = data.get("candidates") or []
            if not candidates:
                return None
            parts = candidates[0].get("content", {}).get("parts") or []
            text = "".join(
                p.get("text", "")
                for p in parts
                if isinstance(p, dict) and not p.get("thought")
            ).strip()
            if not text:
                return None

            logger.info(f"🤖 Gemini ({self.gemini_model}) 每日經濟股市分析產生成功")
            return _sanitize_telegram_html(text)
        except Exception as e:
            logger.warning(f"Gemini 分析呼叫例外，降級至內建分析引擎: {e}")
            return None

    def _build_rule_based_analysis(
        self, news_data: Dict[str, List[Dict[str, str]]], market_data: Dict[str, List[Dict]]
    ) -> str:
        """
        免 API Key 的結構化數據與新聞分析引擎：
        結合各國指數漲跌幅與當日新聞關鍵字，歸納對台灣的具體影響結論。
        """
        flat_quotes: Dict[str, Dict] = {
            q["symbol"]: q for quotes in market_data.values() for q in quotes
        }
        all_titles = " ".join(
            a.get("title", "") for articles in news_data.values() for a in articles
        )
        all_titles_lower = all_titles.lower()

        # 1. 各國股市趨勢短評
        region_summaries = ["<b>一、各國經濟與股市現況摘要</b>"]

        sox = flat_quotes.get("^SOX")
        ixic = flat_quotes.get("^IXIC")
        gspc = flat_quotes.get("^GSPC")
        if sox or ixic or gspc:
            ref = sox or ixic or gspc
            us_tone = "偏多走揚" if ref["change_pct"] >= 0.3 else ("震盪承壓" if ref["change_pct"] <= -0.3 else "高檔平盤整理")
            detail = f"費城半導體 {sox['change_pct']:+.2f}%" if sox else f"{ref['name']} {ref['change_pct']:+.2f}%"
            region_summaries.append(f"• <b>美國</b>：科技與大盤表現{us_tone}（{detail}），市場持續聚焦美國政策與企業財報動能。")

        n225 = flat_quotes.get("^N225")
        jpy = flat_quotes.get("JPY=X")
        if n225 or jpy:
            jp_parts = []
            if n225:
                jp_tone = "收紅走強" if n225["change_pct"] >= 0.3 else ("回檔修正" if n225["change_pct"] <= -0.3 else "窄幅整理")
                jp_parts.append(f"日經 225 {jp_tone} ({n225['change_pct']:+.2f}%)")
            if jpy:
                fx_dir = "日圓走貶" if jpy["change_pct"] > 0.1 else ("日圓升值" if jpy["change_pct"] < -0.1 else "日圓持穩")
                jp_parts.append(f"美元/日圓報 {jpy['price']:.2f}（{fx_dir}）")
            region_summaries.append(f"• <b>日本</b>：{'，'.join(jp_parts)}。")

        asean_quotes = market_data.get("🌏 東南亞市場", [])
        if asean_quotes:
            avg_asean = sum(q["change_pct"] for q in asean_quotes) / len(asean_quotes)
            asean_tone = "整體偏強" if avg_asean >= 0.2 else ("偏弱整理" if avg_asean <= -0.2 else "漲跌互見")
            region_summaries.append(f"• <b>東南亞</b>：東協主要股市{asean_tone}（平均 {avg_asean:+.2f}%），持續扮演全球供應鏈移轉與內需成長焦點。")

        twii = flat_quotes.get("^TWII")
        twd = flat_quotes.get("TWD=X")
        if twii or twd:
            tw_parts = []
            if twii:
                tw_parts.append(f"加權指數報 {twii['price']:,.2f} ({twii['change_pct']:+.2f}%)")
            if twd:
                tw_parts.append(f"美元/台幣報 {twd['price']:.2f} ({twd['change_pct']:+.2f}%)")
            region_summaries.append(f"• <b>台灣</b>：{'，'.join(tw_parts)}。")

        # 2. 對台灣的影響結論
        conclusions = ["", "<b>二、🇹🇼 對台灣的綜合影響結論</b>"]

        if sox:
            if sox["change_pct"] >= 1.0:
                conclusions.append(
                    f"1. <b>半導體與電子權值股偏多連動</b>：費城半導體大漲 {sox['change_pct']:+.2f}%，"
                    "有利台股晶圓代工、AI 伺服器與半導體設備族群開盤氣勢。"
                )
            elif sox["change_pct"] <= -1.0:
                conclusions.append(
                    f"1. <b>科技權值股短線承壓</b>：費城半導體下跌 {sox['change_pct']:+.2f}%，"
                    "需留意台股電子權值股與 AI 供應鏈短線獲利了結賣壓。"
                )
            else:
                conclusions.append(
                    f"1. <b>台股科技族群區間震盪</b>：費城半導體變動 {sox['change_pct']:+.2f}%，"
                    "台股預計偏向個股與題材表現，宜留意法人籌碼變化。"
                )
        else:
            conclusions.append(
                "1. <b>科技與出口連動</b>：建議持續追蹤美股科技與半導體指標，作為台股權值股走勢風向球。"
            )

        if twd:
            if twd["change_pct"] > 0.15:
                conclusions.append(
                    f"2. <b>匯率與外資動向</b>：美元/台幣走升至 {twd['price']:.2f}（新台幣偏貶），"
                    "有利台灣出口電子業匯兌表現，但需觀察外資是否出現階段性匯出壓力。"
                )
            elif twd["change_pct"] < -0.15:
                conclusions.append(
                    f"2. <b>匯率與外資動向</b>：美元/台幣回落至 {twd['price']:.2f}（新台幣偏升），"
                    "通常代表外資資金回流亞洲市場，有助支撐台股大型權值股買盤。"
                )
            else:
                conclusions.append(
                    f"2. <b>匯率與外資動向</b>：新台幣匯率區間持穩（美元/台幣 {twd['price']:.2f}），"
                    "匯市干擾有限，台股資金面回歸基本面與美股表現。"
                )

        # 偵測當日新聞出現的關鍵總經議題，補充最多 2 條對台影響結論
        next_num = 3 if twd else 2
        added_themes = 0
        for theme_name, keywords, impact in MACRO_THEMES:
            if any(kw in all_titles_lower for kw in keywords):
                conclusions.append(f"{next_num}. <b>今日焦點【{theme_name}】</b>：{impact}")
                next_num += 1
                added_themes += 1
                if added_themes >= 2:
                    break

        if added_themes == 0:
            conclusions.append(
                f"{next_num}. <b>區域供應鏈觀察</b>：日本與東南亞政經動向牽動台商海外設廠與區域貿易，建議搭配上方各國新聞追蹤政策變化。"
            )

        return "\n".join(region_summaries + conclusions)

    def generate_report(self, news_data: Dict[str, List[Dict[str, str]]]) -> str:
        """
        產生完整的獨立推播訊息：
        包含即時全球股市與匯率數據表 + 各國經濟現況 + 🇹🇼 對台灣的影響結論。
        """
        now = datetime.now(TAIPEI_TZ).strftime("%Y-%m-%d %H:%M")
        market_data = self.market_fetcher.fetch_all()

        lines = [f"📊 <b>每日各國經濟股市現況與對台影響分析 ({now})</b>", ""]

        # 區塊 A：各國主要指數與匯率即時行情
        has_any_quote = any(quotes for quotes in market_data.values())
        if has_any_quote:
            lines.append("━━━ 📈 各國股市與匯率行情 ━━━")
            for region, quotes in market_data.items():
                if not quotes:
                    continue
                lines.append(f"<b>{region}</b>")
                for quote in quotes:
                    lines.append(_format_quote_line(quote))
            lines.append("")

        # 區塊 B：整合經濟股市現況與對台影響結論（優先 Gemini，無 Key 時自動使用內建規則引擎）
        ai_analysis = self._analyze_with_gemini(news_data, market_data)
        if ai_analysis:
            lines.append(ai_analysis)
            lines.append("")
            lines.append("📌 本分析由系統整合全球即時股市數據與今日各國新聞，並透過 AI 輔助歸納（僅供資訊參考，非投資建議）。")
        else:
            lines.append(self._build_rule_based_analysis(news_data, market_data))
            lines.append("")
            lines.append("📌 本分析由系統整合全球即時股市數據與今日各國新聞自動彙整（僅供資訊參考，非投資建議）。")

        return "\n".join(lines)
