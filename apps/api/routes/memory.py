"""记忆服务路由（契约 §5.5）：命名空间记忆 CRUD。

合规红线 5：受限条目（人类受试/田野数据 + 审批缺失）强制 restricted=1，
get/list/iter 全部拦截，调用方不可覆盖。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from ..errors import err
from ..security import Principal, current_principal, require_role
from ..services.workspaces import workspace_ns_id

router = APIRouter(prefix="/v1/memory", tags=["memory"])


def _svc(request: Request):
    return request.app.state.memory


def _db(request: Request):
    return request.app.state.db


def _resolve_ns(principal: Principal, namespace: str, ns_id: str,
                workspace_id: str | None) -> str:
    """project 空间可按工作空间寻址。

    `workspace_id` 不传（None）= 沿用路径里的 ns_id，升级前的调用方完全不变；
    传空串 = 默认空间（ns_id 就是 tenant_id）。
    """
    if namespace == "project" and workspace_id is not None:
        return workspace_ns_id(principal.tenant_id, workspace_id)
    return ns_id


class MemoryIn(BaseModel):
    namespace: str
    ns_id: str
    key: str = Field(min_length=1, max_length=128)
    value: dict[str, Any]
    memory_type: str = "constraint"
    status: str = "candidate"
    sensitivity: str = "internal"
    source_run_id: str = Field(min_length=1)
    ttl_seconds: int | None = None
    ethics_approval_id: str | None = None
    consent_status: str = "not_required"


@router.put("/{namespace}/{ns_id}/{key}")
def put_memory(namespace: str, ns_id: str, key: str, body: MemoryIn, request: Request,
               workspace_id: str | None = Query(default=None, max_length=64),
               principal: Principal = Depends(current_principal)):
    if namespace not in ("user", "project", "thread"):
        raise err("BAD_REQUEST", f"命名空间须为 user|project|thread，收到 {namespace}")
    if body.namespace != namespace:
        raise err("BAD_REQUEST", "路径命名空间与请求体不一致")
    svc = _svc(request)
    ns = _resolve_ns(principal, namespace, ns_id, workspace_id)
    try:
        return svc.put(
            _db(request), principal.tenant_id, namespace, ns, key, body.value,
            memory_type=body.memory_type, status=body.status,
            sensitivity=body.sensitivity, source_run_id=body.source_run_id,
            ttl_seconds=body.ttl_seconds, ethics_approval_id=body.ethics_approval_id,
            consent_status=body.consent_status, actor=principal.user_id)
    except ValueError as exc:
        msg = str(exc)
        if "content conflict" in msg:
            raise err("CONFLICT", "同 key 内容不同，禁止静默覆盖，请人工裁决")
        raise err("BAD_REQUEST", msg)


@router.get("/{namespace}/{ns_id}/{key}")
def get_memory(namespace: str, ns_id: str, key: str, request: Request,
               workspace_id: str | None = Query(default=None, max_length=64),
               principal: Principal = Depends(current_principal)):
    svc = _svc(request)
    ns = _resolve_ns(principal, namespace, ns_id, workspace_id)
    row = svc.get(_db(request), principal.tenant_id, namespace, ns, key)
    if row is None:
        raise err("NOT_FOUND", "记忆不存在或受限已拦截")
    return row


@router.delete("/{namespace}/{ns_id}/{key}")
def delete_memory(namespace: str, ns_id: str, key: str, request: Request,
                  workspace_id: str | None = Query(default=None, max_length=64),
                  principal: Principal = Depends(current_principal)):
    svc = _svc(request)
    ns = _resolve_ns(principal, namespace, ns_id, workspace_id)
    ok = svc.delete(_db(request), principal.tenant_id, namespace, ns, key)
    if not ok:
        raise err("NOT_FOUND", "记忆不存在")
    return {"deleted": True}


@router.get("/{namespace}")
def list_namespace(
    namespace: str,
    ns_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    workspace_id: str | None = Query(default=None, max_length=64),
    request: Request = None,
    principal: Principal = Depends(current_principal),
):
    svc = _svc(request)
    ns = ns_id
    if workspace_id is not None:
        ns = _resolve_ns(principal, namespace, ns_id or "", workspace_id)
    return svc.list_namespace(
        _db(request), principal.tenant_id, namespace, ns_id=ns, limit=limit)


class SupersedeIn(BaseModel):
    old_key: str = Field(min_length=1)
    new_value: dict[str, Any]
    actor_note: str = ""


@router.post("/{namespace}/{ns_id}/{key}/supersede")
def supersede(namespace: str, ns_id: str, key: str, body: SupersedeIn, request: Request,
              principal: Principal = Depends(current_principal)):
    svc = _svc(request)
    try:
        return svc.supersede(
            _db(request), principal.tenant_id, namespace, ns_id, key, body.new_value,
            source_run_id=principal.user_id or "system", actor=principal.user_id or body.actor_note)
    except ValueError as exc:
        raise err("NOT_FOUND", str(exc))


@router.post("/cleanup")
def cleanup_expired(request: Request,
                    principal: Principal = Depends(require_role("operator"))):
    svc = _svc(request)
    return {"removed": svc.cleanup_expired(_db(request))}
