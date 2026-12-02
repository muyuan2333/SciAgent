"""导出服务路由（契约 §5.4）：导出一律走作业队列，不阻塞渲染。

端点：
  POST /v1/exports  -> {format, target} -> {job_id, status:"queued"}
  GET  /v1/exports/{job_id} -> 导出状态
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from ..errors import err
from ..security import Principal, current_principal

router = APIRouter(prefix="/v1/exports", tags=["exports"])


def _svc(request: Request):
    return request.app.state.export


class ExportIn(BaseModel):
    format: str = Field(min_length=1)
    target: dict[str, Any]


@router.post("")
def submit_export(body: ExportIn, request: Request,
                  principal: Principal = Depends(current_principal)):
    try:
        return _svc(request).submit(principal.tenant_id, body.format, body.target)
    except ValueError as exc:
        raise err("BAD_REQUEST", str(exc))


@router.get("/{job_id}")
def get_export(job_id: str, request: Request,
               principal: Principal = Depends(current_principal)):
    row = _svc(request).get(principal.tenant_id, job_id)
    if row is None:
        raise err("NOT_FOUND", "导出记录不存在")
    return row
