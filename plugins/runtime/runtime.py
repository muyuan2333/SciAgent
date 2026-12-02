"""插件运行时（RQ-14）：注册/热插拔、出网白名单、限流、熔断降级、HITL、审计。

设计要点
--------
* ``db`` 为鸭子类型接口（query/execute/scalar/transaction/now），**不 import apps.api**；
  SQL 用 SQLite/PG 兼容写法，占位符 ``?``，所有表带 ``tenant_id``。
* ``invoke`` 把所有异常吞掉并转成结构化返回，**绝不抛到调用方、绝不返回堆栈**；
  插件失败不得拖垮主流程（熔断 + 降级）。
* 限流为「本地进程内滑动窗口」——生产应替换为 Redis 等集中式计数。
* 熔断：连续失败 >= 5 次打开 60 秒，打开期间直接降级返回。
* ``high`` 风险调用前必须经 ``hitl_gate`` 批准；未注入 gate 时一律拒绝。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from collections import deque
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import urlsplit
import urllib.request

from ..manifest.schema import (
    PLUGIN_SCHEMA_SQL,
    extract_network_domains,
    validate_manifest,
)
from ..manifest.model import PluginManifest
from ..mcp_client import MCPError, flatten_resource
from ..paths import guard as _path_guard
from ..openapi_adapter.adapter import import_openapi as _import_openapi

TOOL_RISK_LEVELS: tuple[str, ...] = ("low", "medium", "high")

CIRCUIT_FAILURE_THRESHOLD = 5
CIRCUIT_OPEN_SECONDS = 60.0
HTTP_TIMEOUT = 5.0


def _url_host(url: str) -> str:
    s = str(url).strip()
    if not s:
        return ""
    if "://" not in s:
        s = "//" + s
    try:
        return (urlsplit(s).hostname or "").lower()
    except Exception:
        return ""


def _host_allowed(host: str, domains: list[str]) -> bool:
    if not host:
        return False
    for d in domains:
        d = d.strip().lower()
        if d and (host == d or host.endswith("." + d)):
            return True
    return False


def _parse_iso_ts(value: Any) -> float:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


class PluginRuntime:
    """插件运行时。构造接收 db / emit / hitl_gate，均由调用方注入。"""

    def __init__(self, db: Any, emit: Callable | None = None,
                 hitl_gate: Callable | None = None):
        self._db = db
        self._emit = emit
        self._hitl_gate = hitl_gate
        # 本地限流：进程内滑动窗口（生产应换 Redis 集中计数）
        # 插件 invoke 走 FastAPI 线程池，多线程会同时读写同一个 deque；
        # setdefault + 裁剪 + append 不是原子的，不加锁会让 rps 限流被并发穿透。
        self._rate_windows: dict[tuple[str, str], deque] = {}
        self._rate_lock = threading.Lock()
        # 执行器：openapi 默认真实 HTTP；mcp/a2a/webhook 走可注入 handler
        self._handlers: dict[str, Callable] = {
            "openapi": self._openapi_handler,
            "mcp": self._mcp_handler,
            "a2a": self._a2a_handler,
            "webhook": self._unhandled,
        }
        # MCP：一个 server 进程复用到多次调用，冷启动（npx 下载）太贵
        self._mcp_clients: dict[str, Any] = {}
        self._mcp_lock = threading.Lock()
        # A2A：无连接可复用，但 AgentCard 值得缓存（每次调用都拉一遍太浪费）
        self._a2a_clients: dict[str, Any] = {}
        self._a2a_lock = threading.Lock()
        self.ensure_schema()

    # ------------------------------------------------------------------ schema
    def ensure_schema(self) -> None:
        """按 PLUGIN_SCHEMA_SQL 建表（幂等、失败静默，由后续调用兜底）。"""
        for sql in PLUGIN_SCHEMA_SQL:
            try:
                self._db.execute(sql)
            except Exception:
                pass

    # ------------------------------------------------------------------ 注入
    def set_handler(self, entry_type: str, handler: Callable) -> None:
        """注入 mcp/webhook（或覆盖 openapi）执行器。

        handler 签名 ``(manifest, tool_name, params, trace_id) -> dict``，
        返回 ``{"ok": True, "result": ...}`` 表示成功，其余视为失败。
        """
        if callable(handler):
            self._handlers[str(entry_type)] = handler

    # ------------------------------------------------------------------ 工具
    def _now(self) -> str:
        try:
            return str(self._db.now())
        except Exception:
            return datetime.now(timezone.utc).isoformat()

    def _transaction(self):
        tx = getattr(self._db, "transaction", None)
        if callable(tx):
            try:
                return tx()
            except Exception:
                return nullcontext()
        return nullcontext()

    def _safe_emit(self, event_type: str, payload: dict) -> None:
        if not callable(self._emit):
            return
        try:
            self._emit(event_type, payload)
        except Exception:
            pass

    @staticmethod
    def _summary(m: dict) -> dict:
        entry = m.get("entry") if isinstance(m.get("entry"), dict) else {}
        tools = entry.get("tools") if isinstance(entry, dict) else None
        meta = entry.get("tool_meta") if isinstance(entry, dict) else None
        return {
            "plugin_id": m.get("id"),
            "name": m.get("name"),
            "version": m.get("version"),
            "author": m.get("author"),
            "entry_type": entry.get("type") if isinstance(entry, dict) else None,
            "risk_level": m.get("risk_level"),
            "enabled": bool(m.get("enabled", True)),
            "hitl_required": bool(m.get("hitl_required", False)),
            # 编排层要靠这两项发现「这个插件能干什么」
            "tools": tools if isinstance(tools, list) else [],
            "tool_meta": meta if isinstance(meta, list) else [],
        }

    # ------------------------------------------------------------------ 生命周期
    def register(self, tenant_id: str, manifest: dict) -> dict:
        """校验 + 落库；同一 plugin_id 的新 version 直接覆盖（热插拔，无需重启）。

        校验失败抛 ``ValueError``（可展示原因、不含堆栈）。返回不含敏感字段的摘要。
        """
        normalized = validate_manifest(manifest)
        pm = PluginManifest(**normalized)
        row = pm.to_db_row(tenant_id)
        now = self._now()
        with self._transaction():
            try:
                existing = self._db.query(
                    "SELECT id FROM plugin_manifests WHERE tenant_id=? AND plugin_id=?",
                    (tenant_id, pm.id),
                )
            except Exception:
                existing = []
            if existing:
                self._db.execute(
                    "UPDATE plugin_manifests SET version=?, manifest_json=?, "
                    "risk_level=?, enabled=?, updated_at=? "
                    "WHERE tenant_id=? AND plugin_id=?",
                    (pm.version, row["manifest_json"], pm.risk_level,
                     row["enabled"], now, tenant_id, pm.id),
                )
            else:
                self._db.execute(
                    "INSERT INTO plugin_manifests "
                    "(tenant_id, plugin_id, version, manifest_json, risk_level, "
                    " enabled, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                    (tenant_id, pm.id, pm.version, row["manifest_json"],
                     pm.risk_level, row["enabled"], now, now),
                )
        # 热插拔：清掉该插件的旧限流窗口（与限流检查共用同一把锁）
        with self._rate_lock:
            self._rate_windows.pop((tenant_id, pm.id), None)
        self._safe_emit("plugin.registered", {
            "tenant_id": tenant_id, "plugin_id": pm.id,
            "version": pm.version, "risk_level": pm.risk_level,
        })
        return self._summary(normalized)

    def import_openapi(self, tenant_id: str, url: str, plugin_id: str | None = None,
                       name: str | None = None) -> dict:
        """URL 导入尚未接入规范获取与逐工具授权，明确返回不可用。"""
        return {"ok": False, "error": "OPENAPI_IMPORT_UNAVAILABLE",
                "message": "URL 导入尚未接入规范获取服务，请使用 MCP 或手动注册插件"}

    def unregister(self, tenant_id: str, plugin_id: str) -> bool:
        try:
            with self._transaction():
                n = self._db.execute(
                    "DELETE FROM plugin_manifests WHERE tenant_id=? AND plugin_id=?",
                    (tenant_id, plugin_id),
                )
                self._db.execute(
                    "DELETE FROM plugin_circuit WHERE tenant_id=? AND plugin_id=?",
                    (tenant_id, plugin_id),
                )
            with self._rate_lock:
                self._rate_windows.pop((tenant_id, plugin_id), None)
            self._safe_emit("plugin.unregistered", {
                "tenant_id": tenant_id, "plugin_id": plugin_id,
            })
            return bool(n)
        except Exception:
            return False

    def list_plugins(self, tenant_id: str) -> list[dict]:
        try:
            rows = self._db.query(
                "SELECT manifest_json, enabled FROM plugin_manifests "
                "WHERE tenant_id=? ORDER BY plugin_id",
                (tenant_id,),
            )
        except Exception:
            return []
        out: list[dict] = []
        for r in rows or []:
            try:
                m = json.loads(r["manifest_json"])
                m["enabled"] = bool(r.get("enabled", 1))
                out.append(self._summary(m))
            except Exception:
                continue
        return out

    def get(self, tenant_id: str, plugin_id: str) -> dict | None:
        """返回规范化后的完整 manifest（含 enabled/时间戳），供 invoke 使用。"""
        try:
            rows = self._db.query(
                "SELECT manifest_json, enabled, created_at, updated_at "
                "FROM plugin_manifests WHERE tenant_id=? AND plugin_id=?",
                (tenant_id, plugin_id),
            )
        except Exception:
            return None
        if not rows:
            return None
        r = rows[0]
        try:
            m = json.loads(r["manifest_json"])
        except Exception:
            return None
        m["enabled"] = bool(r.get("enabled", 1))
        m["created_at"] = r.get("created_at")
        m["updated_at"] = r.get("updated_at")
        return m

    # ------------------------------------------------------------------ 熔断
    def _read_circuit(self, tenant_id: str, plugin_id: str) -> dict:
        try:
            rows = self._db.query(
                "SELECT failures, opened_at, state FROM plugin_circuit "
                "WHERE tenant_id=? AND plugin_id=?",
                (tenant_id, plugin_id),
            )
            if rows:
                r = rows[0]
                return {
                    "failures": int(r.get("failures") or 0),
                    "opened_at": r.get("opened_at") or "",
                    "state": r.get("state") or "closed",
                }
        except Exception:
            pass
        return {"failures": 0, "opened_at": "", "state": "closed"}

    def _write_circuit(self, tenant_id: str, plugin_id: str, failures: int,
                       opened_at: str, state: str) -> None:
        with self._transaction():
            n = self._db.execute(
                "UPDATE plugin_circuit SET failures=?, opened_at=?, state=? "
                "WHERE tenant_id=? AND plugin_id=?",
                (failures, opened_at, state, tenant_id, plugin_id),
            )
            if not n:
                self._db.execute(
                    "INSERT INTO plugin_circuit "
                    "(tenant_id, plugin_id, failures, opened_at, state) "
                    "VALUES (?,?,?,?,?)",
                    (tenant_id, plugin_id, failures, opened_at, state),
                )

    def _circuit_is_open(self, circ: dict) -> bool:
        if circ.get("state") != "open":
            return False
        opened = _parse_iso_ts(circ.get("opened_at"))
        if opened <= 0:
            return False
        return (time.time() - opened) < CIRCUIT_OPEN_SECONDS

    def _record_failure(self, tenant_id: str, plugin_id: str) -> None:
        try:
            circ = self._read_circuit(tenant_id, plugin_id)
            failures = circ["failures"] + 1
            if failures >= CIRCUIT_FAILURE_THRESHOLD:
                self._write_circuit(tenant_id, plugin_id, failures,
                                    self._now(), "open")
            else:
                self._write_circuit(tenant_id, plugin_id, failures,
                                    circ.get("opened_at", ""), "closed")
        except Exception:
            pass

    def _record_success(self, tenant_id: str, plugin_id: str) -> None:
        try:
            self._write_circuit(tenant_id, plugin_id, 0, "", "closed")
        except Exception:
            pass

    def circuit_state(self, tenant_id: str, plugin_id: str) -> dict:
        circ = self._read_circuit(tenant_id, plugin_id)
        open_now = self._circuit_is_open(circ)
        remaining = 0.0
        if open_now:
            opened = _parse_iso_ts(circ.get("opened_at"))
            remaining = max(0.0, CIRCUIT_OPEN_SECONDS - (time.time() - opened))
        if open_now:
            state = "open"
        elif circ["state"] == "open":
            state = "half_open"  # 冷却期已过，等待下次调用自动恢复
        else:
            state = circ["state"]
        return {
            "tenant_id": tenant_id,
            "plugin_id": plugin_id,
            "failures": circ["failures"],
            "state": state,
            "opened_at": circ.get("opened_at") or None,
            "open": open_now,
            "cooldown_remaining_seconds": round(remaining, 1),
        }

    def reset_circuit(self, tenant_id: str, plugin_id: str) -> dict:
        try:
            self._write_circuit(tenant_id, plugin_id, 0, "", "closed")
        except Exception:
            pass
        return self.circuit_state(tenant_id, plugin_id)

    # ------------------------------------------------------------------ 限流
    def _rate_allow(self, tenant_id: str, plugin_id: str, manifest: dict) -> bool:
        """本地进程内 1 秒滑动窗口（生产应换 Redis 集中计数）。"""
        rl = manifest.get("rate_limit") if isinstance(manifest.get("rate_limit"), dict) else {}
        try:
            rps = float(rl.get("rps", 1))
        except (TypeError, ValueError):
            rps = 1.0
        if rps <= 0:
            rps = 1.0
        key = (tenant_id, plugin_id)
        with self._rate_lock:
            window = self._rate_windows.setdefault(key, deque())
            now = time.monotonic()
            while window and (now - window[0]) >= 1.0:
                window.popleft()
            if len(window) >= rps:
                return False
            window.append(now)
            return True

    # ------------------------------------------------------------------ 出网白名单
    def _outbound_allowed(self, manifest: dict, params: Any) -> tuple[bool, str]:
        dp = manifest.get("data_policy") if isinstance(manifest.get("data_policy"), dict) else {}
        outbound = dp.get("outbound", "none")
        domains = extract_network_domains(manifest.get("permissions", []))

        urls: list[str] = []
        entry = manifest.get("entry") if isinstance(manifest.get("entry"), dict) else {}
        # MCP / A2A 的 entry.url 是插件自己的对端地址（注册时已由 admin 把关、
        # 且不走 shell），不属于「把用户数据往外发」，因此不做域名白名单；
        # params 里现填的 URL 仍要校验。
        is_self_endpoint = str(entry.get("type") or "") in ("mcp", "a2a")
        if not is_self_endpoint:
            for key in ("url", "server", "endpoint", "base_url"):
                v = entry.get(key)
                if isinstance(v, str) and v.strip():
                    urls.append(v.strip())
        if isinstance(params, dict):
            for key in ("url", "_target_url", "target_url"):
                v = params.get(key)
                if isinstance(v, str) and v.strip():
                    urls.append(v.strip())

        if not urls:
            return True, ""  # 无出网目标（如本地 mcp command）
        if outbound == "none":
            return False, "OUTBOUND_FORBIDDEN"
        for u in urls:
            host = _url_host(u)
            if not host:
                continue  # 相对路径，交由已校验的 server 兜底
            if not _host_allowed(host, domains):
                return False, "DOMAIN_NOT_ALLOWED"
        return True, ""

    # ------------------------------------------------------------------ HITL
    @staticmethod
    def params_hash(params: Any) -> str:
        """参数指纹：授权单绑的是「这批参数」，不是「这个工具」。

        没有它的话，批准一次 `write_file(/tmp/a)` 就能拿去写 `/etc/passwd`。
        """
        import hashlib

        try:
            raw = json.dumps(params if isinstance(params, dict) else {}, sort_keys=True,
                             ensure_ascii=False, separators=(",", ":"))
        except Exception:
            raw = str(params)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _hitl_approved(self, plugin_id: str, tool_name: str, risk: str,
                       **ctx: Any) -> bool:
        """问注入的门要授权。未注入 gate 时一律 False（fail-closed）。

        gate 旧签名只有 3 个位置参数，新签名多收 `tenant_id` / `request_id` /
        `params_hash`；调用时先试新签名，TypeError 再退回旧签名。
        """
        if self._hitl_gate is None:
            return False
        try:
            return bool(self._hitl_gate(plugin_id, tool_name, risk, **ctx))
        except TypeError:
            try:
                return bool(self._hitl_gate(plugin_id, tool_name, risk))  # type: ignore[call-arg]
            except Exception:
                return False
        except Exception:
            return False

    # ------------------------------------------------------------------ 执行器
    @staticmethod
    def _unhandled(manifest: dict, tool_name: str, params: dict, trace_id: str) -> dict:
        return {"ok": False, "error": "NO_HANDLER",
                "message": "该类型插件未注入执行器，已安全跳过"}

    def _openapi_handler(self, manifest: dict, tool_name: str,
                         params: dict, trace_id: str) -> dict:
        """openapi 默认执行器：urllib.request 真实 HTTP（超时 5s、仅白名单域名）。"""
        entry = manifest.get("entry") if isinstance(manifest.get("entry"), dict) else {}
        url = entry.get("url") or entry.get("server") or ""
        method = "GET"
        if isinstance(params, dict):
            if isinstance(params.get("url"), str) and params["url"]:
                url = params["url"]
            m = params.get("method")
            if isinstance(m, str) and m:
                method = m.upper()
        if not url:
            return {"ok": False, "error": "NO_TARGET", "message": "插件未配置目标 URL"}

        # 二次白名单校验（防御 manifest 被篡改）
        allowed, reason = self._outbound_allowed(manifest, {"url": url})
        if not allowed:
            return {"ok": False, "error": reason, "message": "目标域名未获授权"}

        data = None
        headers = {"Accept": "application/json"}
        if method in ("POST", "PUT", "PATCH") and isinstance(params, dict):
            body = {k: v for k, v in params.items()
                    if k not in ("url", "method", "_target_url", "target_url", "headers")}
            if body:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
        try:
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                raw = resp.read(65536)
                text = raw.decode("utf-8", "replace")
                try:
                    payload = json.loads(text) if text else {}
                except Exception:
                    payload = {"raw": text[:2000]}
                return {"ok": True, "result": {
                    "status": int(getattr(resp, "status", 0) or 0),
                    "data": payload,
                }}
        except Exception:
            return {"ok": False, "error": "HTTP_FAILED",
                    "message": "目标服务不可达或返回错误"}

    # ------------------------------------------------------------------ MCP
    @staticmethod
    def _mcp_key(entry: dict) -> str:
        if entry.get("url") or entry.get("server"):
            return f"http|{entry.get('url') or entry.get('server')}"
        args = [str(a) for a in (entry.get("args") or [])]
        return "|".join([str(entry.get("command") or ""), *args,
                         str(entry.get("cwd") or "")])

    def _get_mcp_client(self, entry: dict):
        """复用同一个 MCP 连接（stdio 是进程，http 是会话）；失效则重建。"""
        from ..mcp_client import create_client

        key = self._mcp_key(entry)
        with self._mcp_lock:
            client = self._mcp_clients.get(key)
            if client is not None and client.alive:
                return client
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
            client = create_client(entry, timeout=60.0)
            client.start()
            self._mcp_clients[key] = client
            return client

    def close_mcp(self) -> None:
        """服务关闭时收掉所有 MCP 子进程，别留孤儿。"""
        with self._mcp_lock:
            for client in list(self._mcp_clients.values()):
                try:
                    client.close()
                except Exception:
                    pass
            self._mcp_clients.clear()

    def _mcp_handler(self, manifest: dict, tool_name: str, params: dict,
                     trace_id: str) -> dict:
        """stdio MCP：起/复用一个 server 进程，转发 tools/call。"""
        entry = manifest.get("entry") if isinstance(manifest.get("entry"), dict) else {}
        if not entry.get("command") and not (entry.get("url") or entry.get("server")):
            return {"ok": False, "error": "MCP_NO_TARGET",
                    "message": "MCP 插件未配置启动命令（entry.command）或服务地址（entry.url）"}
        tools = entry.get("tools")
        if isinstance(tools, list) and tools and tool_name not in tools:
            return {"ok": False, "error": "MCP_TOOL_NOT_DECLARED",
                    "message": f"该插件未声明工具 {tool_name}"}
        try:
            from ..mcp_client import MCPError, flatten_content
            client = self._get_mcp_client(entry)
            result = client.call_tool(tool_name,
                                      params if isinstance(params, dict) else {})
        except MCPError as exc:
            return {"ok": False, "error": "MCP_FAILED", "message": str(exc)[:300]}
        except Exception:
            return {"ok": False, "error": "MCP_FAILED",
                    "message": "MCP 调用异常，已降级"}
        text = flatten_content(result)
        return {"ok": True, "result": {
            "text": text,
            "is_error": bool(result.get("isError")),
            "raw": result,
        }}

    # ------------------------------------------------------------ MCP 资源/提示词
    def _mcp_target(self, tenant_id: str, plugin_id: str) -> tuple[dict | None, dict]:
        """取出可用的 MCP 客户端与 entry；拿不到就返回带错误码的结构。"""
        manifest = self.get(tenant_id, plugin_id)
        if not manifest:
            return None, {"ok": False, "error": "NOT_FOUND",
                          "message": f"未注册的插件 {plugin_id}"}
        if not manifest.get("enabled", True):
            return None, {"ok": False, "error": "PLUGIN_DISABLED",
                          "message": "插件已停用"}
        entry = manifest.get("entry") if isinstance(manifest.get("entry"), dict) else {}
        if str(manifest.get("type") or entry.get("type") or "") != "mcp" \
                and not entry.get("command") and not (entry.get("url") or entry.get("server")):
            return None, {"ok": False, "error": "NOT_MCP",
                          "message": "该插件不是 MCP 类型"}
        try:
            return {"manifest": manifest, "entry": entry,
                    "client": self._get_mcp_client(entry)}, {}
        except Exception as exc:
            return None, {"ok": False, "error": "MCP_UNAVAILABLE",
                          "message": f"{type(exc).__name__}: {exc}"[:300]}

    def mcp_resources(self, tenant_id: str, plugin_id: str) -> dict:
        """列这个 MCP server 暴露的资源（文档/数据集等）。

        服务端没声明 resources 能力时返回 `supported=False`，不当作错误——
        「没有这个能力」和「坏了」是两件事。
        """
        target, bad = self._mcp_target(tenant_id, plugin_id)
        if target is None:
            return bad
        client = target["client"]
        if not client._supports("resources"):
            return {"ok": True, "supported": False, "resources": [],
                    "message": "该 server 未声明 resources 能力"}
        try:
            items = client.list_resources()
        except MCPError as exc:
            return {"ok": False, "error": "MCP_FAILED",
                    "message": str(exc)[:300], "resources": []}
        except Exception:
            return {"ok": False, "error": "MCP_FAILED",
                    "message": "列资源异常，已降级", "resources": []}
        return {"ok": True, "supported": True, "count": len(items),
                "resources": [{"uri": r.get("uri"), "name": r.get("name", ""),
                               "description": r.get("description", ""),
                               "mime_type": r.get("mimeType", "")}
                              for r in items if isinstance(r, dict)]}

    def mcp_read_resource(self, tenant_id: str, plugin_id: str,
                          uri: str) -> dict:
        """读一个资源，把 contents 压成纯文本（和 tools/call 的 flatten 同口径）。"""
        target, bad = self._mcp_target(tenant_id, plugin_id)
        if target is None:
            return bad
        if not str(uri or "").strip():
            return {"ok": False, "error": "BAD_REQUEST", "message": "uri 不能为空"}
        try:
            raw = target["client"].read_resource(str(uri))
        except MCPError as exc:
            return {"ok": False, "error": "MCP_FAILED", "message": str(exc)[:300]}
        except Exception:
            return {"ok": False, "error": "MCP_FAILED",
                    "message": "读资源异常，已降级"}
        text = flatten_resource(raw)
        return {"ok": True, "uri": str(uri), "text": text,
                "chars": len(text), "truncated": False}

    def mcp_prompts(self, tenant_id: str, plugin_id: str) -> dict:
        """列这个 MCP server 提供的提示词模板。"""
        target, bad = self._mcp_target(tenant_id, plugin_id)
        if target is None:
            return bad
        client = target["client"]
        if not client._supports("prompts"):
            return {"ok": True, "supported": False, "prompts": [],
                    "message": "该 server 未声明 prompts 能力"}
        try:
            items = client.list_prompts()
        except MCPError as exc:
            return {"ok": False, "error": "MCP_FAILED",
                    "message": str(exc)[:300], "prompts": []}
        except Exception:
            return {"ok": False, "error": "MCP_FAILED",
                    "message": "列提示词异常，已降级", "prompts": []}
        return {"ok": True, "supported": True, "count": len(items),
                "prompts": [{"name": p.get("name"), "description": p.get("description", ""),
                             "arguments": p.get("arguments") or []}
                            for p in items if isinstance(p, dict)]}

    def mcp_get_prompt(self, tenant_id: str, plugin_id: str, name: str,
                       arguments: dict | None = None) -> dict:
        """取提示词渲染结果。只返回文本，模板里的图片等按占位处理。"""
        target, bad = self._mcp_target(tenant_id, plugin_id)
        if target is None:
            return bad
        if not str(name or "").strip():
            return {"ok": False, "error": "BAD_REQUEST", "message": "name 不能为空"}
        try:
            raw = target["client"].get_prompt(
                str(name), arguments if isinstance(arguments, dict) else {})
        except MCPError as exc:
            return {"ok": False, "error": "MCP_FAILED", "message": str(exc)[:300]}
        except Exception:
            return {"ok": False, "error": "MCP_FAILED",
                    "message": "取提示词异常，已降级"}
        parts: list[str] = []
        for item in raw.get("messages") or []:
            if not isinstance(item, dict):
                continue
            content = item.get("content") or {}
            if isinstance(content, dict):
                if content.get("type") == "text":
                    parts.append(str(content.get("text") or ""))
                else:
                    parts.append(f"[{content.get('type') or 'unknown'}]")
        return {"ok": True, "name": str(name),
                "description": raw.get("description", ""),
                "text": "\n".join(p for p in parts if p).strip()}

    # ------------------------------------------------------------------ A2A
    def _get_a2a_client(self, entry: dict):
        """按目标地址复用客户端，图的是 AgentCard 缓存（发现结果不必每次重拉）。"""
        from ..a2a_client import A2AClient

        url = str(entry.get("url") or entry.get("endpoint") or "").strip()
        with self._a2a_lock:
            client = self._a2a_clients.get(url)
            if client is None:
                headers = entry.get("headers") if isinstance(entry.get("headers"), dict) else None
                client = A2AClient(
                    url, headers=headers,
                    bearer=str(entry.get("bearer") or ""),
                    timeout=float(entry.get("timeout") or 30.0))
                self._a2a_clients[url] = client
            return client

    def close_a2a(self) -> None:
        with self._a2a_lock:
            self._a2a_clients.clear()

    def _a2a_handler(self, manifest: dict, tool_name: str, params: dict,
                     trace_id: str) -> dict:
        """把一次工具调用翻译成「向远端 Agent 派一个任务」。

        ``tool_name`` 就是远端 AgentCard 里的 skill id（``send`` / ``message/send``
        表示只发目标文本、不指定技能）。参数里除 text/goal 外的标量一并当 skillParams，
        这样前端填一个参数就能跑，不必套两层结构。
        """
        entry = manifest.get("entry") if isinstance(manifest.get("entry"), dict) else {}
        url = str(entry.get("url") or entry.get("endpoint") or "").strip()
        if not url:
            return {"ok": False, "error": "A2A_NO_TARGET",
                    "message": "A2A 插件未配置对端地址（entry.url）"}

        generic_names = ("", "send", "message/send", "goal", "default")
        skill_id = "" if tool_name in generic_names else tool_name
        declared = entry.get("tools")
        if skill_id and isinstance(declared, list) and declared and skill_id not in declared:
            return {"ok": False, "error": "A2A_SKILL_NOT_DECLARED",
                    "message": f"该插件未声明技能 {skill_id}"}

        params = params if isinstance(params, dict) else {}
        text = ""
        for key in ("text", "goal", "query", "prompt"):
            value = params.get(key)
            if isinstance(value, str) and value.strip():
                text = value.strip()
                break
        raw_skill_params = params.get("params") or params.get("skill_params")
        skill_params: dict[str, Any] = dict(raw_skill_params) \
            if isinstance(raw_skill_params, dict) else {}
        skip = {"text", "goal", "query", "prompt", "params", "skill_params",
                "timeout", "url", "_target_url", "target_url"}
        for key, value in params.items():
            if key in skip:
                continue
            if isinstance(value, (str, int, float, bool)) and str(value) != "":
                skill_params.setdefault(key, value)
        if not text and not skill_params:
            return {"ok": False, "error": "A2A_NO_INPUT",
                    "message": "既没有目标文本也没有技能参数，无法派发任务"}

        try:
            timeout = float(entry.get("task_timeout") or params.get("timeout") or 300.0)
        except (TypeError, ValueError):
            timeout = 300.0

        try:
            from ..a2a_client import A2AError
            client = self._get_a2a_client(entry)
            out = client.run(text=text, skill_id=skill_id, skill_params=skill_params,
                             wait=True, timeout=timeout)
        except A2AError as exc:
            return {"ok": False, "error": "A2A_FAILED", "message": str(exc)[:300]}
        except Exception:
            return {"ok": False, "error": "A2A_FAILED",
                    "message": "A2A 调用异常，已降级"}

        state = str(out.get("state") or "")
        payload = {
            "text": str(out.get("text") or ""),
            "state": state or "completed",
            "task_id": str(out.get("taskId") or ""),
            "task": out.get("task") or {},
        }
        if state in ("failed", "canceled", "rejected"):
            return {"ok": False, "error": "A2A_TASK_FAILED",
                    "message": f"远端任务以 {state} 结束：{payload['text'][:200]}"}
        return {"ok": True, "result": payload}

    def _execute(self, manifest: dict, tool_name: str, params: dict,
                 trace_id: str) -> dict:
        etype = ""
        entry = manifest.get("entry")
        if isinstance(entry, dict):
            etype = str(entry.get("type") or "")
        handler = self._handlers.get(etype) or self._unhandled
        try:
            out = handler(manifest, tool_name, params, trace_id)
            if isinstance(out, dict):
                if out.get("ok") is True:
                    return {"ok": True, "result": out.get("result", {})}
                return {"ok": False,
                        "error": str(out.get("error") or "EXECUTION_FAILED"),
                        "message": str(out.get("message") or "插件执行失败")}
            return {"ok": True, "result": {"data": out}}
        except Exception:
            # 吞掉所有异常，不把堆栈/异常细节返回给调用方
            return {"ok": False, "error": "EXECUTION_FAILED",
                    "message": "插件执行异常，已降级"}

    # ------------------------------------------------------------------ 调用
    def _finish(self, tenant_id: str, plugin_id: str, tool_name: str,
                status: str, hitl_required: int, risk: str,
                result: dict, trace_id: str, actor: str) -> dict:
        """写 plugin_invocations 流水 + 审计事件；DB 故障也不阻断返回。"""
        try:
            self._db.execute(
                "INSERT INTO plugin_invocations "
                "(tenant_id, plugin_id, tool_name, risk_level, status, "
                " hitl_required, trace_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (tenant_id, plugin_id, tool_name, risk, status,
                 int(hitl_required), trace_id, self._now()),
            )
        except Exception:
            pass
        self._safe_emit("plugin.invoked", {
            "tenant_id": tenant_id, "plugin_id": plugin_id,
            "tool_name": tool_name, "status": status, "risk_level": risk,
            "hitl_required": bool(hitl_required), "trace_id": trace_id,
            "actor": actor,
        })
        return result

    def invoke(self, tenant_id: str, plugin_id: str, tool_name: str,
               params: dict | None = None, actor: str = "system",
               hitl_approved: bool = False, hitl_request_id: str = "",
               workspace_root: str = "") -> dict:
        """执行插件工具；所有异常都被吞掉并转成结构化返回，绝不抛到调用方。

        顺序：租户隔离/enabled → 出网白名单 → 限流 → 熔断 → HITL → 执行
        → 写 ``plugin_invocations``（含 trace_id）+ 审计事件（若 emit 可用）。

        关于 ``hitl_approved``：**它不再是一个能跳过闸门的开关**。以前传 true 就放行，
        等于把审批门降级成一句口号。现在 high 风险必须带一个有效的
        ``hitl_request_id``（经 ``/v1/plugins/{id}/hitl-request`` 申请、管理员裁决），
        gate 校验租户/插件/工具/参数指纹/有效期并**一次性消费**。
        ``hitl_approved`` 仍保留，只用于区分报错文案（「你没申请」vs「你的授权无效」）。
        """
        trace_id = uuid.uuid4().hex
        params = params if isinstance(params, dict) else {}
        risk = "low"
        hitl_required = 0

        manifest = self.get(tenant_id, plugin_id)
        if manifest is None:
            return self._finish(tenant_id, plugin_id, tool_name, "not_found", 0,
                                "low", {"error": "NOT_FOUND", "message": "插件不存在"},
                                trace_id, actor)
        if not manifest.get("enabled", True):
            return self._finish(tenant_id, plugin_id, tool_name, "disabled", 0,
                                "low", {"error": "PLUGIN_DISABLED", "message": "插件未启用"},
                                trace_id, actor)
        risk = manifest.get("risk_level") if manifest.get("risk_level") in TOOL_RISK_LEVELS else "low"

        try:
            # 1.5 路径围栏：工作空间绑定了根目录时，参数里出现的本地路径必须在根目录内。
            #     放在出网/限流之前——越界请求不该先消耗配额，也不该被当成一次正常调用。
            verdict = _path_guard(workspace_root, params)
            if not verdict.get("ok"):
                # 留痕走 _finish（写 plugin_invocations，status=blocked_path），
                # 不额外发事件——事件类型是冻结表，插不进新类型。
                return self._finish(tenant_id, plugin_id, tool_name,
                                    "blocked_path", 0, risk,
                                    {"error": "PATH_OUT_OF_SCOPE",
                                     "message": str(verdict.get("reason") or "路径越界")},
                                    trace_id, actor)
            # 2. 出网白名单 / 数据出境策略
            allowed, reason = self._outbound_allowed(manifest, params)
            if not allowed:
                return self._finish(tenant_id, plugin_id, tool_name,
                                    "blocked_outbound", 0, risk,
                                    {"error": reason, "message": "出网目标未获授权"},
                                    trace_id, actor)
            # 3. 限流（本地滑动窗口）
            if not self._rate_allow(tenant_id, plugin_id, manifest):
                return self._finish(tenant_id, plugin_id, tool_name,
                                    "rate_limited", 0, risk,
                                    {"error": "RATE_LIMITED"}, trace_id, actor)
            # 4. 熔断
            circ = self._read_circuit(tenant_id, plugin_id)
            if self._circuit_is_open(circ):
                return self._finish(tenant_id, plugin_id, tool_name,
                                    "degraded", 0, risk,
                                    {"degraded": True, "reason": "circuit_open"},
                                    trace_id, actor)
            if circ.get("state") == "open":
                self._write_circuit(tenant_id, plugin_id, 0, "", "closed")  # 冷却期已过，自动恢复
            # 5. high 风险必须持有效授权单（布尔位不再能跳过）
            if risk == "high":
                granted = self._hitl_approved(
                    plugin_id, tool_name, risk,
                    tenant_id=tenant_id, author=actor,
                    request_id=str(hitl_request_id or ""),
                    params_hash=self.params_hash(params or {}))
                if not granted:
                    hitl_required = 1
                    claimed = bool(hitl_approved or hitl_request_id)
                    return self._finish(
                        tenant_id, plugin_id, tool_name, "hitl_required", 1, risk,
                        {"error": "HITL_GRANT_INVALID" if claimed else "HITL_REQUIRED",
                         "message": ("授权单无效、已过期或与本次参数不符；"
                                     "请重新 POST /v1/plugins/{id}/hitl-request"
                                     if claimed else
                                     "高风险操作需人工批准：先 POST "
                                     "/v1/plugins/{id}/hitl-request 申请授权单")},
                        trace_id, actor)
            # 6. 执行
            outcome = self._execute(manifest, tool_name, params, trace_id)
            if outcome.get("ok"):
                self._record_success(tenant_id, plugin_id)
                return self._finish(tenant_id, plugin_id, tool_name,
                                    "success", 0, risk,
                                    outcome.get("result", {}), trace_id, actor)
            self._record_failure(tenant_id, plugin_id)
            return self._finish(tenant_id, plugin_id, tool_name,
                                "failed", 0, risk,
                                {"error": outcome.get("error", "EXECUTION_FAILED"),
                                 "message": outcome.get("message", "插件执行失败")},
                                trace_id, actor)
        except Exception:
            # 最后兜底：绝不把异常/堆栈抛到主流程
            try:
                self._record_failure(tenant_id, plugin_id)
            except Exception:
                pass
            return self._finish(tenant_id, plugin_id, tool_name,
                                "error", 0, risk,
                                {"error": "INTERNAL", "message": "插件调用发生内部错误，已降级"},
                                trace_id, actor)
