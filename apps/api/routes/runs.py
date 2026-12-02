"""运行时 API（冻结 v1 五端点 + v1.1 兼容新增）。

契约依据 docs/contracts/api.md：
  §2.1 POST   /v1/runs                          创建 run（幂等 + 配额）
  §2.2 GET    /v1/runs/{id}/events              SSE，Last-Event-ID 续传、逐帧 flush
  §2.3 POST   /v1/runs/{id}/approve             HITL 三态决策 + JSON Merge Patch
  §2.4 GET    /v1/runs/{id}/state               状态快照（脱敏，来自 Checkpointer）
  §2.5 GET    /v1/runs/{id}/artifacts/{name}    产物下载（归属校验）
  §2.7 GET    /v1/runs/{id}/events/history      历史回放（410 后重建水位）
  §0.2 POST   /v1/runs/{id}/sse-ticket          SSE 短期票据（防越权订阅）

禁止项（A3 角色提示词）：SSE 聚合后再发、返回堆栈、裸 CORS。
"""
from __future__ import annotations

import asyncio
import os
import queue
import threading
import time
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from ..errors import err
from ..security import (Principal, current_principal, issue_sse_ticket,
                        validate_sse_ticket)

router = APIRouter(prefix="/v1/runs", tags=["runs"])

SSE_KEEPALIVE_SECONDS = 15.0
SSE_TICKET_TTL = 900
SSE_TICKET_TTL_MAX = 36_000


def _svc(request: Request):
    return request.app.state.runs


def _bus(request: Request):
    return request.app.state.bus


class CreateRunIn(BaseModel):
    goal: str = Field(min_length=1, max_length=4000)
    brief: dict[str, Any] | None = None
    constraints: dict[str, Any] | None = None
    kb_ids: list[str] | None = None
    file_ids: list[str] | None = None
    # 任务分类：literature（文献分析）/ office（通用办公）/ code（代码开发）
    # 留空 = 由后端按目标自动判定；显式指定时用户说了算。
    category: str | None = Field(default=None, pattern="^(literature|office|code)?$")
    priority: int = 0
    # 工作空间归属；留空 = 默认空间（升级前的全部数据都在那里）
    workspace_id: str | None = Field(default=None, max_length=64)


class ApproveIn(BaseModel):
    decision: str = Field(pattern="^(approve|reject|edit)$")
    request_id: str | None = None
    reason: str = ""
    patch: dict[str, Any] | None = None


class CancelIn(BaseModel):
    reason: str = Field(default="", max_length=500)


class FollowupIn(BaseModel):
    question: str = Field(min_length=1, max_length=2000)


class SseTicketIn(BaseModel):
    ttl_seconds: int = SSE_TICKET_TTL


def _resolve_sse_principal(request: Request, run_id: str,
                           ticket: str | None) -> Principal:
    """§0.2 校验顺序：先验签票据 → 再查 run 归属。票据优先于 Bearer。"""
    if ticket:
        principal = validate_sse_ticket(ticket, run_id)
    else:
        header = request.headers.get("Authorization")
        if not header:
            raise err("UNAUTHORIZED", "缺少 SSE 票据或 Bearer 凭证")
        principal = current_principal(header)
    if not _svc(request).exists(principal.tenant_id, run_id):
        # 契约 §0.1：不区分「不存在」与「无权」，统一 404 防探测
        raise err("NOT_FOUND", "run 不存在")
    return principal


@router.post("", status_code=201)
def create_run(body: CreateRunIn, request: Request,
               principal: Principal = Depends(current_principal),
               idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    # 上传文件通过 file_ids 随 run 一起带入；并入 brief 以便 executor 从 brief_json 读回
    brief = dict(body.brief or {})
    if body.file_ids:
        brief["file_ids"] = list(body.file_ids)
    if body.category:
        brief["category"] = body.category
    # 顶层 constraints 以前只进 runs.state_json，编排线程读的是 brief_json，
    # 于是用户写的约束从来没进过 RunContext。并入 brief 让节点与记忆回流都能看到。
    if body.constraints and "constraints" not in brief:
        brief["constraints"] = dict(body.constraints)
    resp = _svc(request).create(
        principal, body.goal, brief, body.constraints,
        body.kb_ids, body.priority, idempotency_key,
        workspace_id=body.workspace_id)
    # 幂等重放：200 而非 201，且 run_id 与首次严格一致（§2.1）
    if resp.get("idempotent"):
        return JSONResponse(status_code=200, content=resp)
    return resp


@router.get("")
def list_runs(request: Request,
              workspace_id: str | None = Query(default=None, max_length=64),
              limit: int = Query(default=50, ge=1, le=200),
              before: str | None = Query(default=None, max_length=40),
              principal: Principal = Depends(current_principal)) -> dict[str, Any]:
    """列 run（前端刷新后恢复列表用）。

    `workspace_id` 不传 = 不过滤（兼容升级前的调用方）；传空串 = 只看默认空间。
    """
    return _svc(request).list_runs(principal.tenant_id, workspace_id, limit, before)


@router.post("/{run_id}/sse-ticket")
def create_sse_ticket(run_id: str, request: Request, body: SseTicketIn | None = None,
                      principal: Principal = Depends(current_principal)):
    if not _svc(request).exists(principal.tenant_id, run_id):
        raise err("NOT_FOUND", "run 不存在")
    ttl = SSE_TICKET_TTL if body is None else int(body.ttl_seconds)
    ttl = max(60, min(SSE_TICKET_TTL_MAX, ttl))
    return {"ticket": issue_sse_ticket(principal, run_id, ttl), "expires_in": ttl}


def _sse_gen(bus: "EventBus", run_id: str, cursor: int, request: Request) -> StreamingResponse:
    """共享 SSE 生成器（§4 的作业级 SSE 复用 run 通道）。"""
    stop = threading.Event()
    q: "queue.Queue[dict | None]" = queue.Queue(maxsize=2000)

    def pump() -> None:
        try:
            for ev in bus.iter_since(run_id, cursor, stop):
                if stop.is_set():
                    break
                q.put(ev)
        finally:
            q.put(None)

    threading.Thread(target=pump, name=f"sse-{run_id}", daemon=True).start()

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
                # 逐帧独立 flush，不做任何聚合（COMMON §5 红线）
                yield bus.sse_line(item)
        finally:
            stop.set()

    return StreamingResponse(gen(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    })


@router.get("/{run_id}/events")
async def stream_events(run_id: str, request: Request,
                        ticket: str | None = Query(default=None),
                        last_event_id_q: int | None = Query(default=None, alias="last_event_id"),
                        last_event_id_h: str | None = Header(default=None, alias="Last-Event-ID")):
    _resolve_sse_principal(request, run_id, ticket)
    bus = _bus(request)
    raw = last_event_id_h if last_event_id_h is not None else last_event_id_q
    try:
        cursor = int(raw) if raw is not None else 0
    except (TypeError, ValueError):
        raise err("CONFLICT", "Last-Event-ID 必须是整数 event_id")
    if cursor < 0:
        raise err("CONFLICT", "Last-Event-ID 不能为负")
    # §2.2：游标早于权威日志保留窗口 → 410，前端走 §2.7 回放重建水位
    if not bus.is_cursor_alive(run_id, cursor):
        raise err("GONE", "断点已超出保留窗口，请用 /events/history 重建")
    return _sse_gen(bus, run_id, cursor, request)


@router.get("/{run_id}/events/history")
def event_history(run_id: str, request: Request,
                  after_event_id: int = Query(default=0, ge=0),
                  cursor: int | None = Query(default=None),
                  limit: int = Query(default=500, ge=1, le=1000),
                  types: str | None = Query(default=None),
                  collapse_llm_delta: bool = Query(default=False),
                  principal: Principal = Depends(current_principal)):
    if not _svc(request).exists(principal.tenant_id, run_id):
        raise err("NOT_FOUND", "run 不存在")
    start = after_event_id if cursor is None else max(cursor, after_event_id)
    wanted = [t.strip() for t in types.split(",") if t.strip()] if types else None
    return _bus(request).read_history(
        run_id, after_event_id=start, limit=limit,
        types=wanted, collapse_llm_delta=collapse_llm_delta)


@router.post("/{run_id}/approve")
def approve(run_id: str, body: ApproveIn, request: Request,
            principal: Principal = Depends(current_principal),
            idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    request_id = body.request_id or idempotency_key
    if not request_id:
        raise err("CONFLICT", "缺少 request_id（或提供 Idempotency-Key）")
    return _svc(request).approve(
        principal, run_id, body.decision, request_id,
        reason=body.reason, patch=body.patch)


@router.post("/{run_id}/cancel")
def cancel_run(run_id: str, request: Request, body: CancelIn | None = None,
               principal: Principal = Depends(current_principal)):
    """请求停止一个 run（v1.1 追加端点）。

    不是抢占式 kill：DB 状态置 cancelled，A9/Demo 执行线程在**节点边界**自查后
    停止后续任务。已在跑的单个节点会自然收尾，因此响应里如实说明这一点。
    对终态 run 调用是幂等的：返回当前状态，不覆盖、不发第二次终态帧。
    """
    return _svc(request).cancel(principal, run_id, reason=(body.reason if body else ""))


@router.post("/{run_id}/followup", status_code=201)
def followup(run_id: str, body: "FollowupIn", request: Request,
             principal: Principal = Depends(current_principal)):
    """针对已完成的 run 追问。复用该 run 的证据池，不重新检索、不推进 DAG。"""
    if not _svc(request).exists(principal.tenant_id, run_id):
        raise err("NOT_FOUND", "run 不存在")
    svc = getattr(request.app.state, "followups", None)
    if svc is None:
        raise err("CONFLICT", "追问服务未装配")
    try:
        return svc.ask(principal, run_id, body.question)
    except ValueError as exc:
        raise err("BAD_REQUEST", str(exc))
    except RuntimeError as exc:
        raise err("INTERNAL", str(exc))


@router.get("/{run_id}/followups")
def list_followups(run_id: str, request: Request,
                   principal: Principal = Depends(current_principal)):
    if not _svc(request).exists(principal.tenant_id, run_id):
        raise err("NOT_FOUND", "run 不存在")
    return request.app.state.followups.list(principal.tenant_id, run_id)


@router.get("/{run_id}/manifest")
def get_manifest(run_id: str, request: Request,
                 principal: Principal = Depends(current_principal)):
    """复现清单。已有就返回落盘版本（与产物一致），没有就现场组装一份。"""
    if not _svc(request).exists(principal.tenant_id, run_id):
        raise err("NOT_FOUND", "run 不存在")
    rows = request.app.state.db.query(
        "SELECT path FROM artifacts WHERE tenant_id=? AND run_id=? AND name='run_manifest.json'",
        (principal.tenant_id, run_id))
    if rows:
        from pathlib import Path
        target = Path(str(rows[0]["path"] or ""))
        if target.is_file():
            import json as _json
            return _json.loads(target.read_text(encoding="utf-8"))
    from ..services.manifest import build_manifest
    try:
        return build_manifest(request.app.state.db, principal.tenant_id, run_id)
    except ValueError as exc:
        raise err("NOT_FOUND", str(exc))


@router.get("/{run_id}/state")
def get_state(run_id: str, request: Request,
              principal: Principal = Depends(current_principal)):
    return _svc(request).state(principal.tenant_id, run_id)


@router.post("/{run_id}/export", status_code=201)
def export_run(run_id: str, request: Request, body: dict | None = None,
               principal: Principal = Depends(current_principal)) -> dict[str, Any]:
    """把本轮正文导出为 Word（产物写入工作空间根目录或数据目录，登记后可在右侧栏下载）。

    这是「把搜到的整理成文档」的正解：正文已经在 review.md 里，不必重跑一轮。
    """
    file_name = str((body or {}).get("file_name") or "")
    return _svc(request).export_docx(principal.tenant_id, run_id, file_name)


@router.get("/{run_id}/artifacts")
def list_artifacts(run_id: str, request: Request,
                  principal: Principal = Depends(current_principal)) -> dict[str, Any]:
    """列出本 run 的产物（右侧栏「本轮产物」用）。

    只给元数据，不带内容：列表可能一次十几条，把正文塞进来既慢又没必要。
    内容仍走 `GET /artifacts/{name}`（带归属校验 + 审计）。
    """
    items = _svc(request).artifacts(principal.tenant_id, run_id)
    return {"run_id": run_id, "items": items, "total": len(items)}


@router.get("/{run_id}/artifacts/{name}")
def download_artifact(run_id: str, name: str, request: Request,
                      principal: Principal = Depends(current_principal)):
    row = _svc(request).artifact(principal.tenant_id, run_id, name)
    path = row.get("path") or ""
    if not path or not os.path.isfile(path):
        raise err("NOT_FOUND", "产物不存在")
    return FileResponse(path, filename=name, media_type="application/octet-stream")


@router.post("/{run_id}/artifacts/{name}/reveal")
def reveal_artifact(run_id: str, name: str, request: Request,
                    principal: Principal = Depends(current_principal)):
    """在系统文件管理器中定位产物（桌面端「打开所在文件夹」）。

    只接受**本 run 已登记**的产物名，不接收任意路径——避免变成任意文件探测接口。
    """
    from ..orchestration.actions import reveal_in_folder

    row = _svc(request).artifact(principal.tenant_id, run_id, name)
    path = row.get("path") or ""
    if not path or not os.path.isfile(path):
        raise err("NOT_FOUND", "产物不存在")
    return {"revealed": reveal_in_folder(path), "path": path}
