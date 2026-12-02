"""KB 领域服务路由（契约 §5.1）：集合 / 条目 / 版本 / 权限。

端点：
  GET     /v1/kb/collections                    列表（按 project_id 过滤 + 游标分页）
  POST    /v1/kb/collections                    创建
  GET     /v1/kb/collections/{id}               详情
  PATCH   /v1/kb/collections/{id}               乐观锁更新
  DELETE  /v1/kb/collections/{id}               删除（含条目与版本）
  GET     /v1/kb/items                          列表（须显式传 collection_ids）
  POST    /v1/kb/items                          创建条目（写 version=1 + 快照）
  GET     /v1/kb/items/{id}                     详情
  PATCH   /v1/kb/items/{id}                     乐观锁更新
  DELETE  /v1/kb/items/{id}                     软删除
  GET     /v1/kb/items/{id}/versions            版本历史
  POST    /v1/kb/items/{id}/versions/{v}/restore  恢复旧版本（生成新版本，不覆盖）
  GET     /v1/kb/permissions                    查询权限
  PUT     /v1/kb/permissions                    授权
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from ..errors import err
from ..security import Principal, current_principal

router = APIRouter(prefix="/v1/kb", tags=["kb"])


def _svc(request: Request):
    return request.app.state.kb


# ---------- 集合 ----------
class CollectionIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    field: str = Field(min_length=1, max_length=64)
    project_id: str | None = None
    visibility: str = "private"


class CollectionPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    field: str | None = Field(default=None, min_length=1, max_length=64)
    project_id: str | None = None
    visibility: str | None = None
    version: int = Field(..., description="期望的当前版本，乐观锁")


@router.get("/collections")
def list_collections(
    request: Request,
    project_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    cursor: int = Query(default=0, ge=0),
    principal: Principal = Depends(current_principal),
):
    return _svc(request).list_collections(
        principal.tenant_id, project_id=project_id, limit=limit, cursor=cursor)


@router.post("/collections", status_code=201)
def create_collection(body: CollectionIn, request: Request,
                      principal: Principal = Depends(current_principal)):
    return _svc(request).create_collection(
        principal.tenant_id, body.name, body.field, body.project_id, body.visibility)


@router.get("/collections/{collection_id}")
def get_collection(collection_id: int, request: Request,
                   principal: Principal = Depends(current_principal)):
    row = _svc(request).get_collection(principal.tenant_id, collection_id)
    if row is None:
        raise err("NOT_FOUND", "集合不存在")
    return row


@router.patch("/collections/{collection_id}")
def update_collection(collection_id: int, body: CollectionPatch, request: Request,
                      principal: Principal = Depends(current_principal)):
    try:
        return _svc(request).update_collection(
            principal.tenant_id, collection_id, **body.model_dump(exclude_none=True))
    except ValueError as exc:
        raise err("CONFLICT", str(exc))


@router.delete("/collections/{collection_id}")
def delete_collection(collection_id: int, request: Request,
                      principal: Principal = Depends(current_principal)):
    ok = _svc(request).delete_collection(principal.tenant_id, collection_id)
    if not ok:
        raise err("NOT_FOUND", "集合不存在")
    return {"deleted": True}


# ---------- 条目 ----------
class ItemIn(BaseModel):
    collection_id: int
    kind: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=256)
    content: dict[str, Any]
    source_ref: str | None = None
    subject_tags: list[str] | None = None


class ItemPatch(BaseModel):
    content: dict[str, Any]
    expected_version: int
    change_note: str = ""


@router.get("/items")
def list_items(
    request: Request,
    collection_ids: list[int] = Query(default=[], description="必须显式指定；空 = 返回空列表"),
    limit: int = Query(default=50, ge=1, le=500),
    cursor: int = Query(default=0, ge=0),
    principal: Principal = Depends(current_principal),
):
    return _svc(request).list_items(
        principal.tenant_id, collection_ids, limit=limit, cursor=cursor)


@router.post("/items", status_code=201)
def create_item(body: ItemIn, request: Request,
                principal: Principal = Depends(current_principal)):
    return _svc(request).create_item(
        principal.tenant_id, body.collection_id, body.kind, body.title, body.content,
        body.source_ref, body.subject_tags, changed_by=principal.user_id)


@router.get("/items/{item_id}")
def get_item(item_id: int, request: Request,
             principal: Principal = Depends(current_principal)):
    row = _svc(request).get_item(principal.tenant_id, item_id)
    if row is None:
        raise err("NOT_FOUND", "条目不存在")
    if row.get("deleted_at"):
        raise err("GONE", "条目已删除")
    return row


@router.patch("/items/{item_id}")
def update_item(item_id: int, body: ItemPatch, request: Request,
                principal: Principal = Depends(current_principal)):
    try:
        return _svc(request).update_item(
            principal.tenant_id, item_id, body.content, body.expected_version,
            body.change_note, changed_by=principal.user_id)
    except ValueError as exc:
        raise err("CONFLICT", str(exc))


@router.delete("/items/{item_id}")
def delete_item(item_id: int, request: Request,
                principal: Principal = Depends(current_principal)):
    ok = _svc(request).delete_item(principal.tenant_id, item_id)
    if not ok:
        raise err("NOT_FOUND", "条目不存在")
    return {"deleted": True}


# ---------- 版本 ----------
@router.get("/items/{item_id}/versions")
def list_versions(item_id: int, request: Request,
                  principal: Principal = Depends(current_principal)):
    return _svc(request).list_versions(principal.tenant_id, item_id)


class RestoreIn(BaseModel):
    changed_by: str | None = None


@router.post("/items/{item_id}/versions/{version}/restore")
def restore_version(item_id: int, version: int, body: RestoreIn, request: Request,
                    principal: Principal = Depends(current_principal)):
    try:
        return _svc(request).restore_version(
            principal.tenant_id, item_id, version,
            body.changed_by or principal.user_id)
    except ValueError as exc:
        raise err("NOT_FOUND", str(exc))


# ---------- 权限 ----------
class PermissionIn(BaseModel):
    collection_id: int
    subject_id: str = Field(min_length=1)
    role: str
    granted_by: str | None = None


@router.get("/permissions")
def check_permissions(
    request: Request,
    collection_id: int = Query(...),
    subject_id: str = Query(...),
    required_role: str = Query(default="reader"),
    principal: Principal = Depends(current_principal),
):
    ok = _svc(request).check_permission(
        principal.tenant_id, collection_id, subject_id, required_role)
    return {"collection_id": collection_id, "subject_id": subject_id,
            "role": required_role, "granted": ok}


@router.put("/permissions")
def set_permission(body: PermissionIn, request: Request,
                   principal: Principal = Depends(current_principal)):
    try:
        return _svc(request).set_permission(
            principal.tenant_id, body.collection_id, body.subject_id, body.role,
            body.granted_by or principal.user_id)
    except ValueError as exc:
        raise err("BAD_REQUEST", str(exc))
