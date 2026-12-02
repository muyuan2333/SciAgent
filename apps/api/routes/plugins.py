"""插件服务路由（契约 §5.6 / RQ-14）：manifest 注册、列表、OpenAPI 导入、运行时调用、删除。

- manifest 必填：id/name/version/author/entry/permissions/data_policy/risk_level/rate_limit
- 调用链：熔断 -> 限流 -> 风险分级（high 强制 HITL）-> 出网白名单 -> 执行
- 所有异常吞掉并转结构化返回，不拖垮主流程
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from ..errors import err
from ..security import Principal, current_principal, require_role

router = APIRouter(prefix="/v1/plugins", tags=["plugins"])


def _svc(request: Request):
    return request.app.state.plugins


class ManifestIn(BaseModel):
    plugin_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    version: str = Field(min_length=1, max_length=32)
    author: str | None = None
    entry: dict[str, Any]
    permissions: list[str] | None = None
    data_policy: dict[str, Any]
    risk_level: str
    hitl_required: bool = False
    rate_limit: dict[str, Any] | None = None


class ImportOpenAPIIn(BaseModel):
    url: str = Field(min_length=1)
    plugin_id: str | None = None
    name: str | None = None


class InvokeIn(BaseModel):
    tool: str = Field(min_length=1)
    params: dict[str, Any] | None = None
    #: 可选：按某个工作空间的根目录做路径围栏（不给则不限路径）
    workspace_id: str | None = Field(default=None, max_length=64)
    #: 已废弃的布尔放行位：现在不再能跳过闸门，只在报错文案里区分「没申请」与「授权无效」
    hitl_approved: bool = False
    #: high 风险工具的执行凭证（POST /{plugin_id}/hitl-request 拿到，一次性）
    hitl_request_id: str | None = Field(default=None, max_length=64)


class HitlRequestIn(BaseModel):
    tool: str = Field(min_length=1, max_length=80)
    params: dict[str, Any] | None = None
    reason: str = Field(default="", max_length=300)
    #: 授权单有效期（秒）；默认 10 分钟，够人看一眼再点批准
    ttl_seconds: int = Field(default=600, ge=30, le=3600)


class HitlDecideIn(BaseModel):
    decision: str = Field(pattern="^(approve|reject)$")
    reason: str = Field(default="", max_length=300)


class McpProbeIn(BaseModel):
    command: str | None = Field(default=None, max_length=200)
    args: list[str] | None = None
    cwd: str | None = Field(default=None, max_length=500)
    # HTTP 传输（streamable HTTP）：给了 url 就忽略 command
    url: str | None = Field(default=None, max_length=800)


class McpInstallIn(BaseModel):
    preset_id: str = Field(min_length=1, max_length=64)
    params: dict[str, Any] | None = None
    tools: list[str] | None = None


class McpImportIn(BaseModel):
    config: Any = None            # 字符串或已解析对象（mcpServers 结构）
    tools: list[str] | None = None


class A2AProbeIn(BaseModel):
    url: str = Field(min_length=1, max_length=800)
    bearer: str | None = Field(default=None, max_length=800)


class A2AConnectIn(A2AProbeIn):
    plugin_id: str | None = Field(default=None, max_length=64)
    name: str | None = Field(default=None, max_length=128)
    skills: list[str] | None = None
    task_timeout: float | None = None


class MCPResourceReadIn(BaseModel):
    #: 资源 URI，由 MCP 服务端定义（file:// / https:// / 自定义 scheme 都可能）
    uri: str = Field(min_length=1, max_length=800)


class MCPPromptGetIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    arguments: dict[str, Any] | None = None


@router.get("/mcp/presets")
def mcp_presets(principal: Principal = Depends(current_principal)):
    """预置 MCP 模板 + 常用目录（供「一键接入」渲染）。"""
    from plugins.mcp_presets import PRESETS, env_dirs

    if not hasattr(principal, "tenant_id"):
        raise err("UNAUTHORIZED", "未登录")
    return {"presets": PRESETS, "env_dirs": env_dirs()}


@router.post("/mcp/install")
def mcp_install(body: McpInstallIn, request: Request,
                principal: Principal = Depends(current_principal)):
    """按模板一键接入：解析参数 → 探测工具 → 注册插件。"""
    if not principal.has("admin"):
        raise err("FORBIDDEN", "接入 MCP 需要 admin 角色（会启动本地子进程）")
    from plugins.mcp_client import MCPError, probe
    from plugins.mcp_presets import PRESET_BY_ID, default_manifest, resolve_preset

    preset = PRESET_BY_ID.get(body.preset_id)
    if preset is None:
        raise err("NOT_FOUND", "预置模板不存在")
    try:
        entry = resolve_preset(preset, body.params or {})
    except ValueError as exc:
        raise err("BAD_REQUEST", str(exc))

    try:
        info = probe(entry["command"], entry.get("args") or [],
                     cwd=entry.get("cwd"))
    except MCPError as exc:
        raise err("BAD_REQUEST", f"连接失败：{exc}")
    if not info.get("ok"):
        raise err("BAD_REQUEST", str(info.get("error") or "连接失败"))

    all_tools = [t["name"] for t in info.get("tools") or []]
    chosen = [t for t in (body.tools or all_tools) if t in all_tools]
    meta = [{k: t.get(k) for k in ("name", "description", "input_schema")}
            for t in info.get("tools") or [] if t["name"] in chosen]
    # 用英文 preset id 当 plugin_id：中文名 slug 后容易撞车
    manifest = default_manifest(preset["name"], entry, tools=chosen, tool_meta=meta,
                               plugin_id=f"mcp.{preset['id']}")
    manifest["risk_level"] = preset.get("risk_level") or "medium"
    try:
        saved = _svc(request).register(principal.tenant_id, manifest)
    except ValueError as exc:
        raise err("BAD_REQUEST", str(exc))
    return {"ok": True, "plugin_id": manifest["id"], "server": info.get("server"),
            "tools": chosen, "manifest": saved}


@router.post("/mcp/import")
def mcp_import(body: McpImportIn, request: Request,
               principal: Principal = Depends(current_principal)):
    """粘贴 mcpServers 配置批量导入：逐个探测 → 注册，失败的单独返回不整体失败。"""
    if not principal.has("admin"):
        raise err("FORBIDDEN", "接入 MCP 需要 admin 角色（会启动本地子进程）")
    from plugins.mcp_client import MCPError, probe
    from plugins.mcp_presets import default_manifest, parse_mcp_config

    try:
        servers = parse_mcp_config(body.config)
    except ValueError as exc:
        raise err("BAD_REQUEST", str(exc))

    results: list[dict[str, Any]] = []
    for item in servers:
        name, entry = item["name"], item["entry"]
        try:
            if entry.get("url"):
                from plugins.mcp_client import probe_http
                info = probe_http(entry["url"])
            else:
                info = probe(entry["command"], entry.get("args") or [],
                             cwd=entry.get("cwd"))
            if not info.get("ok"):
                results.append({"name": name, "ok": False,
                                "error": str(info.get("error") or "连接失败")})
                continue
            all_tools = [t["name"] for t in info.get("tools") or []]
            chosen = [t for t in (body.tools or all_tools) if t in all_tools]
            meta = [{k: t.get(k) for k in ("name", "description", "input_schema")}
                    for t in info.get("tools") or [] if t["name"] in chosen]
            manifest = default_manifest(name, entry, tools=chosen, tool_meta=meta)
            _svc(request).register(principal.tenant_id, manifest)
            results.append({"name": name, "ok": True,
                            "plugin_id": manifest["id"],
                            "tools": chosen, "server": info.get("server")})
        except MCPError as exc:
            results.append({"name": name, "ok": False, "error": str(exc)[:300]})
        except ValueError as exc:
            results.append({"name": name, "ok": False, "error": str(exc)[:300]})
        except Exception as exc:                    # 单个失败不影响其他
            results.append({"name": name, "ok": False,
                            "error": f"{type(exc).__name__}: {exc}"[:300]})

    return {"results": results,
            "registered": sum(1 for r in results if r.get("ok")),
            "total": len(results)}


@router.post("/mcp/probe")
def probe_mcp(body: McpProbeIn,
              principal: Principal = Depends(current_principal)):
    """连接一个 stdio MCP server 并列出工具（注册前的连通性检查）。

    会真的启动一个子进程，因此要求 admin；命令受白名单约束。
    """
    if not principal.has("admin"):
        raise err("FORBIDDEN", "接入 MCP 需要 admin 角色（会启动本地子进程）")
    from plugins.mcp_client import MCPError, probe, probe_http

    if not body.command and not body.url:
        raise err("BAD_REQUEST", "需要提供 command（stdio）或 url（HTTP）")
    try:
        if body.url:
            return probe_http(body.url)
        return probe(body.command or "", body.args or [], cwd=body.cwd)
    except MCPError as exc:
        return {"ok": False, "error": str(exc)[:300], "tools": []}
    except Exception as exc:                       # 不把堆栈抛给前端
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300], "tools": []}


@router.post("/a2a/probe")
def probe_a2a(body: A2AProbeIn,
              principal: Principal = Depends(current_principal)):
    """拉远端 AgentCard，列出它声明的 skills（接入前的连通性检查）。"""
    from plugins.a2a_client import A2AError, probe

    try:
        return probe(body.url, bearer=body.bearer or "")
    except A2AError as exc:
        return {"ok": False, "error": str(exc)[:300], "tools": []}
    except Exception as exc:                       # 不把堆栈抛给前端
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300], "tools": []}


@router.post("/a2a/connect", status_code=201)
def connect_a2a(body: A2AConnectIn, request: Request,
                principal: Principal = Depends(current_principal)):
    """探测 + 一步注册成 a2a 插件（不需要先手写 manifest）。"""
    if not principal.has("admin"):
        raise err("FORBIDDEN", "接入 A2A 需要 admin 角色（会把目标文本发给远端 Agent）")
    from plugins.a2a_client import A2AError, probe
    from plugins.mcp_presets import default_plugin_id

    try:
        info = probe(body.url, bearer=body.bearer or "")
    except A2AError as exc:
        raise err("BAD_REQUEST", f"探测失败：{exc}")
    except Exception as exc:
        raise err("BAD_REQUEST", f"探测失败：{type(exc).__name__}: {exc}")
    if not info.get("ok"):
        raise err("BAD_REQUEST", str(info.get("error") or "远端 AgentCard 不可用"))

    all_skills = info.get("tools") or []
    chosen = [str(s) for s in (body.skills or []) if str(s).strip()] or \
             [str(t.get("name")) for t in all_skills]
    if not chosen:
        raise err("BAD_REQUEST", "远端 Agent 没有声明任何 skill")
    meta = [t for t in all_skills if str(t.get("name")) in chosen]
    agent_name = str((info.get("agent") or {}).get("name") or body.url)
    entry: dict[str, Any] = {
        "type": "a2a", "url": body.url, "tools": chosen, "tool_meta": meta,
    }
    if body.bearer:
        entry["bearer"] = body.bearer
    if body.task_timeout:
        entry["task_timeout"] = float(body.task_timeout)
    manifest = {
        "id": body.plugin_id or default_plugin_id(agent_name, prefix="a2a"),
        "name": body.name or f"A2A · {agent_name}",
        "version": "1.0.0",
        "author": "a2a",
        "entry": entry,
        # A2A 必然把目标文本发给远端 Agent —— 如实声明，不写成 none 假装不出网
        "permissions": [],
        "data_policy": {"outbound": "metadata", "regions": ["cn"]},
        "risk_level": "medium",
        "rate_limit": {"rps": 5, "daily": 500},
    }
    try:
        summary = _svc(request).register(principal.tenant_id, manifest)
    except ValueError as exc:
        raise err("BAD_REQUEST", str(exc))
    summary["agent"] = info.get("agent")
    summary["protocol_version"] = info.get("protocol_version")
    return summary


@router.post("/manifests", status_code=201)
def register_manifest(body: ManifestIn, request: Request,
                      principal: Principal = Depends(current_principal)):
    manifest = body.model_dump(exclude_none=True)
    # 路由层用 `plugin_id`（与契约一致），校验层要 `id`
    manifest["id"] = manifest.pop("plugin_id")
    entry = manifest.get("entry") if isinstance(manifest.get("entry"), dict) else {}
    if str(entry.get("type") or "") == "mcp" and not principal.has("admin"):
        # MCP 会启动本地子进程，权限门槛必须高于普通插件
        raise err("FORBIDDEN", "接入 MCP 需要 admin 角色")
    try:
        return _svc(request).register(principal.tenant_id, manifest)
    except ValueError as exc:
        raise err("BAD_REQUEST", str(exc))


@router.get("")
def list_plugins(request: Request,
                 principal: Principal = Depends(current_principal)):
    return _svc(request).list_plugins(principal.tenant_id)


# ---------------------------------------------------------------- HITL 授权单
# 注意路由顺序：这两条必须排在 GET /{plugin_id} 之前，否则 /v1/plugins/hitl
# 会被当成 plugin_id="hitl" 的查询。

def _db(request: Request):
    return request.app.state.db


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _grant_view(row: Any) -> dict:
    r = dict(row)
    # 参数正文不往外吐（可能含敏感值），只给指纹前缀
    return {
        "request_id": r["request_id"], "plugin_id": r["plugin_id"],
        "tool_name": r["tool_name"], "risk_level": r["risk_level"],
        "status": r["status"], "reason": r.get("reason") or "",
        "params_hash": str(r.get("params_hash") or "")[:12],
        "requested_by": r["requested_by"], "decided_by": r.get("decided_by"),
        "decided_at": r.get("decided_at"), "consumed_at": r.get("consumed_at"),
        "expires_at": r["expires_at"], "created_at": r["created_at"],
    }


@router.post("/{plugin_id}/hitl-request", status_code=201)
def create_hitl_request(plugin_id: str, body: HitlRequestIn, request: Request,
                        principal: Principal = Depends(current_principal)):
    """为一次高风险调用申请授权单。批准后由调用方带 ``hitl_request_id`` 执行一次。"""
    manifest = _svc(request).get(principal.tenant_id, plugin_id)
    if manifest is None:
        raise err("NOT_FOUND", "插件不存在")
    if not manifest.get("enabled", True):
        raise err("BAD_REQUEST", "插件未启用")
    if str(manifest.get("risk_level") or "") != "high":
        raise err("BAD_REQUEST",
                  "该插件不是 high 风险，不需要授权单；直接 invoke 即可")

    import uuid as _uuid
    from datetime import datetime, timedelta, timezone
    request_id = "hitl_" + _uuid.uuid4().hex[:20]
    created = _now_iso()
    expires = (datetime.now(timezone.utc) + timedelta(seconds=body.ttl_seconds)) \
        .strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    params_hash = _svc(request).params_hash(body.params or {})
    _db(request).execute(
        "INSERT INTO plugin_hitl_grants (tenant_id, request_id, plugin_id, tool_name, "
        "risk_level, params_hash, status, reason, requested_by, expires_at, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (principal.tenant_id, request_id, plugin_id, body.tool, "high", params_hash,
         "pending", body.reason, principal.user_id, expires, created))
    row = _db(request).query(
        "SELECT * FROM plugin_hitl_grants WHERE tenant_id=? AND request_id=?",
        (principal.tenant_id, request_id))
    return _grant_view(row[0])


@router.get("/hitl")
def list_hitl(request: Request, status: str | None = Query(default=None),
              limit: int = Query(default=50, ge=1, le=200),
              principal: Principal = Depends(current_principal)):
    """授权单列表。普通用户只看自己申请的，admin 看全租户。"""
    sql = "SELECT * FROM plugin_hitl_grants WHERE tenant_id=?"
    args: list[Any] = [principal.tenant_id]
    if status:
        sql += " AND status=?"
        args.append(status)
    if not principal.has("admin"):
        sql += " AND requested_by=?"
        args.append(principal.user_id)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    rows = _db(request).query(sql, tuple(args))
    return {"grants": [_grant_view(r) for r in rows], "total": len(rows)}


@router.post("/hitl/{request_id}/decide")
def decide_hitl(request_id: str, body: HitlDecideIn, request: Request,
                principal: Principal = Depends(require_role("admin"))):
    """裁决授权单。生产建议开四眼原则（SCILOOP_HITL_FOUR_EYES=1）。"""
    import os
    rows = _db(request).query(
        "SELECT * FROM plugin_hitl_grants WHERE tenant_id=? AND request_id=?",
        (principal.tenant_id, request_id))
    if not rows:
        raise err("NOT_FOUND", "授权单不存在")
    grant = dict(rows[0])
    if grant["status"] != "pending":
        # 幂等：重复裁决同一结果直接返回，不报错
        if (grant["status"] == "approved" and body.decision == "approve") or \
           (grant["status"] == "rejected" and body.decision == "reject"):
            return {**_grant_view(grant), "idempotent": True}
        raise err("CONFLICT", f"授权单当前状态为 {grant['status']}，不能再次裁决")

    four_eyes = (os.getenv("SCILOOP_HITL_FOUR_EYES", "0") or "").strip().lower() \
        in ("1", "true", "yes", "on")
    self_approved = str(grant["requested_by"]) == principal.user_id
    if four_eyes and self_approved:
        raise err("FORBIDDEN",
                  "四眼原则已开启：申请人不能批准自己的授权单")

    ts = _now_iso()
    new_status = "approved" if body.decision == "approve" else "rejected"
    _db(request).execute(
        "UPDATE plugin_hitl_grants SET status=?, decided_by=?, decided_at=?, reason=? "
        "WHERE tenant_id=? AND request_id=? AND status='pending'",
        (new_status, principal.user_id, ts,
         (body.reason or grant.get("reason") or "")[:300],
         principal.tenant_id, request_id))
    request.app.state.audit.record(
        principal.tenant_id, f"plugin.hitl.{body.decision}", principal.user_id,
        "plugin_hitl", request_id,
        before={"status": "pending"},
        after={"status": new_status, "self_approved": self_approved,
               "plugin_id": grant["plugin_id"], "tool_name": grant["tool_name"]})
    row = _db(request).query(
        "SELECT * FROM plugin_hitl_grants WHERE tenant_id=? AND request_id=?",
        (principal.tenant_id, request_id))
    return {**_grant_view(row[0]), "self_approved": self_approved, "idempotent": False}


@router.get("/{plugin_id}")
def get_plugin(plugin_id: str, request: Request,
               principal: Principal = Depends(current_principal)):
    row = _svc(request).get(principal.tenant_id, plugin_id)
    if row is None:
        raise err("NOT_FOUND", "插件不存在")
    return row


@router.post("/import-openapi", status_code=202)
def import_openapi(body: ImportOpenAPIIn, request: Request,
                   principal: Principal = Depends(current_principal)):
    """接入 URL 规范，当前无安全的获取与逐工具授权服务时明确拒绝。"""
    result = _svc(request).import_openapi(
        principal.tenant_id, body.url, plugin_id=body.plugin_id, name=body.name)
    if not result.get("ok", True):
        raise err("BAD_REQUEST", result.get("message") or "OpenAPI 导入不可用")
    return result


@router.post("/{plugin_id}/invoke")
def invoke_plugin(plugin_id: str, body: InvokeIn, request: Request,
                  principal: Principal = Depends(current_principal)):
    """运行时调用。high 风险必须带有效 ``hitl_request_id``（一次性授权单）。"""
    from ..services.workspaces import WorkspaceService

    root = WorkspaceService(request.app.state.db).root_of(
        principal.tenant_id, body.workspace_id)
    out = _svc(request).invoke(
        principal.tenant_id, plugin_id, body.tool, body.params or {},
        actor=principal.user_id, hitl_approved=body.hitl_approved,
        hitl_request_id=body.hitl_request_id or "", workspace_root=root)
    if out.get("error") in ("HITL_REQUIRED", "HITL_GRANT_INVALID"):
        raise err("HITL_REQUIRED", out.get("message") or "高风险操作需人工批准")
    return out


@router.delete("/{plugin_id}")
def unregister_plugin(plugin_id: str, request: Request,
                      principal: Principal = Depends(current_principal)):
    ok = _svc(request).unregister(principal.tenant_id, plugin_id)
    if not ok:
        raise err("NOT_FOUND", "插件不存在")
    return {"unregistered": True}


@router.get("/{plugin_id}/circuit")
def circuit_state(plugin_id: str, request: Request,
                  principal: Principal = Depends(current_principal)):
    return _svc(request).circuit_state(principal.tenant_id, plugin_id)


# ---------------------------------------------------------------- MCP 资源 / 提示词
def _raise_for_mcp(out: dict[str, Any]) -> dict[str, Any]:
    """把运行时的错误码映射成 HTTP 状态；成功原样返回。"""
    code = out.get("error")
    if code == "NOT_FOUND":
        raise err("NOT_FOUND", out.get("message") or "插件不存在")
    if code == "PLUGIN_DISABLED":
        raise err("CONFLICT", out.get("message") or "插件已停用")
    if code == "NOT_MCP":
        raise err("BAD_REQUEST", out.get("message") or "该插件不是 MCP 类型")
    if code == "BAD_REQUEST":
        raise err("BAD_REQUEST", out.get("message") or "参数不合法")
    return out


@router.get("/{plugin_id}/mcp/resources")
def mcp_resources(plugin_id: str, request: Request,
                  principal: Principal = Depends(current_principal)):
    """列这个 MCP server 暴露的资源。

    服务端没声明 `resources` 能力时返回 `supported=false` 而不是报错——
    「没有这个能力」与「连接坏了」必须分得开，否则前端会把正常 server 标红。
    """
    return _raise_for_mcp(_svc(request).mcp_resources(principal.tenant_id, plugin_id))


@router.post("/{plugin_id}/mcp/resources/read")
def mcp_read_resource(plugin_id: str, body: MCPResourceReadIn, request: Request,
                      principal: Principal = Depends(current_principal)):
    """读一个资源的内容（纯文本）。

    要 admin：资源不像工具那样受 `entry.tools` 白名单约束，等于「让 server 按 URI
    取任意东西」，比调用已声明的工具更宽，所以收紧到管理员。
    """
    if not principal.has("admin"):
        raise err("FORBIDDEN", "读取 MCP 资源需要 admin 角色")
    return _raise_for_mcp(_svc(request).mcp_read_resource(
        principal.tenant_id, plugin_id, body.uri))


@router.get("/{plugin_id}/mcp/prompts")
def mcp_prompts(plugin_id: str, request: Request,
                principal: Principal = Depends(current_principal)):
    """列这个 MCP server 提供的提示词模板。"""
    return _raise_for_mcp(_svc(request).mcp_prompts(principal.tenant_id, plugin_id))


@router.post("/{plugin_id}/mcp/prompts/get")
def mcp_get_prompt(plugin_id: str, body: MCPPromptGetIn, request: Request,
                   principal: Principal = Depends(current_principal)):
    """渲染一个提示词模板并返回文本（图片等非文本内容给占位）。"""
    return _raise_for_mcp(_svc(request).mcp_get_prompt(
        principal.tenant_id, plugin_id, body.name, body.arguments or {}))


@router.post("/{plugin_id}/circuit/reset")
def reset_circuit(plugin_id: str, request: Request,
                  principal: Principal = Depends(require_role("operator"))):
    return _svc(request).reset_circuit(principal.tenant_id, plugin_id)
