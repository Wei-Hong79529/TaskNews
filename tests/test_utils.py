"""
測試模組：工具函式 (Utils)
"""

from app.utils import format_news_report


class TestFormatNewsReport:
    """新聞報告格式化測試"""

    def test_format_with_data_and_source(self):
        """測試有新聞資料與來源標籤時的格式化"""
        data = {
            "台灣新聞": [
                {"title": "新聞標題 1", "link": "https://example.com/1", "source": "中央通訊社"},
                {"title": "新聞標題 <2>", "link": "https://example.com/2"},
            ]
        }
        result = format_news_report(data)
        assert "台灣新聞" in result
        assert "新聞標題 1" in result
        assert "<i>(中央通訊社)</i>" in result
        assert "新聞標題 &lt;2&gt;" in result
        assert "https://example.com/1" in result

    def test_format_with_empty_category(self):
        """測試空分類顯示警告"""
        data = {"空分類": []}
        result = format_news_report(data)
        assert "暫無新聞" in result

    def test_format_header(self):
        """測試報告標頭"""
        data = {}
        result = format_news_report(data)
        assert "每日新聞快報" in result
