"""作业队列路由（契约 §4）：提交 / 进度 / 取消 / 续跑 / 事件 / 死信 / 重放。

端点清单（docs/contracts/api.md:203-210）：
  GET    /v1/jobs/dead-letters          死信列表（必须在 /{job_id} 之前声明，否则被参数路由截住）
  POST   /v1/jobs/dead-letters/{id}/replay  人工重放（operator）
  POST   /v1/jobs                       提交（不阻塞，只返 job_id）
  GET    /v1/jobs/{id}                  详情
  GET    /v1/jobs/{id}/progress         轻量进度
  POST   /v1/jobs/{id}/cancel           协作式取消（幂等）
  POST   /v1/jobs/{id}/resume           从 checkpoint 续跑
  GET    /v1/jobs/{id}/events           作业级 SSE（复用 run 通道）
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from ..errors import err
from ..security import Principal, current_principal, require_role

router = APIRouter(prefix="/v1/jobs", tags=["jobs"])


def _svc(request: Request):
    return request.app.state.jobs


class SubmitJobIn(BaseModel):
    kind: str = Field(min_length=1, max_length=64)
    params: dict[str, Any] | None = None
    run_id: str | None = None
    priority: int = 0


class ResumeJobIn(BaseModel):
    actor_note: str | None = None


# ---------------- 死信（必须先声明，避免 /dead-letters 被 /{job_id} 截住）----------------
@router.get("/dead-letters")
def dead_letters(request: Request,
                 replayed: bool | None = Query(default=None),
                 principal: Principal = Depends(current_principal)):
    return _svc(request).dead_letters(principal.tenant_id, replayed)


@router.post("/dead-letters/{dlq_id}/replay")
def replay(dlq_id: int, request: Request,
           principal: Principal = Depends(require_role("operator"))):
    return _svc(request).replay(principal.tenant_id, dlq_id,
                                actor=principal.user_id)


# ---------------- 作业级端点 ----------------
@router.post("", status_code=202)
def submit_job(body: SubmitJobIn, request: Request,
               principal: Principal = Depends(current_principal)):
    return _svc(request).submit(
        principal.tenant_id, body.kind, body.params, body.run_id,
        body.priority, actor=principal.user_id)


@router.get("/{job_id}")
def get_job(job_id: str, request: Request,
            principal: Principal = Depends(current_principal)):
    row = _svc(request).get(principal.tenant_id, job_id)
    if not row:
        raise err("NOT_FOUND", "作业不存在")
    return row


@router.get("/{job_id}/progress")
def job_progress(job_id: str, request: Request,
                 principal: Principal = Depends(current_principal)):
    return _svc(request).progress(principal.tenant_id, job_id)


@router.post("/{job_id}/cancel")
def cancel_job(job_id: str, request: Request,
               principal: Principal = Depends(current_principal),
               reason: str | None = None):
    return _svc(request).cancel(
        principal.tenant_id, job_id, reason, actor=principal.user_id)


@router.post("/{job_id}/resume")
def resume_job(job_id: str, request: Request, body: ResumeJobIn | None = None,
               principal: Principal = Depends(current_principal)):
    return _svc(request).resume(
        principal.tenant_id, job_id,
        actor=(body.actor_note if body else None) or principal.user_id)


@router.get("/{job_id}/events")
async def job_events(job_id: str, request: Request,
                     ticket: str | None = Query(default=None),
                     last_event_id: int | None = Query(default=None),
                     principal: Principal = Depends(current_principal)):
    """作业级 SSE：复用 run 事件通道发 job.progress（契约 §4:208）。"""
    row = _svc(request).get(principal.tenant_id, job_id)
    if not row:
        raise err("NOT_FOUND", "作业不存在")
    run_id = row.get("run_id")
    if not run_id:
        raise err("CONFLICT", "该作业未关联 run，无事件通道")
    from .runs import _resolve_sse_principal
    _resolve_sse_principal(request, run_id, ticket)
    from .runs import _bus, _sse_gen
    bus = _bus(request)
    cursor = int(last_event_id or 0)
    if not bus.is_cursor_alive(run_id, cursor):
        raise err("GONE", "断点已超出保留窗口，请用 /events/history 重建")
    return _sse_gen(bus, run_id, cursor, request)
