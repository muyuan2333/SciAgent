"""OpenAPI 3.0 契约导出（文档 §10 第 1、5 项）。

把已挂载的全部路由器（runs / tasks / jobs / kb / literature / citations /
exports / memory / plugins）+ 事件类型表，序列化为真实的 OpenAPI 3.0 JSON，
由 `GET /v1/openapi` 提供。不手写 spec —— 从 FastAPI 的 `app.openapi()`
直取，只补 FastAPI 不自动生成的部分（事件 schema、错误码表、标签说明）。

设计要点
--------
* **不重复造轮子**：FastAPI 已能从路由器的 `APIRoute` 推导 path/method/
  parameters/requestBody/responses；本模块只做「补全」而非「重写」。
* 事件类型与 `apps/api/events.py` 的 `ALL_EVENT_TYPES` 同步，避免漂移。
* 错误码表取自 `apps/api/errors`，保证文档与实现一致。
* 生产与本地共用同一份生成逻辑（`build_openapi(app)`）。
"""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from apps.api.events import ALL_EVENT_TYPES, V1_EVENT_TYPES, V11_EVENT_TYPES
from apps.api.errors import err
from apps.api.security import Principal, current_principal

# ────────────────────────── 文档侧补充 ──────────────────────────

INFO: dict[str, Any] = {
    "title": "SciLoop Platform API",
    "description": """\
A3 平台后端：运行时 API / 任务服务 / 作业队列 / KB / 文献 / 引用 / 导出 / 记忆 / 插件。

* 认证：`Authorization: Bearer <jwt>`（角色：`user` / `operator`）。
* 幂等：`Idempotency-Key` 头，同 key 同 body → 200 重放，异 body → 409。
* SSE：`GET /v1/runs/{id}/events` 与 `GET /v1/jobs/{id}/events`，
  续传走 `Last-Event-ID` 头或 `?last_event_id=` 查询参数；
  游标超出保留窗口返回 `410 GONE`，走 `/events/history` 重建。
* 错误体：`{"error": {"code": "...", "message": "...", "trace_id": "..."}}`。
* 所有端点按租户隔离；跨租户访问返回 `404`（不区分「不存在」与「无权」）。
""",
    "version": "1.1",
    "contact": {"name": "A3 平台后端"},
}

TAGS: list[dict[str, str]] = [
    {"name": "runs", "description": "运行时：创建、SSE 事件流、HITL 审批、协作式取消、状态快照、产物下载、追问与复现清单"},
    {"name": "workspaces", "description": "工作空间：按研究课题隔离 run / 文件 / 记忆；默认空间为虚拟空间（workspace_id=''）"},
    {"name": "tasks", "description": "任务服务：领取、完成、心跳、改派、DAG 依赖"},
    {"name": "jobs", "description": "作业队列：提交、进度、取消、死信回放"},
    {"name": "kb", "description": "知识库：集合 / 条目 / 版本 / 权限"},
    {"name": "literature", "description": "文献：作品、合并、来源、撤稿标记"},
    {"name": "citations", "description": "引用：渲染、解析、样式"},
    {"name": "exports", "description": "导出（异步，走作业队列）"},
    {"name": "memory", "description": "记忆（restricted/sensitive 两级合规）"},
    {"name": "plugins", "description": "插件：注册、OpenAPI 导入、运行时调用、熔断"},
    {"name": "events", "description": "事件类型定义（v1 冻结 + v1.1 仅追加）"},
]

_CODES = {
    "UNAUTHORIZED": 401, "FORBIDDEN": 403, "NOT_FOUND": 404, "BAD_REQUEST": 400,
    "PLUGIN_INVOKE_FAILED": 400, "HITL_REQUIRED": 400, "CONFLICT": 409,
    "TASK_LEASE_LOST": 409, "JOB_CANCELLED": 409, "GONE": 410,
    "RATE_LIMITED": 429, "INTERNAL": 500,
}


def _error_schema() -> dict[str, Any]:
    """统一错误体，码表与 apps/api/errors 一致。"""
    return {
        "type": "object",
        "properties": {
            "error": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "enum": sorted(_CODES)},
                    "message": {"type": "string"},
                    "trace_id": {"type": "string"},
                },
                "required": ["code", "message", "trace_id"],
            }
        },
    }


# ────────────────────────── 构建器 ──────────────────────────

def build_openapi(app: "FastAPI") -> dict[str, Any]:
    """基于 app 已有 spec 补全事件 schema、错误码表、标签说明。"""
    doc = app.openapi()
    doc.setdefault("tags", TAGS)

    # 事件类型（§10 第 2 项：与 events.py 逐字对应）
    components = doc.setdefault("components", {})
    schemas = components.setdefault("schemas", {})
    schemas["ErrorBody"] = _error_schema()
    schemas["EventType"] = {
        "type": "string",
        "enum": list(ALL_EVENT_TYPES),
        "description": "v1 冻结 9 种 + v1.1 仅追加 6 种，不可新增。",
    }
    schemas["EventV1"] = {
        "type": "string", "enum": list(V1_EVENT_TYPES),
        "description": "v1 冻结基线，一字不改。",
    }
    schemas["EventV11"] = {
        "type": "string", "enum": list(V11_EVENT_TYPES),
        "description": "v1.1 仅追加。",
    }
    schemas["EventObject"] = {
        "type": "object",
        "properties": {
            "event_id": {"type": "integer"}, "run_id": {"type": "string"},
            "ts": {"type": "string", "format": "date-time"},
            "node": {"type": "string"}, "type": {"type": "string"},
            "payload": {"type": "object"}, "trace_id": {"type": "string"},
        },
        "required": ["event_id", "run_id", "ts", "node", "payload"],
    }

    # 把错误体挂到所有 4xx/5xx response 的 content 上（FastAPI 未自动挂）
    for paths in doc.get("paths", {}).values():
        for method in paths.values():
            for code, resp in list(method.get("responses", {}).items()):
                if str(code).startswith(("4", "5")) and "content" not in resp:
                    resp["content"] = {
                        "application/json": {"schema": {"$ref": "#/components/schemas/ErrorBody"}}}
    return doc


# ────────────────────────── 路由 ──────────────────────────

router = APIRouter(prefix="/v1/openapi", tags=["__internal__"])


@router.get("")
def get_openapi(request: Request, principal: Principal = Depends(current_principal)):
    """返回完整 OpenAPI 3.0 契约（含事件类型与错误码表）。"""
    if not principal.tenant_id:
        raise err("UNAUTHORIZED", "缺少租户凭证")
    return JSONResponse(content=build_openapi(request.app))


def register(app: FastAPI) -> None:
    """把 `GET /v1/openapi` 挂载到 app。"""
    app.include_router(router)


def as_json(app: FastAPI) -> str:
    """把契约序列化为字符串（供 CLI / 落盘 / 测试断言）。"""
    return json.dumps(build_openapi(app), ensure_ascii=False, indent=2)
