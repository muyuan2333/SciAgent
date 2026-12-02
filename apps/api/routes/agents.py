"""多 Agent 并行委派路由。

  POST /v1/agents/fanout   把 N 个目标同时派给 N 个 Agent/插件，等全部到终态后汇总

与 `/v1/plugins/{id}/invoke` 的区别：那个是「调一个工具」，这个是「同时问好几个」。
与 DAG 的区别：DAG 内部节点仍是顺序执行（共享 RunContext 不能并发写），
这里并行的是**不同 Agent 之间的调用**，各自独立、无共享状态。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from ..errors import err
from ..fanout import DEFAULT_CONCURRENCY, DEFAULT_TIMEOUT_SECONDS, FanoutError, run_fanout
from ..security import Principal, current_principal

router = APIRouter(prefix="/v1/agents", tags=["agents"])


class FanoutTargetIn(BaseModel):
    plugin_id: str = Field(min_length=1, max_length=64)
    tool: str = Field(default="send", max_length=80)
    params: dict[str, Any] | None = None
    label: str = Field(default="", max_length=40)


class FanoutIn(BaseModel):
    targets: list[FanoutTargetIn]
    max_concurrency: int = Field(default=DEFAULT_CONCURRENCY, ge=1, le=8)
    timeout_seconds: float = Field(default=DEFAULT_TIMEOUT_SECONDS, ge=1, le=3600)
    #: 可选：给了就把 fanout 的过程事件挂到该 run 的事件流上（界面能看见多路在跑）
    run_id: str | None = Field(default=None, max_length=64)


@router.post("/fanout")
def fanout(body: FanoutIn, request: Request,
           principal: Principal = Depends(current_principal)):
    run_id = (body.run_id or "").strip()
    if run_id and not request.app.state.runs.exists(principal.tenant_id, run_id):
        # 直接挂到别人的 run 上等于把事件写进别人的流里，必须挡
        raise err("NOT_FOUND", "run 不存在")

    try:
        return run_fanout(
            request.app.state.plugins, principal.tenant_id,
            [t.model_dump() for t in body.targets],
            actor=principal.user_id,
            max_concurrency=body.max_concurrency,
            timeout_seconds=body.timeout_seconds,
            bus=request.app.state.bus,
            run_id=run_id,
        )
    except FanoutError as exc:
        raise err("BAD_REQUEST", str(exc))


# ---------------------------------------------------------------- 角色间消息
class MessageIn(BaseModel):
    run_id: str = Field(min_length=1, max_length=64)
    from_role: str = Field(min_length=1, max_length=64)
    to_role: str = Field(min_length=1, max_length=64)
    content: str = Field(min_length=1, max_length=8000)
    kind: str = Field(default="question", max_length=16)
    #: 为真时让 to_role 用模型回一句；没有模型就如实返回 replied=false
    await_reply: bool = False


@router.get("/roles")
def list_roles(request: Request,
               principal: Principal = Depends(current_principal)):
    """可用角色（来自 roster.yaml）。前端挑「发给谁」用，读的是真声明不是硬编码。"""
    from ..orchestration.nodes import peer_roles

    roles = peer_roles()
    return {"roles": roles, "total": len(roles)}


@router.post("/messages", status_code=201)
def send_message(body: MessageIn, request: Request,
                 principal: Principal = Depends(current_principal)):
    """给另一个角色发消息；`await_reply=true` 时同步等一条回复。

    只追加不覆盖：协商过程要能完整回放。跨租户发不了（run 归属校验）。
    """
    from ..orchestration.mailbox import AgentMailbox

    if not request.app.state.runs.exists(principal.tenant_id, body.run_id):
        raise err("NOT_FOUND", "run 不存在")

    mailbox = AgentMailbox(request.app.state.db)
    try:
        sent = mailbox.send(body.run_id, principal.tenant_id, body.from_role,
                            body.to_role, body.content, kind=body.kind)
    except ValueError as exc:
        raise err("BAD_REQUEST", str(exc))

    out: dict[str, Any] = {"message": sent, "replied": False}
    if not body.await_reply:
        return out

    from ..orchestration.nodes import _ask_peer_style_reply  # 惰性导入，避免循环
    reply, reason = _ask_peer_style_reply(body.to_role, body.from_role, body.content)
    if not reply:
        out["reason"] = reason
        return out
    got = mailbox.reply(body.run_id, principal.tenant_id, body.to_role,
                        body.from_role, reply, reply_to=int(sent.get("seq") or 0))
    out.update({"replied": True, "reply": reply, "reply_message": got})
    return out


@router.get("/messages")
def list_messages(run_id: str, request: Request,
                  limit: int = 200,
                  principal: Principal = Depends(current_principal)):
    """按 run 取会话（带租户过滤）。"""
    from ..orchestration.mailbox import AgentMailbox

    if not request.app.state.runs.exists(principal.tenant_id, run_id):
        raise err("NOT_FOUND", "run 不存在")
    mailbox = AgentMailbox(request.app.state.db)
    return {"run_id": run_id, "messages": mailbox.thread(run_id, principal.tenant_id,
                                                        limit=limit)}
