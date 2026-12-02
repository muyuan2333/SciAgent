"""鉴权与租户隔离。

- Bearer token: HMAC-SHA256 签名的自包含票据（本地/CI），生产可换 OIDC/JWKS，接口不变。
- SSE ticket: 绑定 (tenant_id, run_id, user_id)，防越权订阅（契约 §2.2）。
- 所有资源查询强制 tenant_id 过滤；角色提权写审计。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass, field
from typing import Any

from fastapi import Header, Query, Request

from .config import settings
from .errors import err


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sign(payload: str) -> str:
    return _b64(hmac.new(settings.token_secret.encode(), payload.encode(), hashlib.sha256).digest())


def _make_token(payload: dict, ttl: int = 3600) -> str:
    body = dict(payload)
    body["exp"] = int(time.time()) + ttl
    raw = _b64(json.dumps(body, sort_keys=True, separators=(",", ":")).encode())
    return f"{raw}.{_sign(raw)}"


def _verify_token(token: str) -> dict:
    try:
        raw, sig = token.split(".", 1)
        if not hmac.compare_digest(_sign(raw), sig):
            raise ValueError("bad signature")
        body = json.loads(_unb64(raw))
        if int(body.get("exp", 0)) < int(time.time()):
            raise ValueError("expired")
        return body
    except Exception as exc:
        raise err("UNAUTHORIZED", "登录凭证无效或已过期", str(exc)) from exc


@dataclass(frozen=True)
class Principal:
    tenant_id: str
    user_id: str
    roles: tuple[str, ...] = field(default_factory=tuple)

    def has(self, role: str) -> bool:
        return role in self.roles or "admin" in self.roles

    @classmethod
    def from_token(cls, body: dict) -> "Principal":
        if not body.get("tenant_id") or not body.get("user_id"):
            raise err("UNAUTHORIZED", "凭证缺少租户或用户信息")
        return cls(str(body["tenant_id"]), str(body["user_id"]), tuple(body.get("roles", [])))


def issue_token(tenant_id: str, user_id: str, roles: list[str] | None = None, ttl: int = 3600) -> str:
    return _make_token({"tenant_id": tenant_id, "user_id": user_id, "roles": roles or ["user"]}, ttl)


def issue_sse_ticket(principal: Principal, run_id: str, ttl: int = 900) -> str:
    return _make_token({
        "tenant_id": principal.tenant_id, "user_id": principal.user_id,
        "roles": list(principal.roles), "run_id": run_id, "scope": "sse",
    }, ttl)


def validate_sse_ticket(ticket: str, run_id: str) -> Principal:
    body = _verify_token(ticket)
    if body.get("scope") != "sse" or body.get("run_id") != run_id:
        raise err("FORBIDDEN", "SSE 票据与该 run 不匹配，拒绝订阅")
    return Principal.from_token(body)


def principal_from_authorization(authorization: str | None) -> Principal:
    """从 ``Authorization`` 头解析 Principal。失败抛 ``ApiError``。

    抽成公共函数是为了给 A2A 这类**非平台错误体**的入口复用：
    它们要把失败翻成 JSON-RPC error，但仍得走同一套凭证校验。
    """
    if not authorization or not authorization.lower().startswith("bearer "):
        raise err("UNAUTHORIZED", "缺少 Bearer 凭证")
    return Principal.from_token(_verify_token(authorization.split(" ", 1)[1].strip()))


def current_principal(
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> Principal:
    return principal_from_authorization(authorization)


def require_role(role: str):
    """FastAPI Depends：需要指定角色才能访问。"""
    from fastapi import Depends

    def _dep(p: Principal = Depends(current_principal)) -> Principal:
        if not p.has(role):
            raise err("FORBIDDEN", f"需要 {role} 角色")
        return p
    return _dep


def assert_owner(principal: Principal, resource_tenant_id: str, what: str = "资源") -> None:
    if str(resource_tenant_id) != principal.tenant_id:
        raise err("FORBIDDEN", f"无权访问该{what}")


def request_trace(request: Request) -> str:
    return getattr(request.state, "trace_id", "unknown")
