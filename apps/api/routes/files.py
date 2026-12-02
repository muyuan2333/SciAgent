"""文件管理路由（契约 §5.3）：上传、下载、列表、删除。

端点：
  POST   /v1/files/upload       上传文件
  GET    /v1/files/{file_id}      获取文件信息
  GET    /v1/files/{file_id}/content 获取文件内容
  GET    /v1/files              列出文件（按租户）
  DELETE /v1/files/{file_id}     删除文件
"""
from __future__ import annotations

import os
from pathlib import Path

from fastapi import (APIRouter, Depends, File, Form, Query, Request,
                     UploadFile)
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..errors import err
from ..security import Principal, current_principal
from ..services.workspaces import WorkspaceService

router = APIRouter(prefix="/v1/files", tags=["files"])

# 文件类型分桶：面板按这个分组/筛选，避免所有文件混在一起
_KIND_BY_EXT = {
    "doc": "doc", "docx": "doc", "md": "doc", "markdown": "doc", "txt": "doc",
    "rtf": "doc", "tex": "doc", "pdf": "doc",
    "xls": "sheet", "xlsx": "sheet", "csv": "sheet", "tsv": "sheet",
    "py": "code", "js": "code", "ts": "code", "jsx": "code", "tsx": "code",
    "java": "code", "go": "code", "rs": "code", "c": "code", "cpp": "code",
    "h": "code", "sql": "code", "html": "code", "css": "code", "sh": "code",
    "json": "data", "yaml": "data", "yml": "data", "xml": "data", "toml": "data",
    "png": "image", "jpg": "image", "jpeg": "image", "gif": "image",
    "bmp": "image", "webp": "image", "svg": "image",
}


def _kind_of(filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""
    return _KIND_BY_EXT.get(ext, "other")


def _svc(request: Request):
    return request.app.state.file_service


class FileListIn(BaseModel):
    page: int = Field(default=1, ge=1)
    per_page: int = Field(default=50, ge=1, le=500)


@router.post("/upload")
async def upload_file(
    request: Request,
    file: UploadFile = File(..., description="要上传的文件"),
    tenant_id: str | None = Form(default=None, description="兼容旧客户端：已忽略，租户以鉴权主体为准"),
    workspace_id: str | None = Form(default=None, description="工作空间归属；留空=默认空间"),
    principal: Principal = Depends(current_principal),
):
    """上传文件。

    租户必须取自鉴权主体：早期版本信任 Form 里的 tenant_id，任何登录用户
    都能往别的租户目录下写文件（越权）。保留该字段仅为兼容旧客户端，不再使用。
    """
    fileservice = _svc(request)
    # 归属校验与 run 共用一套：非法/跨租户空间直接 400，不落库
    ws_id = WorkspaceService(request.app.state.db).ensure(
        principal.tenant_id, workspace_id)

    # 读取文件内容
    content = await file.read()

    # 创建文件记录
    info = fileservice.create_file(
        tenant_id=principal.tenant_id,
        filename=file.filename or "unnamed",
        content=content,
        mime_type=file.content_type or "application/octet-stream",
        workspace_id=ws_id,
    )

    return {
        "file_id": info.file_id,
        "filename": info.filename,
        "size": info.size,
        "mime_type": info.mime_type,
        "created_at": info.created_at,
        "workspace_id": info.workspace_id,
    }


@router.get("")
def list_files(
    request: Request,
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=50, ge=1, le=500),
    workspace_id: str | None = Query(default=None, max_length=64,
                                     description="按工作空间过滤；不传=不过滤"),
    principal: Principal = Depends(current_principal),
):
    """列出文件。不传 workspace_id 时行为与升级前一致（全租户）。"""
    svc = _svc(request)
    files, total = svc.list_files(principal.tenant_id, page=page, per_page=per_page,
                                  workspace_id=workspace_id)
    items = []
    for f in files:
        row = f.to_dict()
        row["kind"] = _kind_of(row.get("filename", ""))
        items.append(row)
    return {
        "files": items,
        "total": total,
        "page": page,
        "per_page": per_page,
    }


@router.get("/{file_id}")
def get_file_info(
    request: Request,
    file_id: str,
    principal: Principal = Depends(current_principal),
):
    """获取文件信息"""
    info = _svc(request).get_file(principal.tenant_id, file_id)
    if not info:
        raise err("NOT_FOUND", "文件不存在")
    return info.to_dict()


@router.get("/{file_id}/content")
def download_file(
    request: Request,
    file_id: str,
    principal: Principal = Depends(current_principal),
):
    """下载文件内容（返回二进制流）"""
    svc = _svc(request)
    content = svc.get_file_content(principal.tenant_id, file_id)
    if content is None:
        raise err("NOT_FOUND", "文件不存在")

    # 返回文件流
    return {
        "content": content.hex(),  # 简单起见用 hex 编码，实际应该用 Response 的 streaming
        "encoding": "hex",
    }


@router.get("/{file_id}/raw")
def download_file_raw(
    request: Request,
    file_id: str,
    principal: Principal = Depends(current_principal),
):
    """以二进制直出文件（可浏览器内预览、可直接下载）。

    与 `/content`（hex 包装）并存：新前端统一用这个，`/content` 仅为兼容保留。
    """
    svc = _svc(request)
    info = svc.get_file(principal.tenant_id, file_id)
    if not info:
        raise err("NOT_FOUND", "文件不存在")
    path = getattr(info, "path", "") or ""
    if not path or not os.path.isfile(path):
        raise err("NOT_FOUND", "文件内容不存在")
    media = info.mime_type or "application/octet-stream"
    return FileResponse(path, media_type=media, filename=info.filename,
                        content_disposition_type="inline")


@router.post("/{file_id}/open")
def open_file(
    request: Request,
    file_id: str,
    principal: Principal = Depends(current_principal),
):
    """用系统默认程序打开（桌面端双击文件的等价操作）。"""
    svc = _svc(request)
    info = svc.get_file(principal.tenant_id, file_id)
    if not info:
        raise err("NOT_FOUND", "文件不存在")
    path = getattr(info, "path", "") or ""
    if not path or not os.path.isfile(path):
        raise err("NOT_FOUND", "文件内容不存在")
    if os.name != "nt":
        raise err("FORBIDDEN", "当前系统不支持直接打开，请下载后查看")
    try:
        os.startfile(path)          # noqa: S606 - 本地桌面应用，路径来自自身存储
        opened = True
    except Exception:
        opened = False
    return {"opened": opened, "path": path}


@router.post("/{file_id}/reveal")
def reveal_file(
    request: Request,
    file_id: str,
    principal: Principal = Depends(current_principal),
):
    """在资源管理器中定位该文件。"""
    from ..orchestration.actions import reveal_in_folder

    svc = _svc(request)
    info = svc.get_file(principal.tenant_id, file_id)
    if not info:
        raise err("NOT_FOUND", "文件不存在")
    path = getattr(info, "path", "") or ""
    if not path or not os.path.isfile(path):
        raise err("NOT_FOUND", "文件内容不存在")
    return {"revealed": reveal_in_folder(path), "path": path}


@router.delete("/{file_id}")
def delete_file(
    request: Request,
    file_id: str,
    principal: Principal = Depends(current_principal),
):
    """删除文件"""
    svc = _svc(request)
    ok = svc.delete_file(principal.tenant_id, file_id)
    if not ok:
        raise err("NOT_FOUND", "文件不存在")
    return {"deleted": True}
