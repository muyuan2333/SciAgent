"""工作空间接口。

  GET    /v1/workspaces                 列出默认空间 + 自建空间（带 runs/files 计数）
  POST   /v1/workspaces                 新建
  GET    /v1/workspaces/{id}            单个
  PATCH  /v1/workspaces/{id}            改名 / 改描述 / 归档
  DELETE /v1/workspaces/{id}            删除（有数据必须 force=true，数据迁回默认空间）

`workspace_id=''` 的默认空间是虚拟空间：可读、可作为归属值传入，但不可改不可删。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from ..security import Principal, current_principal
from ..services.workspaces import WorkspaceService

router = APIRouter(prefix="/v1/workspaces", tags=["workspaces"])


def _svc(request: Request) -> WorkspaceService:
    return WorkspaceService(request.app.state.db, getattr(request.app.state, "audit", None))


class WorkspaceIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    description: str = Field(default="", max_length=500)
    #: 可选：绑定根目录。给了就要求目录真实存在；留空表示不限制（默认空间即如此）
    root_dir: str = Field(default="", max_length=400)


class WorkspacePatch(BaseModel):
    name: str | None = Field(default=None, max_length=60)
    root_dir: str | None = Field(default=None, max_length=400)
    description: str | None = Field(default=None, max_length=500)
    archived: bool | None = None


@router.get("")
def list_workspaces(request: Request,
                    include_archived: bool = Query(default=False),
                    principal: Principal = Depends(current_principal)) -> dict[str, Any]:
    return _svc(request).list(principal, include_archived=include_archived)


@router.post("", status_code=201)
def create_workspace(body: WorkspaceIn, request: Request,
                     principal: Principal = Depends(current_principal)) -> dict[str, Any]:
    return _svc(request).create(principal, body.name, body.description,
                                root_dir=body.root_dir)


@router.get("/{workspace_id}")
def get_workspace(workspace_id: str, request: Request,
                  principal: Principal = Depends(current_principal)) -> dict[str, Any]:
    return _svc(request).get(principal, workspace_id)


@router.patch("/{workspace_id}")
def patch_workspace(workspace_id: str, body: WorkspacePatch, request: Request,
                    principal: Principal = Depends(current_principal)) -> dict[str, Any]:
    return _svc(request).update(
        principal, workspace_id, name=body.name,
        description=body.description, archived=body.archived,
        root_dir=body.root_dir)


@router.delete("/{workspace_id}")
def delete_workspace(workspace_id: str, request: Request,
                     force: bool = Query(default=False),
                     principal: Principal = Depends(current_principal)) -> dict[str, Any]:
    return _svc(request).delete(principal, workspace_id, force=force)
