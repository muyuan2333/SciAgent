"""关键词提取路由（契约 §5.6 扩展 - RQ-02）

E CTLLO场景：关键词提取、关键词分析
路径：/v1/tools/keywords
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request, HTTPException

from ..errors import err
from ..security import Principal, current_principal

from tools.keyword_extractor.schema import (
    KeywordExtractRequest,
    KeywordExtractResponse,
    KeywordExtractErrorResponse,
)
from tools.keyword_extractor.extractors import KeywordExtractorFactory

router = APIRouter(prefix="/v1/tools", tags=["tools", "keywords"])


def _svc(request: Request):
    """获取服务"""
    return request.app.state


@router.post("/keywords/extract", response_model=KeywordExtractResponse)
async def extract_keywords(
    body: KeywordExtractRequest,
    request: Request,
    principal: Principal = Depends(current_principal),
) -> Any:
    """提取关键词

    基于 TF-IDF 或 KeyBERT 算法提取文本中的关键词。

    请求：
        text: 待分析文本
        method: 提取方法 "tfidf" | "keybert"
        top_n: 返回关键词数量 1..50
        language: 语言 "en" | "zh"

    返回：
        [
            {"keyword": "keyword", "score": 0.92},
            ...
        ]
    """
    try:
        from tools.keyword_extractor.api import keyword_extract
        result = keyword_extract(
            text=body.text,
            method=body.method,
            top_n=body.top_n,
            language=body.language,
        )
        return KeywordExtractResponse(
            status="success",
            data=result
        )
    except ValueError as exc:
        return KeywordExtractErrorResponse(
            error="VALIDATION_ERROR",
            message=str(exc)
        )
    except ImportError as exc:
        return KeywordExtractErrorResponse(
            error="MISSING_DEPS",
            message=f"缺少必要依赖：{str(exc)}"
        )
    except Exception as exc:
        request.state.audit.record_internal_error(
            request.state.trace_id,
            "keywords.extract",
            f"关键词提取失败：{str(exc)}"
        )
        return KeywordExtractErrorResponse(
            error="INTERNAL_ERROR",
            message="关键词提取服务内部错误"
        )


def _probe_tfidf() -> tuple[bool, str]:
    """真跑一次最小提取，确认核心方法可用（不再写死 healthy）。

    依赖缺失（numpy / scikit-learn 未装）、导入失败、返回结构异常，一律如实上报。
    """
    try:
        from tools.keyword_extractor.api import keyword_extract
        result = keyword_extract(
            text="健康检查 关键词 提取", method="tfidf", top_n=1, language="zh")
        if not isinstance(result, list):
            return False, "提取返回结构异常（不是 list）"
        return True, ""
    except ImportError as exc:
        return False, f"缺少依赖：{exc}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _probe_keybert() -> tuple[bool, str]:
    """只查依赖是否安装，不实例化模型。

    KeyBERT 构造时会加载 / 下载 all-MiniLM-L6-v2，健康检查里做这件事
    既慢又可能触发外网，因此这里明确标注「仅依赖检查」，不冒充已验证可用。
    """
    try:
        from tools.keyword_extractor import extractors
        if getattr(extractors, "HAS_KEYBERT", False):
            return True, "依赖已安装；未加载模型，未验证推理"
        return False, "未安装 keybert 依赖"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


@router.get("/keywords/status")
async def keywords_status(
    request: Request,
    principal: Principal = Depends(current_principal),
) -> Any:
    """关键词提取服务状态：真探测，失败如实返回 unavailable。

    核心方法 tfidf 可用才算 healthy；keybert 是可选增强，只报告依赖状态。
    """
    tfidf_ok, tfidf_err = _probe_tfidf()
    keybert_ok, keybert_note = _probe_keybert()
    detail: dict[str, str] = {"keybert": keybert_note}
    if tfidf_err:
        detail["tfidf"] = tfidf_err[:200]
    return {
        "status": "healthy" if tfidf_ok else "unavailable",
        "version": "1.0.0",
        "methods": {"tfidf": tfidf_ok, "keybert": keybert_ok},
        "detail": detail,
        "probe": "tfidf=真实最小提取；keybert=仅依赖检查，不加载模型",
    }
