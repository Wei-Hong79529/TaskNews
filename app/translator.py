"""
翻譯服務模組 (Translation Service Module)
採用策略模式：
  1. 優先使用 Google Cloud Translation API v2（GCP 每月 50 萬字元免費，支援批次翻譯、
     在 Cloud Run 上可透過 Service Account 自動驗證，無需 API Key，不觸發爬蟲限流）。
  2. 若環境未啟用 GCP 憑證或呼叫失敗，自動優雅降級至強化版免費 Web 翻譯，
     並嚴格過濾錯誤頁面／配額警告文字，絕不將錯誤訊息誤當標題推播。
"""

import html
import logging
import os
import re
from abc import ABC, abstractmethod
from typing import List, Optional

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

# 錯誤回應特徵關鍵字（全部小寫比對，涵蓋直引號與彎引號）
TRANSLATION_ERROR_KEYWORDS = (
    "error 500",
    "server error",
    "that's an error",
    "that’s an error",
    "too many requests",
    "error 403",
    "error 404",
    "mymemory warning",
    "you used all available free translations",
    "invalid language pair",
    "query length limit exceeded",
    "<!doctype html",
    "<html",
)

# 預設瀏覽器 User-Agent
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


def is_valid_translation(translated: Optional[str], original: str) -> bool:
    """檢查翻譯結果是否有效，排除空白、HTML 錯誤頁面與配額警告文字。"""
    if not translated or not translated.strip():
        return False

    lowered = translated.strip().lower()
    if any(kw in lowered for kw in TRANSLATION_ERROR_KEYWORDS):
        return False

    # 異常膨脹保護（例如誤抓整個網頁或錯誤訊息）
    if len(translated) > max(len(original) * 5, 300):
        return False

    return True


def clean_text(text: str) -> str:
    """還原 HTML 實體並整理多餘空白換行。"""
    if not text:
        return ""
    unescaped = html.unescape(text)
    return re.sub(r"\s+", " ", unescaped).strip()


class BaseTranslator(ABC):
    """翻譯器抽象基類"""

    @abstractmethod
    def translate_batch(self, texts: List[str], target: str = "zh-TW") -> List[str]:
        """批次翻譯文字列表，回傳與輸入等長的翻譯結果列表。"""
        pass

    def translate(self, text: str, target: str = "zh-TW") -> str:
        """單筆翻譯便利方法。"""
        if not text or not text.strip():
            return text
        return self.translate_batch([text], target=target)[0]


class GoogleCloudTranslator(BaseTranslator):
    """
    Google Cloud Translation API v2 翻譯器（支援批次翻譯）。

    認證順序：
      1. 環境變數 GOOGLE_TRANSLATE_API_KEY（選填，本地測試或 API Key 模式）
      2. Google Application Default Credentials (ADC) — 在 Cloud Run 上會自動透過
         服務帳戶取得 OAuth2 Access Token，無需額外設定金鑰。
    """

    ENDPOINT = "https://translation.googleapis.com/language/translate/v2"
    SCOPES = ("https://www.googleapis.com/auth/cloud-translation",)
    MAX_BATCH_SIZE = 100

    def __init__(self, api_key: Optional[str] = None, timeout: int = 15):
        self.api_key = api_key if api_key is not None else os.getenv("GOOGLE_TRANSLATE_API_KEY")
        self.timeout = timeout
        self._credentials = None
        self._adc_checked = False
        self._adc_available = False

    def _get_access_token(self) -> Optional[str]:
        """透過 google-auth 取得或刷新 ADC OAuth2 Access Token。"""
        try:
            import google.auth
            import google.auth.transport.requests

            if not self._adc_checked:
                self._adc_checked = True
                try:
                    self._credentials, _ = google.auth.default(scopes=list(self.SCOPES))
                    self._adc_available = self._credentials is not None
                except Exception as e:
                    logger.info(f"未偵測到 GCP ADC 憑證，將跳過 Cloud Translation API ({e})")
                    self._adc_available = False
                    return None

            if not self._adc_available or self._credentials is None:
                return None

            if not self._credentials.valid or not self._credentials.token:
                auth_req = google.auth.transport.requests.Request()
                self._credentials.refresh(auth_req)

            return self._credentials.token
        except Exception as e:
            logger.warning(f"取得 GCP Access Token 失敗: {e}")
            return None

    def is_configured(self) -> bool:
        """檢查是否具備 API Key 或可用的 GCP 憑證。"""
        if self.api_key:
            return True
        return self._get_access_token() is not None

    def translate_batch(self, texts: List[str], target: str = "zh-TW") -> List[str]:
        if not texts:
            return []

        headers = {"Content-Type": "application/json"}
        params = {}

        if self.api_key:
            params["key"] = self.api_key
        else:
            token = self._get_access_token()
            if not token:
                raise RuntimeError("Google Cloud Translation 憑證不可用")
            headers["Authorization"] = f"Bearer {token}"

        cleaned_inputs = [clean_text(t) for t in texts]
        results: List[str] = []

        for i in range(0, len(cleaned_inputs), self.MAX_BATCH_SIZE):
            batch = cleaned_inputs[i : i + self.MAX_BATCH_SIZE]
            payload = {
                "q": batch,
                "target": target,
                "format": "text",  # 回傳純文字，避免 HTML entity 二次轉義
            }
            resp = requests.post(
                self.ENDPOINT,
                params=params,
                headers=headers,
                json=payload,
                timeout=self.timeout,
            )
            if resp.status_code != 200:
                raise RuntimeError(
                    f"Cloud Translation API 回傳錯誤 HTTP {resp.status_code}: {resp.text[:300]}"
                )

            data = resp.json()
            translations = data.get("data", {}).get("translations", [])
            if len(translations) != len(batch):
                raise RuntimeError(
                    f"Cloud Translation API 回傳筆數不符 (預期 {len(batch)}，實際 {len(translations)})"
                )

            for orig, item in zip(batch, translations):
                translated = clean_text(item.get("translatedText", ""))
                if is_valid_translation(translated, orig):
                    results.append(translated)
                else:
                    results.append(orig)

        return results


class FreeWebTranslator(BaseTranslator):
    """
    免費備援翻譯器（不依賴 GCP 憑證）。
    使用批次合併請求減少呼叫次數，並嚴格驗證結果避免輸出錯誤訊息。
    """

    BATCH_URL = "https://translate.googleapis.com/translate_a/single"
    MOBILE_URL = "https://translate.google.com/m"
    MAX_BATCH_CHARS = 1500

    def __init__(self, timeout: int = 10):
        self.timeout = timeout
        self.headers = {"User-Agent": DEFAULT_USER_AGENT}

    def _translate_single_api(self, text: str, target: str) -> Optional[str]:
        """呼叫公開的 translate_a/single 端點翻譯單段文字。"""
        params = {
            "client": "gtx",
            "sl": "auto",
            "tl": target,
            "dt": "t",
            "q": text,
        }
        resp = requests.get(
            self.BATCH_URL, params=params, headers=self.headers, timeout=self.timeout
        )
        if resp.status_code != 200:
            return None

        data = resp.json()
        if not data or not isinstance(data, list) or not data[0]:
            return None

        translated = "".join(
            segment[0] for segment in data[0] if segment and isinstance(segment[0], str)
        ).strip()
        return clean_text(translated) if is_valid_translation(translated, text) else None

    def _translate_mobile_web(self, text: str, target: str) -> Optional[str]:
        """備用方案：透過行動版網頁端點翻譯單筆文字。"""
        params = {"sl": "auto", "tl": target, "q": text}
        resp = requests.get(
            self.MOBILE_URL, params=params, headers=self.headers, timeout=self.timeout
        )
        if resp.status_code != 200:
            return None

        soup = BeautifulSoup(resp.text, "html.parser")
        elem = soup.find("div", {"class": "result-container"})
        if not elem:
            return None

        translated = clean_text(elem.get_text())
        return translated if is_valid_translation(translated, text) else None

    def _translate_chunk_gtx(self, batch: List[str], target: str) -> Optional[List[str]]:
        """將多筆標題用換行合併送給 gtx 端點，降低請求次數與限流機率。"""
        joined = "\n".join(batch)
        params = {
            "client": "gtx",
            "sl": "auto",
            "tl": target,
            "dt": "t",
            "q": joined,
        }
        resp = requests.get(
            self.BATCH_URL, params=params, headers=self.headers, timeout=self.timeout
        )
        if resp.status_code != 200:
            return None

        data = resp.json()
        if not data or not isinstance(data, list) or not data[0]:
            return None

        raw_joined = "".join(
            segment[0] for segment in data[0] if segment and isinstance(segment[0], str)
        )
        lines = [clean_text(line) for line in raw_joined.splitlines() if line.strip()]
        if len(lines) != len(batch):
            return None

        if all(is_valid_translation(t, o) for t, o in zip(lines, batch)):
            return lines
        return None

    def translate_batch(self, texts: List[str], target: str = "zh-TW") -> List[str]:
        if not texts:
            return []

        cleaned = [clean_text(t) for t in texts]

        # 1. 先嘗試將標題分批以換行合併送給 gtx（最少請求數）
        batched_results: List[str] = []
        batch_ok = True
        current_chunk: List[str] = []
        current_len = 0

        chunks: List[List[str]] = []
        for t in cleaned:
            if current_chunk and current_len + len(t) + 1 > self.MAX_BATCH_CHARS:
                chunks.append(current_chunk)
                current_chunk = [t]
                current_len = len(t)
            else:
                current_chunk.append(t)
                current_len += len(t) + 1
        if current_chunk:
            chunks.append(current_chunk)

        for chunk in chunks:
            try:
                translated_chunk = self._translate_chunk_gtx(chunk, target)
                if translated_chunk:
                    batched_results.extend(translated_chunk)
                    continue
            except Exception as e:
                logger.debug(f"免費批次翻譯失敗 ({e})，改為逐筆翻譯")
            batch_ok = False
            break

        if batch_ok and len(batched_results) == len(cleaned):
            return batched_results

        # 2. 批次對齊失敗時，逐筆嘗試 gtx -> mobile web -> 原文降級
        results: List[str] = []
        for text in cleaned:
            if not text:
                results.append(text)
                continue
            translated = None
            try:
                translated = self._translate_single_api(text, target)
            except Exception as e:
                logger.debug(f"gtx 單筆翻譯失敗 ({e})")

            if not translated:
                try:
                    translated = self._translate_mobile_web(text, target)
                except Exception as e:
                    logger.debug(f"行動版 Web 翻譯失敗 ({e})")

            if translated:
                results.append(translated)
            else:
                logger.warning(f"所有翻譯方案均失敗，保留原始標題: {text}")
                results.append(text)

        return results


class FallbackTranslator(BaseTranslator):
    """
    組合翻譯器：
    優先使用 Google Cloud Translation API v2；若環境未設定憑證或請求失敗，
    自動無縫降級至 FreeWebTranslator。
    """

    def __init__(
        self,
        primary: Optional[BaseTranslator] = None,
        fallback: Optional[BaseTranslator] = None,
    ):
        self.primary = primary if primary is not None else GoogleCloudTranslator()
        self.fallback = fallback if fallback is not None else FreeWebTranslator()

    def translate_batch(self, texts: List[str], target: str = "zh-TW") -> List[str]:
        if not texts:
            return []

        # 優先嘗試 Google Cloud Translation API
        try:
            if not isinstance(self.primary, GoogleCloudTranslator) or self.primary.is_configured():
                translated = self.primary.translate_batch(texts, target=target)
                logger.info(f"🌐 Cloud Translation API 批次翻譯成功 ({len(translated)} 筆)")
                return translated
        except Exception as e:
            logger.warning(f"Cloud Translation API 翻譯失敗，降級至免費備援翻譯: {e}")

        # 備援方案
        try:
            return self.fallback.translate_batch(texts, target=target)
        except Exception as e:
            logger.error(f"備援翻譯也失敗，保留原始標題: {e}")
            return [clean_text(t) for t in texts]
