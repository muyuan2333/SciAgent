"""沙箱状态与执行路由（`/v1/tools/sandbox/*`）。

两个端点都**只转发**到已配置的云端沙箱，本进程不执行任何用户代码：

- `GET  /v1/tools/sandbox/status`   未配置就如实说未配置，不发请求；
- `POST /v1/tools/sandbox/execute`  要 admin（能执行任意代码，比调工具更宽）。

失败统一返回 200 + `ok=false` + 结构化 error，不把堆栈抛给前端；
参数问题用 400、越权用 403。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from .. import sandbox
from ..errors import err
from ..security import Principal, current_principal

router = APIRouter(prefix="/v1/tools", tags=["tools"])


class ExecuteIn(BaseModel):
    code: str = Field(min_length=1, max_length=sandbox.MAX_CODE_CHARS)
    language: str = Field(default="python", max_length=32)
    #: 单次超时（秒）；不给就用 SCILOOP_SANDBOX_TIMEOUT
    timeout: int | None = Field(default=None, ge=1, le=sandbox.MAX_TIMEOUT)


@router.get("/sandbox/status")
def sandbox_status(request: Request,
                   principal: Principal = Depends(current_principal)) -> dict[str, Any]:
    """云端沙箱的配置与可达性。**不返回 token**，只返回是否有。"""
    return sandbox.status()


@router.post("/sandbox/execute")
def sandbox_execute(body: ExecuteIn, request: Request,
                    principal: Principal = Depends(current_principal)) -> dict[str, Any]:
    """在远程沙箱执行一段代码。

    要 admin：这与「调用已声明的插件工具」不同——没有工具白名单兜底，
    等于允许提交任意代码。执行前落审计，执行结果不回传 token。
    """
    if not principal.has("admin"):
        raise err("FORBIDDEN", "执行沙箱代码需要 admin 角色")
    try:
        request.state.audit.record(
            principal.tenant_id, "sandbox.execute", principal.user_id,
            "sandbox", sandbox.base_url() or "unconfigured",
            after={"language": body.language, "chars": len(body.code),
                   "timeout": sandbox.timeout_seconds(body.timeout)},
            trace_id=getattr(request.state, "trace_id", ""))
    except Exception:
        pass
    return sandbox.execute(body.code, body.language, body.timeout)
