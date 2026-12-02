"""学术检索接口：把 PubMed / arXiv / Crossref 接进应用。

此前 `connectors/academic/*` 是**孤岛代码**——没有任何模块 import 它，
所以"搜论文"一直是空谈。这里把它变成真实能力：

  POST /v1/academic/search    多源检索（逐源降级，错误逐源返回）
  GET  /v1/academic/citation  按 id 导出引用（bibtex/apa/ieee/mla）

融合/归一化逻辑在 `services/academic_search.py`，与运行流程共用同一套。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from ..errors import err
from ..security import Principal, current_principal
from ..services.academic_search import SUPPORTED, search_all

router = APIRouter(prefix="/v1/academic", tags=["academic"])


class SearchIn(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    sources: list[str] | None = None
    limit: int = Field(default=5, ge=1, le=20)


@router.post("/search")
def search(body: SearchIn, principal: Principal = Depends(current_principal)) -> dict[str, Any]:
    wanted = [s.lower() for s in (body.sources or SUPPORTED)]
    unknown = [s for s in wanted if s not in SUPPORTED]
    if unknown:
        raise err("CONFLICT", f"不支持的来源 {unknown}；可用：{list(SUPPORTED)}")
    return search_all(body.query, wanted, body.limit)


@router.get("/citation")
def citation(
    source: str = Query(..., description="pubmed | arxiv | crossref"),
    ident: str = Query(..., description="pubmed_id / arxiv_id / doi"),
    fmt: str = Query("bibtex", alias="format", description="bibtex | apa | ieee | mla"),
    principal: Principal = Depends(current_principal),
) -> dict[str, Any]:
    source = source.lower()
    if source not in SUPPORTED:
        raise err("CONFLICT", f"不支持的来源 {source}")

    try:
        if source == "pubmed":
            from connectors.academic.pubmed import PubMedConnector

            text = PubMedConnector().export_citation(ident, fmt)
        elif source == "arxiv":
            from connectors.academic.arxiv import ArcticXivConnector

            text = ArcticXivConnector().get_citation(ident, fmt)
        else:
            from connectors.academic.crossref import CrossrefConnector

            text = CrossrefConnector().get_citation(ident, fmt)
    except Exception as exc:
        raise err("INTERNAL", f"引用导出失败：{type(exc).__name__}") from exc

    if not text:
        raise err("NOT_FOUND", "未取到该条目的元数据")
    return {"source": source, "id": ident, "format": fmt, "citation": text}
