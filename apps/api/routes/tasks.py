"""任务服务路由（契约 §3）：创建 / 批量 DAG / 领取 / 心跳 / 完成 / 失败 / 取消 / 改派 / 回收。

端点清单（docs/contracts/api.md:174-186）：
  POST   /v1/tasks              创建单个（Idempotency-Key）
  POST   /v1/tasks/batch        批量创建 DAG
  GET    /v1/tasks/{id}         详情（脱敏）
  GET    /v1/tasks              列表 + 游标分页
  POST   /v1/tasks/claim        领取（乐观锁 + 分档租约）
  POST   /v1/tasks/{id}/heartbeat  心跳续约
  POST   /v1/tasks/{id}/complete 完成回报
  POST   /v1/tasks/{id}/fail    失败回报
  POST   /v1/tasks/{id}/cancel  取消
  POST   /v1/tasks/{id}/block   阻塞
  POST   /v1/tasks/{id}/unblock 恢复
  POST   /v1/tasks/{id}/reassign 改派（审计）
  POST   /v1/tasks/reap         手动回收（运维）
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from ..errors import err
from ..security import Principal, current_principal, require_role

router = APIRouter(prefix="/v1/tasks", tags=["tasks"])


def _svc(request: Request):
    return request.app.state.tasks


class CreateTaskIn(BaseModel):
    type: str = Field(min_length=1, max_length=64)
    payload: dict[str, Any] | None = None
    run_id: str | None = None
    depends_on: list[str] | None = None
    priority: int = 0
    max_attempts: int = Field(ge=1, default=3)


class BatchTaskIn(BaseModel):
    tasks: list[dict] = Field(min_length=1)

    @field_validator("tasks", mode="after")
    @classmethod
    def _check_refs(cls, v: list[dict]) -> list[dict]:
        refs = [t.get("client_ref") for t in v]
        if len(set(refs)) != len(refs):
            raise ValueError("client_ref 必须唯一")
        if not all(isinstance(r, str) and r for r in refs):
            raise ValueError("client_ref 必须是非空字符串")
        return v


class ClaimIn(BaseModel):
    worker_id: str = Field(min_length=1)
    types: list[str] | None = None
    max: int = Field(ge=1, default=1)
    lease_ms: int | None = None


class HeartbeatIn(BaseModel):
    lease_token: str
    lease_ms: int | None = None


class CompleteIn(BaseModel):
    lease_token: str
    result: dict[str, Any] | None = None


class FailIn(BaseModel):
    lease_token: str
    error: str
    retryable: bool = True


class ReassignIn(BaseModel):
    new_worker_id: str = Field(min_length=1)
    reason: str = ""


@router.post("", status_code=201)
def create_task(body: CreateTaskIn, request: Request,
                principal: Principal = Depends(current_principal),
                idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    resp = _svc(request).create(
        principal.tenant_id, body.type, body.payload, body.run_id,
        body.depends_on, body.priority, body.max_attempts, idempotency_key)
    if resp.get("idempotent"):
        return JSONResponse(status_code=200, content=resp)
    return resp


@router.post("/batch")
def create_batch(body: BatchTaskIn, request: Request,
                 principal: Principal = Depends(current_principal)):
    return _svc(request).create_batch(
        principal.tenant_id, body.tasks, actor=principal.user_id)


@router.get("")
def list_tasks(request: Request,
               state: str | None = Query(default=None),
               task_type: str | None = Query(default=None, alias="type"),
               run_id: str | None = Query(default=None),
               cursor: int = Query(default=0, ge=0),
               limit: int = Query(default=50, ge=1, le=200),
               principal: Principal = Depends(current_principal)):
    return _svc(request).list(
        principal.tenant_id, state=state, task_type=task_type,
        run_id=run_id, cursor=cursor, limit=limit)


@router.get("/{task_id}")
def get_task(task_id: str, request: Request,
             principal: Principal = Depends(current_principal)):
    row = _svc(request).get(principal.tenant_id, task_id)
    if not row:
        raise err("NOT_FOUND", "任务不存在")
    # 不变量 5：对前端脱敏，只暴露 state/version/attempt/lease_until/type/payload/result/error
    return {k: v for k, v in row.items()
            if k not in ("lease_token", "worker_id")}


@router.post("/claim")
def claim(body: ClaimIn, request: Request,
          principal: Principal = Depends(current_principal)):
    claimed = _svc(request).claim(
        principal.tenant_id, body.worker_id, body.types,
        body.max, body.lease_ms, actor=principal.user_id)
    # 契约：claim 响应返回 lease_token（worker 需要），但列表/详情脱敏
    return {"items": claimed, "count": len(claimed)}


@router.post("/{task_id}/heartbeat")
def heartbeat(task_id: str, body: HeartbeatIn, request: Request,
              principal: Principal = Depends(current_principal)):
    return _svc(request).heartbeat(
        principal.tenant_id, task_id, body.lease_token, body.lease_ms)


@router.post("/{task_id}/complete")
def complete(task_id: str, body: CompleteIn, request: Request,
             principal: Principal = Depends(current_principal)):
    return _svc(request).complete(
        principal.tenant_id, task_id, body.lease_token, body.result,
        actor=principal.user_id)


@router.post("/{task_id}/fail")
def fail(task_id: str, body: FailIn, request: Request,
         principal: Principal = Depends(current_principal)):
    return _svc(request).fail(
        principal.tenant_id, task_id, body.lease_token, body.error,
        body.retryable, actor=principal.user_id)


@router.post("/{task_id}/cancel")
def cancel(task_id: str, request: Request,
           principal: Principal = Depends(current_principal),
           reason: str | None = None):
    return _svc(request).cancel(principal.tenant_id, task_id, reason,
                                actor=principal.user_id)


@router.post("/{task_id}/block")
def block(task_id: str, request: Request,
          principal: Principal = Depends(current_principal),
          reason: str | None = None):
    return _svc(request).block(principal.tenant_id, task_id, reason,
                               actor=principal.user_id)


@router.post("/{task_id}/unblock")
def unblock(task_id: str, request: Request,
            principal: Principal = Depends(current_principal)):
    return _svc(request).unblock(principal.tenant_id, task_id,
                                 actor=principal.user_id)


@router.post("/{task_id}/reassign")
def reassign(task_id: str, body: ReassignIn, request: Request,
             principal: Principal = Depends(current_principal)):
    return _svc(request).reassign(
        principal.tenant_id, task_id, body.new_worker_id, body.reason,
        actor=principal.user_id)


@router.post("/reap")
def reap(request: Request,
         principal: Principal = Depends(require_role("operator"))):
    return _svc(request).reap_expired_leases(principal.tenant_id)
