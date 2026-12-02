"""A2A 协议入口：AgentCard 发现 + JSON-RPC 端点。

  GET  /.well-known/agent-card.json   公开的能力声明（无需认证，这是发现的前提）
  POST /a2a                          JSON-RPC 2.0（message/send、tasks/get、tasks/cancel）
  POST /a2a  (message/stream / tasks/resubscribe)  同一端点，响应退化为 SSE

认证：AgentCard 公开，``/a2a`` 要 Bearer（与平台其它接口同一套凭证）。
认证失败按 HTTP 401 + JSON-RPC error 体返回，而不是平台统一错误体——外部
Agent 只懂 JSON-RPC 信封，给它塞 ``{"error": {"code": "UNAUTHORIZED"}}``
会让它当成协议错误而不是「换个凭证再试」。
"""
from __future__ import annotations

import asyncio
import json
import os
import queue
import threading
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..a2a import (
    E_INVALID_REQUEST,
    E_INTERNAL,
    E_PARSE,
    A2AError,
    A2AService,
)
from ..security import Principal, principal_from_authorization

router = APIRouter(tags=["a2a"])

SSE_KEEPALIVE_SECONDS = 30.0
STREAM_METHODS = ("message/stream", "tasks/resubscribe")


def _svc(request: Request) -> A2AService:
    svc = getattr(request.app.state, "a2a", None)
    if svc is None:
        # create_app 之外的装配（测试直接挂路由）时兜底构造
        svc = A2AService(request.app.state.db, request.app.state.bus, request.app.state.runs)
        request.app.state.a2a = svc
    return svc


def _base_url(request: Request) -> str:
    """AgentCard 里对外声明的地址；反代/容器下用 SCILOOP_A2A_PUBLIC_URL 覆盖。"""
    override = os.getenv("SCILOOP_A2A_PUBLIC_URL", "").strip()
    if override:
        return override
    return str(request.base_url).rstrip("/")


def _rpc_error(rid: Any, code: int, message: str, status_code: int = 200,
               data: Any = None) -> JSONResponse:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return JSONResponse(status_code=status_code,
                        content={"jsonrpc": "2.0", "id": rid, "error": err})


@router.get("/.well-known/agent-card.json", include_in_schema=False)
def agent_card(request: Request) -> JSONResponse:
    card = _svc(request).agent_card(_base_url(request))
    # 发现端点必须可缓存但不能长缓存：能力清单变了要能被远端及时看到
    return JSONResponse(content=card, headers={"Cache-Control": "public, max-age=300"})


def _sse_stream(svc: A2AService, principal: Principal, method: str, params: dict,
                rid: Any, request: Request) -> StreamingResponse:
    stop = threading.Event()
    q: "queue.Queue[Any]" = queue.Queue(maxsize=2000)

    def pump() -> None:
        try:
            for frame in svc.iter_task_updates(principal, method, params, stop):
                if stop.is_set():
                    break
                q.put(frame)
        except A2AError as exc:
            q.put({"_error": exc.to_error()})
        except Exception as exc:
            q.put({"_error": {"code": E_INTERNAL, "message": "内部错误",
                              "data": {"type": type(exc).__name__}}})
        finally:
            q.put(None)

    threading.Thread(target=pump, name=f"a2a-sse-{method}", daemon=True).start()

    def _frame(payload: dict) -> str:
        return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"

    async def gen():
        last = time.monotonic()
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = q.get_nowait()
                except queue.Empty:
                    await asyncio.sleep(0.2)
                    if time.monotonic() - last >= SSE_KEEPALIVE_SECONDS:
                        last = time.monotonic()
                        yield ": keepalive\n\n"
                    continue
                if item is None:
                    break
                last = time.monotonic()
                if isinstance(item, dict) and "_error" in item:
                    yield _frame({"jsonrpc": "2.0", "id": rid, "error": item["_error"]})
                    break
                yield _frame({"jsonrpc": "2.0", "id": rid, "result": item})
        finally:
            stop.set()

    return StreamingResponse(gen(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    })


@router.post("/a2a")
async def a2a_rpc(request: Request):
    # ---- 认证：JSON-RPC 语义下用 HTTP 401 + error 体，不用平台统一错误体
    try:
        principal = principal_from_authorization(request.headers.get("Authorization"))
    except Exception as exc:
        return _rpc_error(None, E_INVALID_REQUEST, "凭证缺失、无效或已过期", 401,
                          {"hint": "AgentCard 公开可读；调用 /a2a 需要平台签发的 Bearer token",
                           "type": type(exc).__name__})

    # ---- 解析 JSON-RPC 信封
    try:
        payload = await request.json()
    except Exception:
        return _rpc_error(None, E_PARSE, "请求体不是合法 JSON")
    if not isinstance(payload, dict):
        return _rpc_error(None, E_INVALID_REQUEST, "请求必须是 JSON 对象")

    rid = payload.get("id")
    method = str(payload.get("method") or "")
    params = payload.get("params") or {}
    if not isinstance(params, dict):
        return _rpc_error(rid, E_INVALID_REQUEST, "params 必须是对象")

    svc = _svc(request)
    if method in STREAM_METHODS:
        return _sse_stream(svc, principal, method, params, rid, request)

    result = svc.dispatch(principal, payload)
    return JSONResponse(content=result)


@router.get("/a2a/health", include_in_schema=False)
def a2a_health(request: Request) -> dict:
    """给运维一个「协议层是否在线」的探针，避免只靠 healthz 猜。"""
    svc = _svc(request)
    try:
        count = int(request.app.state.db.scalar("SELECT COUNT(*) FROM a2a_tasks") or 0)
    except Exception:
        count = -1
    return {"ok": True, "protocol_version": svc.agent_card("")["protocolVersion"],
            "tasks": count, "streaming": True, "push_notifications": False}
