"""文献服务路由（契约 §5.2）：works / sources / 合并 / 撤稿。

红线：不接受手工自由文本条目（add_work 必须带 canonical_url 或 source）。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from ..errors import err
from ..security import Principal, current_principal

router = APIRouter(prefix="/v1/literature", tags=["literature"])


def _svc(request: Request):
    return request.app.state.literature


class WorkIn(BaseModel):
    doi: str | None = None
    title: str = Field(min_length=1, max_length=512)
    authors: list[str] | None = None
    year: int | None = None
    venue: str | None = None
    license: str | None = None
    canonical_url: str | None = None
    retracted: bool = False
    source: Any = None


class MergeIn(BaseModel):
    keep_id: int
    merge_id: int


class SourceIn(BaseModel):
    work_id: int
    source_id: str = Field(min_length=1)
    source_url: str = Field(min_length=1)
    license: str
    canonical_url: str = Field(min_length=1)


@router.post("/works", status_code=201)
def add_work(body: WorkIn, request: Request,
             principal: Principal = Depends(current_principal)):
    try:
        return _svc(request).add_work(
            principal.tenant_id, body.doi, body.title, body.authors, body.year,
            body.venue, body.license, body.canonical_url, body.retracted, body.source)
    except ValueError as exc:
        raise err("BAD_REQUEST", str(exc))


@router.get("/works/{work_id}")
def get_work(work_id: int, request: Request,
             principal: Principal = Depends(current_principal)):
    row = _svc(request).get_work(principal.tenant_id, work_id)
    if row is None:
        raise err("NOT_FOUND", "文献不存在")
    return row


@router.post("/works/merge")
def merge_works(body: MergeIn, request: Request,
                principal: Principal = Depends(current_principal)):
    try:
        return _svc(request).merge_works(
            principal.tenant_id, body.keep_id, body.merge_id)
    except ValueError as exc:
        raise err("BAD_REQUEST", str(exc))


@router.post("/works/{work_id}/sources", status_code=201)
def add_source(work_id: int, body: SourceIn, request: Request,
               principal: Principal = Depends(current_principal)):
    try:
        return _svc(request).add_source(
            principal.tenant_id, work_id, body.source_id, body.source_url,
            body.license, body.canonical_url)
    except PermissionError:
        raise err("NOT_FOUND", "文献不存在")


@router.get("/works/{work_id}/sources")
def list_sources(work_id: int, request: Request,
                 principal: Principal = Depends(current_principal)):
    return _svc(request).list_sources(principal.tenant_id, work_id)


@router.patch("/works/{work_id}/retracted")
def mark_retracted(work_id: int, request: Request,
                   body: dict | None = None,  # {"retracted": true|false}
                   principal: Principal = Depends(current_principal)):
    retracted = (body or {}).get("retracted", True)
    if not isinstance(retracted, bool):
        raise err("BAD_REQUEST", "retracted 必须是布尔值")
    return _svc(request).mark_retracted(principal.tenant_id, work_id, retracted)
