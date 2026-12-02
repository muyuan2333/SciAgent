"""关键词提取 API - RQ-02"""
from __future__ import annotations

from typing import Any

from .extractors import KeywordExtractorFactory


def keyword_extract(
    text: str,
    method: str = "tfidf",
    top_n: int = 10,
    language: str = "en"
) -> list[dict]:
    """关键词提取 API

    Args:
        text: 输入文本
        method: 提取方法
            - "tfidf": TF-IDF方法
            - "keybert": KeyBERT方法
        top_n: 返回前多少个关键词
        language: 语言代码，'en' 或 'zh'

    Returns:
        [
            {"keyword": "keyword", "score": 0.95},
            ...
        ]
    """
    if text is None or not isinstance(text, str):
        raise ValueError("text 必须是非空字符串")

    if top_n <= 0:
        raise ValueError("top_n 必须是正整数")

    if language not in ["en", "zh"]:
        raise ValueError("language 必须是 'en' 或 'zh'")

    extractor = KeywordExtractorFactory.create(method)
    return extractor.extract(text, top_n, language)
