"""长任务路由：提交 / 查询 / 取消。

  POST /v1/longrun/jobs            提交并启动一个长任务（默认 kind=run_tracker）
  GET  /v1/longrun/jobs/{job_id}   进度与状态
  POST /v1/longrun/jobs/{job_id}/cancel

与 ``/v1/jobs`` 的分工：那边是作业队列（短任务、由后台 worker 领），这里跑的是
「开着不管几小时」的长任务，独立线程 + 心跳 + 可取消 + 断点游标。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from ..errors import err
from ..longrun.runners import RUNNERS, build_runner
from ..security import Principal, current_principal

router = APIRouter(prefix="/v1/longrun", tags=["longrun"])


def _worker(request: Request):
    w = getattr(request.app.state, "longrun", None)
    if w is None:
        raise err("CONFLICT", "长任务 worker 未启用（SCILOOP_LONGRUN=0）")
    return w


class LongRunIn(BaseModel):
    kind: str = Field(default="run_tracker", max_length=40)
    params: dict[str, Any] | None = None
    max_hours: float | None = Field(default=None, ge=0.1, le=72)


@router.get("/kinds")
def list_kinds(principal: Principal = Depends(current_principal)):
    """可用的长任务类型（不给前端猜）。"""
    return {"kinds": sorted(RUNNERS)}


@router.post("/jobs", status_code=202)
def submit_job(body: LongRunIn, request: Request,
               principal: Principal = Depends(current_principal)):
    worker = _worker(request)          # 功能没开就先说清楚，别做一堆无意义的校验
    params = dict(body.params or {})
    if body.max_hours is not None:
        params["max_hours"] = body.max_hours
    run_id = str(params.get("run_id") or "").strip()
    if run_id and not request.app.state.runs.exists(principal.tenant_id, run_id):
        raise err("NOT_FOUND", "run 不存在")

    try:
        runner = build_runner(body.kind, request.app.state.db, params)
    except ValueError as exc:
        raise err("BAD_REQUEST", str(exc))

    job = worker.submit(principal.tenant_id, body.kind, params, run_id or None,
                        actor=principal.user_id)
    worker_id = f"longrun-{principal.user_id[:12]}"
    try:
        worker.start(principal.tenant_id, job["job_id"], worker_id, runner=runner,
                     actor=principal.user_id)
    except Exception as exc:
        raise err("CONFLICT", f"长任务启动失败：{type(exc).__name__}: {exc}")
    return {**job, "kind": body.kind, "run_id": run_id or None, "worker_id": worker_id}


@router.get("/jobs/{job_id}")
def get_job(job_id: str, request: Request,
            principal: Principal = Depends(current_principal)):
    return _worker(request).progress(principal.tenant_id, job_id)


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str, request: Request,
               principal: Principal = Depends(current_principal)):
    try:
        return _worker(request).cancel(principal.tenant_id, job_id,
                                       reason="用户取消", actor=principal.user_id)
    except Exception as exc:
        raise err("CONFLICT", f"取消失败：{type(exc).__name__}: {exc}")
