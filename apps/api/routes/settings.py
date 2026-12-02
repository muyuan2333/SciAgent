"""模型接入配置接口。

  GET  /v1/settings           读配置（api_key 一律掩码）
  PUT  /v1/settings           写配置（api_key 缺省=保持不变，空串=清除）
  POST /v1/settings/llm/test  用当前配置真调一次模型，验证连通性

写操作要求 admin 角色；响应与日志中不出现明文密钥。
"""
from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from ..errors import err
from ..security import Principal, current_principal
from ..services.llm import LLMClient, LLMError, load_settings, public_view, save_settings

router = APIRouter(prefix="/v1/settings", tags=["settings"])


class LLMSettingsIn(BaseModel):
    base_url: str | None = Field(default=None, max_length=500)
    model: str | None = Field(default=None, max_length=200)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    timeout_seconds: int | None = Field(default=None, ge=5, le=600)
    # None = 不改；"" = 清除；其他 = 覆盖
    api_key: str | None = Field(default=None, max_length=500)


class SettingsIn(BaseModel):
    llm: LLMSettingsIn | None = None


class TestOut(BaseModel):
    ok: bool
    model: str
    latency_ms: int
    reply: str
    error: str = ""


def _require_admin(principal: Principal) -> None:
    if not principal.has("admin"):
        raise err("FORBIDDEN", "需要 admin 角色才能修改模型配置")


@router.get("")
def get_settings(principal: Principal = Depends(current_principal)) -> dict[str, Any]:
    return public_view()


@router.put("")
def put_settings(body: SettingsIn, principal: Principal = Depends(current_principal)) -> dict[str, Any]:
    _require_admin(principal)
    patch: dict[str, Any] = {}
    if body.llm is not None:
        llm_patch: dict[str, Any] = {}
        for field in ("base_url", "model", "temperature", "timeout_seconds"):
            value = getattr(body.llm, field)
            if value is not None:
                llm_patch[field] = value
        if body.llm.api_key is not None:
            key = body.llm.api_key.strip()
            # 前端回传掩码值视为"不修改"，避免把 **** 写成真 key
            if "*" in key:
                pass
            else:
                llm_patch["api_key"] = key
        if llm_patch:
            patch["llm"] = llm_patch

    if patch:
        save_settings(patch)
    return public_view(load_settings())


@router.post("/llm/test")
def test_llm(principal: Principal = Depends(current_principal)) -> TestOut:
    client = LLMClient.from_settings(load_settings())
    if client is None:
        return TestOut(ok=False, model="", latency_ms=0, reply="",
                       error="尚未配置完整：需要 base_url、model 和 api_key")
    started = time.perf_counter()
    try:
        reply = client.chat(
            [{"role": "user", "content": "只回复两个字：正常"}],
            max_tokens=16,
        )
        return TestOut(ok=True, model=client.model,
                       latency_ms=int((time.perf_counter() - started) * 1000),
                       reply=reply[:200])
    except LLMError as exc:
        return TestOut(ok=False, model=client.model,
                       latency_ms=int((time.perf_counter() - started) * 1000),
                       reply="", error=str(exc)[:300])
