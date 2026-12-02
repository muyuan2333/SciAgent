"""统一错误码：绝不把内部堆栈返回给前端（A3 禁止项）。"""
from __future__ import annotations

import uuid
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse


class ApiError(Exception):
    def __init__(self, code: str, http_status: int, message: str, detail: Any = None):
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.message = message
        self.detail = detail  # 只进服务端日志，不进响应

    def body(self, trace_id: str) -> dict:
        return {"error": {"code": self.code, "message": self.message, "trace_id": trace_id}}


def err(code: str, message: str, detail: Any = None) -> ApiError:
    table = {
        "UNAUTHORIZED": 401,
        "FORBIDDEN": 403,
        "NOT_FOUND": 404,
        "BAD_REQUEST": 400,
        "PLUGIN_INVOKE_FAILED": 400,
        "HITL_REQUIRED": 400,
        "CONFLICT": 409,
        "TASK_LEASE_LOST": 409,
        "JOB_CANCELLED": 409,
        "GONE": 410,
        "RATE_LIMITED": 429,
        "INTERNAL": 500,
    }
    return ApiError(code, table[code], message, detail)


def trace_id(request: Request | None = None) -> str:
    if request is not None:
        return str(getattr(request.state, "trace_id", None) or uuid.uuid4().hex[:16])
    return uuid.uuid4().hex[:16]


async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    log = getattr(request.app.state, "audit", None)
    if log is not None and exc.http_status >= 500:
        log.record_internal_error(trace_id(request), type(exc).__name__, str(exc.detail or ""))
    return JSONResponse(status_code=exc.http_status, content=exc.body(trace_id(request)))


async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """兜底：只回固定文案 + trace_id，堆栈写服务端日志。"""
    tid = trace_id(request)
    log = getattr(request.app.state, "audit", None)
    if log is not None:
        log.record_internal_error(tid, type(exc).__name__, str(exc))
    return JSONResponse(
        status_code=500,
        content={"error": {"code": "INTERNAL", "message": "服务内部错误", "trace_id": tid}},
    )
