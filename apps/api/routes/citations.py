"""引用服务路由（契约 §5.3）：渲染 / 解析 / 样式清单。

铁律：
- render 只消费 works 表记录（结构化），不接受自由文本。
- 撤稿 work 渲染末尾追加 [撤稿]。
- resolve 无结果返回 []，不编造。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from ..errors import err
from ..security import Principal, current_principal
from kb.service.citation import CitationService, STYLES, style_for_journal

router = APIRouter(prefix="/v1/citations", tags=["citations"])


def _svc(request: Request):
    return request.app.state.citation


class RenderIn(BaseModel):
    style: str
    work_ids: list[int] = Field(min_length=1)
    locale: str = "zh"


class ResolveIn(BaseModel):
    hint: str = Field(min_length=1, max_length=512)
    limit: int = Field(default=10, ge=1, le=100)


@router.post("/render")
def render(body: RenderIn, request: Request,
           principal: Principal = Depends(current_principal)):
    if body.style not in STYLES:
        raise err("BAD_REQUEST",
                  f"不支持的样式 {body.style!r}，支持: {sorted(STYLES)}")
    svc = _svc(request)
    works = svc.literature.get_works_for_render(principal.tenant_id, body.work_ids)
    rendered = _CitationService.render(body.style, works, body.locale)
    return {"style": body.style, "locale": body.locale,
            "count": len(rendered), "citations": rendered}


@router.post("/resolve")
def resolve(body: ResolveIn, request: Request,
            principal: Principal = Depends(current_principal)):
    candidates = _svc(request).resolve(
        _svc(request).db, principal.tenant_id, body.hint)
    return {"hint": body.hint, "count": len(candidates), "candidates": candidates}


@router.get("/styles")
def list_styles():
    return [{"style": k, "name": v["name"], "desc": v["desc"]}
            for k, v in STYLES.items()]


@router.get("/journal-style")
def journal_style(journal: str = Query(..., description="期刊名"),
                  default: str = "gb7714-2015"):
    return style_for_journal(journal, default=default)
