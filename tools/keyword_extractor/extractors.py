"""关键词提取器实现 - RQ-02

基于 TF-IDF 和 KeyBERT 算法实现多语言关键词提取。
"""
from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections import Counter
from typing import Any, Optional

# 可选依赖导入
try:
    import numpy as np
    HAS_NUMPY = True
except ImportError:
    HAS_NUMPY = False

try:
    from bs4 import BeautifulSoup
    HAS_BS4 = True
except ImportError:
    HAS_BS4 = False

try:
    from sklearn.feature_extraction.text import TfidfVectorizer
    HAS_SKLEARN = True
except ImportError:
    HAS_SKLEARN = False

try:
    from keybert import KeyBERT
    HAS_KEYBERT = True
except ImportError:
    HAS_KEYBERT = False

class BaseKeywordExtractor(ABC):
    """关键词提取器基类"""

    @abstractmethod
    def extract(self, text: str, top_n: int = 10, language: str = 'en') -> list[dict]:
        """提取关键词

        Args:
            text: 输入文本
            top_n: 返回前多少个关键词
            language: 语言代码 (en, zh)

        Returns:
            [{'keyword': str, 'score': float}, ...]
        """
        pass

    def clean_text(self, text: str) -> str:
        """清理文本"""
        if HAS_BS4:
            try:
                soup = BeautifulSoup(text, "html.parser")
                text = soup.get_text(separator=' ', strip=True)
                return re.sub(r'\s+', ' ', text.strip())
            except Exception:
                pass
        return re.sub(r'\s+', ' ', text.strip())


class TFIDFExtractor(BaseKeywordExtractor):
    """TF-IDF关键词提取器

    基于scikit-learn的TF-IDF算法，支持多语言。
    """

    def __init__(self):
        super().__init__()
        if not (HAS_NUMPY and HAS_SKLEARN):
            raise ImportError("TFIDFExtractor requires numpy and scikit-learn")

        # 根据语言选择不同的停用词
        self.stop_words_map = {
            'en': 'english',
            'zh': None,  # 中文需要特殊处理
        }

    def _tokenize_chinese(self, text: str) -> list[str]:
        """简单的中文分词 - 可替换为jieba等"""
        # 简单的按字切分，生产环境应该用jieba等中文分词库
        return list(text.replace(' ', '').replace('\n', ''))

    def _clean_text(self, text: str, language: str) -> str:
        """清理文本"""
        if language == 'zh':
            return re.sub(r'[\s提问]', '', text)
        return self.clean_text(text)

    def extract(self, text: str, top_n: int = 10, language: str = 'en') -> list[dict]:
        """
        Args:
            text: 输入文本
            top_n: 返回前多少个关键词
            language: 语言代码，'en' 或 'zh'

        Returns:
            [
                {"keyword": "tensorflow", "score": 0.95},
                ...
            ]
        """
        clean_text = self._clean_text(text, language)

        if not clean_text.strip():
            return []

        # 使用 unigram + bigram
        vectorizer = TfidfVectorizer(
            analyzer='word',
            min_df=1,
            max_df=1.0,  # 单个文档情况：max_df=1 表示 100%
            ngram_range=(1, 1),
            stop_words=self.stop_words_map.get(language, None),
            max_features=100,
        )

        tfidf_matrix = vectorizer.fit_transform([clean_text])
        feature_names = vectorizer.get_feature_names_out()

        if len(feature_names) == 0:
            return []

        # 获取每个feature的tfidf分数
        scores = np.asarray(tfidf_matrix.mean(axis=0)).flatten()

        # 过滤掉score为0的
        feature_score_pairs = [
            (name, vol) for name, vol in zip(feature_names, scores)
            if vol > 0
        ]

        # 按分数降序排序
        feature_score_pairs.sort(key=lambda x: x[1], reverse=True)

        return [
            {"keyword": name, "score": round(float(score), 4)}
            for name, score in feature_score_pairs[:top_n]
        ]


class KeybertExtractor(BaseKeywordExtractor):
    """KeyBERT关键词提取器

    基于BERT的关键词提取，支持多语言。
    """

    def __init__(self, model: str = "all-MiniLM-L6-v2"):
        super().__init__()
        if not HAS_KEYBERT:
            raise ImportError("KeybertExtractor requires keybert")

        try:
            self.kw_model = KeyBERT(model=model)
        except Exception:
            # 如果模型加载失败，回退到TF-IDF
            raise ImportError(f"KeyBERT model {model} failed to load")

    def extract(self, text: str, top_n: int = 10, language: str = 'en') -> list[dict]:
        """
        Args:
            text: 输入文本
            top_n: 返回前多少个关键词
            language: 语言代码，'en' 或 'zh'

        Returns:
            [
                {"keyword": "tensorflow", "score": 0.95},
                ...
            ]
        """
        clean_text = self._clean_text(text, language)

        if not clean_text.strip():
            return []

        # 先获取候选关键词
        result = self.kw_model.extract(keyphrase_count=top_n, text=clean_text)

        return [
            {"keyword": keyword, "score": float(score) if score is not None else 0.0}
            for keyword, score in result
        ]


class KeywordExtractorFactory:
    """关键词提取器工厂"""

    @classmethod
    def create(cls, method: str = "tfidf") -> BaseKeywordExtractor:
        """创建关键词提取器

        Args:
            method: 提取方法
                - "tfidf": TF-IDF方法
                - "keybert": KeyBERT方法

        Returns:
            BaseKeywordExtractor实例
        """
        if method == "tfidf":
            return TFIDFExtractor()
        elif method == "keybert":
            return KeybertExtractor()
        else:
            raise ValueError(f"Unknown extraction method: {method}")
