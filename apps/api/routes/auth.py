"""开发/自托管登录端点（补 A3 契约缺口：浏览器无法自行签发 Bearer）。

生产安全约束：
- 仅当 `SCILOOP_ENV != prod` **或** 显式 `SCILOOP_ALLOW_DEV_LOGIN=1` 时开放；
- 生产环境若未放开，端点返回 403，不泄露任何内部信息。

契约：
  POST /v1/auth/dev-login  {tenant_id?, user_id?, roles?, ttl?} -> {token, tenant_id, user_id, expires_in}
  GET  /v1/auth/me         -> {tenant_id, user_id, roles}
"""
from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from ..config import settings
from ..errors import err
from ..security import Principal, current_principal, issue_token

router = APIRouter(prefix="/v1/auth", tags=["auth"])

_DEFAULT_ROLES = ["user", "operator", "admin"]


class DevLoginIn(BaseModel):
    tenant_id: str = Field(default="ui-tenant", min_length=1, max_length=64)
    user_id: str = Field(default="ui-user", min_length=1, max_length=64)
    roles: list[str] | None = None
    ttl: int = Field(default=12 * 3600, ge=60, le=7 * 24 * 3600)


def _dev_login_allowed() -> bool:
    if os.getenv("SCILOOP_ALLOW_DEV_LOGIN", "").strip() in ("1", "true", "yes"):
        return True
    return settings.env_normalized != "prod"


@router.post("/dev-login")
def dev_login(body: DevLoginIn | None = None) -> dict[str, Any]:
    if not _dev_login_allowed():
        raise err("FORBIDDEN", "生产环境未开放开发登录，请接入正式身份提供方")
    data = body or DevLoginIn()
    roles = data.roles if data.roles is not None else list(_DEFAULT_ROLES)
    token = issue_token(data.tenant_id, data.user_id, roles, ttl=data.ttl)
    return {
        "token": token,
        "token_type": "Bearer",
        "tenant_id": data.tenant_id,
        "user_id": data.user_id,
        "roles": roles,
        "expires_in": data.ttl,
    }


@router.get("/me")
def me(principal: Principal = Depends(current_principal)) -> dict[str, Any]:
    return {
        "tenant_id": principal.tenant_id,
        "user_id": principal.user_id,
        "roles": list(principal.roles),
    }
