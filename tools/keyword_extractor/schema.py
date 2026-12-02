"""关键词提取 Schema 定义 - RQ-02"""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator
from typing import Optional, List


class KeywordExtractRequest(BaseModel):
    """关键词提取请求模型

    Attributes:
        text: 待分析文本，必须非空
        method: 提取方法："tfidf" 或 "keybert"
        top_n: 返回关键词数量，正整数，默认 10
        language: 语言代码，"en" 或 "zh"，默认 "en"
    """
    text: str = Field(
        ..., min_length=1, max_length=10000,
        description="待提取关键词的文本内容"
    )
    method: str = Field(
        default="tfidf",
        description="提取方法：tfidf 或 keybert"
    )
    top_n: int = Field(
        default=10, ge=1, le=50,
        description="返回前 top_n 个关键词"
    )
    language: str = Field(
        default="en",
        description="文本语言：en=英语，zh=中文"
    )

    @field_validator('method')
    @classmethod
    def validate_method(cls, v: str) -> str:
        """验证方法"""
        allowed = ('tfidf', 'keybert')
        if v not in allowed:
            raise ValueError(f'method 必须是 {allowed} 之一')
        return v

    @field_validator('language')
    @classmethod
    def validate_language(cls, v: str) -> str:
        """验证语言"""
        allowed = ('en', 'zh')
        if v not in allowed:
            raise ValueError(f'language 必须是 {allowed} 之一')
        return v

    class Config:
        json_schema_extra = {
            "examples": [
                {
                    "text": "Keyword extraction is a technique used to identify the most important words or phrases in a text.",
                    "method": "tfidf",
                    "top_n": 10,
                    "language": "en"
                },
                {
                    "text": "自然环境是人类生存的基础，保护环境需要我们每个人的行动",
                    "method": "keybert",
                    "top_n": 5,
                    "language": "zh"
                }
            ]
        }


class KeywordResult(BaseModel):
    """关键词结果模型"""
    keyword: str = Field(..., description="关键词")
    score: float = Field(..., ge=0.0, le=1.0, description="关键词得分")


class KeywordExtractResponse(BaseModel):
    """关键词提取响应模型"""
    status: str = Field(..., description="状态：success 或 error")
    data: Optional[List[KeywordResult]] = Field(None, description="关键词列表")
    message: Optional[str] = Field(None, description="错误信息")

    class Config:
        schema_extra = {
            "examples": [
                {
                    "status": "success",
                    "data": [
                        {"keyword": " Keyword extraction", "score": 0.92},
                        {"keyword": " natural language processing", "score": 0.85},
                        {"keyword": " text analysis", "score": 0.78},
                    ]
                }
            ]
        }


class KeywordExtractErrorResponse(BaseModel):
    """关键词提取错误响应模型"""
    status: str = Field("error", description="状态：error")
    error: str = Field(..., description="错误类型")
    message: str = Field(..., description="错误详情")
