"""插件清单校验与建表语句（RQ-14）。

只依赖 Python 标准库 + pydantic，不 import apps.api。
合规红线：出网域名白名单禁止通配符、禁止 IP 直写、禁止 Google Scholar /
CNKI / 万方 / Web of Science 等未授权站点（命中即抛
``ValueError("forbidden domain")``，需求地图 §2 RQ-01 / §6）。
"""
from __future__ import annotations

import ipaddress
import re
from typing import Any

from .model import PluginManifest

# manifest 必填字段（与 docs/contracts/api.md §5.6 一致）
REQUIRED_FIELDS: tuple[str, ...] = (
    "id", "name", "version", "author", "entry",
    "permissions", "data_policy", "risk_level", "rate_limit",
)

ENTRY_TYPES = ("mcp", "a2a", "openapi", "webhook")
RISK_LEVELS = ("low", "medium", "high")
OUTBOUND_MODES = ("none", "metadata", "content")

# 合规红线：无公开 API、禁止爬取/绕过付费墙的站点（需求地图 §6）
FORBIDDEN_DOMAIN_MARKERS: tuple[str, ...] = (
    "scholar.google", "googlescholar",
    "cnki", "wanfang", "wanfangdata",
    "webofscience", "webofknowledge", "clarivate",
)

_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)

# 三张表：插件清单、调用流水、熔断器；均带 tenant_id，SQLite/PG 兼容写法。
# 占位符统一用 ?，主键 INTEGER PRIMARY KEY，布尔/JSON/时间分别用 INTEGER/TEXT/TEXT。
PLUGIN_SCHEMA_SQL: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS plugin_manifests (
        id            INTEGER PRIMARY KEY,
        tenant_id     TEXT NOT NULL,
        plugin_id     TEXT NOT NULL,
        version       TEXT NOT NULL,
        manifest_json TEXT NOT NULL,
        risk_level    TEXT NOT NULL,
        enabled       INTEGER NOT NULL DEFAULT 1,
        created_at    TEXT NOT NULL,
        updated_at    TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_plugin_manifests_tenant_plugin "
    "ON plugin_manifests (tenant_id, plugin_id)",
    """
    CREATE TABLE IF NOT EXISTS plugin_invocations (
        id            INTEGER PRIMARY KEY,
        tenant_id     TEXT NOT NULL,
        plugin_id     TEXT NOT NULL,
        tool_name     TEXT,
        risk_level    TEXT,
        status        TEXT,
        hitl_required INTEGER NOT NULL DEFAULT 0,
        trace_id      TEXT,
        created_at    TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS plugin_circuit (
        id         INTEGER PRIMARY KEY,
        tenant_id  TEXT NOT NULL,
        plugin_id  TEXT NOT NULL,
        failures   INTEGER NOT NULL DEFAULT 0,
        opened_at  TEXT,
        state      TEXT NOT NULL DEFAULT 'closed'
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_plugin_circuit_tenant_plugin "
    "ON plugin_circuit (tenant_id, plugin_id)",
    """
    CREATE TABLE IF NOT EXISTS plugin_hitl_grants (
        -- 高风险工具的一次性授权单：申请 → 裁决 → 消费 三态。
        -- params_hash 绑定参数，避免「批准 A 操作、实际执行 B 操作」。
        id           INTEGER PRIMARY KEY,
        tenant_id    TEXT NOT NULL,
        request_id   TEXT NOT NULL,
        plugin_id    TEXT NOT NULL,
        tool_name    TEXT NOT NULL,
        risk_level   TEXT NOT NULL DEFAULT 'high',
        params_hash  TEXT NOT NULL,
        status       TEXT NOT NULL DEFAULT 'pending',  -- pending|approved|rejected|consumed|expired
        reason       TEXT,
        requested_by TEXT NOT NULL,
        decided_by   TEXT,
        decided_at   TEXT,
        consumed_at  TEXT,
        expires_at   TEXT NOT NULL,
        created_at   TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_plugin_hitl_tenant_request "
    "ON plugin_hitl_grants (tenant_id, request_id)",
    "CREATE INDEX IF NOT EXISTS idx_plugin_hitl_status "
    "ON plugin_hitl_grants (tenant_id, status, created_at)",
]


def _split_domains(raw: str) -> list[str]:
    """把 ``'a.com,b.com'`` / ``'[a.com b.com]'`` 之类切成域名片段。"""
    if not isinstance(raw, str):
        return []
    cleaned = raw.strip().strip("[]")
    if not cleaned:
        return []
    return [p.strip() for p in re.split(r"[,;\s]+", cleaned) if p.strip()]


def extract_network_domains(permissions: Any) -> list[str]:
    """从 ``manifest.permissions`` 提取出网域名白名单。

    支持三种等价写法（需求地图 RQ-14 的 ``network:domains[]``）：

    * 字符串 ``"network:domains[api.a.com, api.b.com]"``
    * 字符串 ``"network:domains[]"``（声明白名单但为空 = 不放行任何域名）
    * 对象 ``{"network:domains": ["api.a.com", "api.b.com"]}``

    其余权限项（如 ``"read:web"`` / ``"write:file"``）忽略。
    返回小写、去空白的域名列表，供运行时做白名单比对。
    """
    domains: list[str] = []
    if not isinstance(permissions, list):
        return domains
    for item in permissions:
        if isinstance(item, dict):
            for key, val in item.items():
                if str(key).lower() in (
                    "network:domains", "network:domains[]", "network.domains", "network"
                ):
                    if isinstance(val, str):
                        domains.extend(_split_domains(val))
                    elif isinstance(val, (list, tuple)):
                        domains.extend(str(d).strip() for d in val if isinstance(d, str))
        elif isinstance(item, str):
            s = item.strip()
            low = s.lower()
            if low.startswith("network:domains") or low.startswith("network.domains"):
                m = re.search(r"\[(.*)\]", s, re.S)
                domains.extend(_split_domains(m.group(1) if m else ""))
    return [d.strip().lower() for d in domains if isinstance(d, str) and d.strip()]


def _is_ip_literal(d: str) -> bool:
    try:
        ipaddress.ip_address(d)
        return True
    except ValueError:
        return False


def _check_domain_compliance(domain: str) -> None:
    """校验单个域名；命中合规红线直接抛 ``ValueError("forbidden domain")``。"""
    d = str(domain).strip().lower()
    for marker in FORBIDDEN_DOMAIN_MARKERS:
        if marker in d:
            raise ValueError("forbidden domain")
    if "*" in d or _is_ip_literal(d):
        raise ValueError("forbidden domain")
    if not _DOMAIN_RE.match(d):
        raise ValueError("invalid domain: 域名格式不合法（应为形如 api.example.org 的主机名）")


def _short_validation_error(exc: Exception) -> str:
    """把 pydantic.ValidationError 压成可展示的一句话，不含堆栈/输入值。"""
    try:
        errs = exc.errors()  # type: ignore[attr-defined]
        locs = []
        for e in errs[:3]:
            loc = ".".join(str(x) for x in e.get("loc", ()))
            locs.append(loc or "manifest")
        return "字段类型不合法：" + ", ".join(locs)
    except Exception:
        return "字段类型不合法"


def validate_manifest(data: dict) -> dict:
    """校验插件清单并返回规范化后的 dict；失败抛 ValueError（可展示、无堆栈）。

    校验项：全部必填字段、字段类型、``entry.type`` / ``risk_level`` /
    ``data_policy.outbound`` 枚举、``permissions`` 与 ``regions`` 为 list、
    ``rate_limit.rps/daily`` 为正数、``high`` 风险必须声明
    ``hitl_required=True``、出网域名白名单合规（红线）。

    通过时复用 :class:`PluginManifest` 做最终类型收敛并补全默认值
    （``regions=["cn"]``、``hitl_required=False``、``enabled=True`` 等）。
    """
    if not isinstance(data, dict):
        raise ValueError("manifest 必须是对象(dict)")

    for field in REQUIRED_FIELDS:
        if field not in data or data[field] is None:
            raise ValueError(f"缺少必填字段：{field}")

    for field in ("id", "name", "version", "author", "risk_level"):
        v = data[field]
        if not isinstance(v, str) or not v.strip():
            raise ValueError(f"字段 {field} 必须是非空字符串")

    entry = data["entry"]
    if not isinstance(entry, dict):
        raise ValueError("entry 必须是对象(dict)")
    etype = entry.get("type")
    if isinstance(etype, str):
        etype = etype.strip().lower()
    if etype not in ENTRY_TYPES:
        raise ValueError("entry.type 必须是 mcp | a2a | openapi | webhook 之一")

    permissions = data["permissions"]
    if not isinstance(permissions, list):
        raise ValueError("permissions 必须是列表(list)")

    data_policy = data["data_policy"]
    if not isinstance(data_policy, dict):
        raise ValueError("data_policy 必须是对象(dict)")
    outbound = data_policy.get("outbound")
    if isinstance(outbound, str):
        outbound = outbound.strip().lower()
    if outbound not in OUTBOUND_MODES:
        raise ValueError("data_policy.outbound 必须是 none | metadata | content 之一")
    regions = data_policy.get("regions", None)
    if regions is None:
        regions = ["cn"]  # 合规默认：数据不出境，仅国内区域
    if not isinstance(regions, list) or not all(isinstance(r, str) for r in regions):
        raise ValueError("data_policy.regions 必须是字符串列表(list)")

    risk_level = data["risk_level"].strip().lower()
    if risk_level not in RISK_LEVELS:
        raise ValueError("risk_level 必须是 low | medium | high 之一")

    rate_limit = data["rate_limit"]
    if not isinstance(rate_limit, dict):
        raise ValueError("rate_limit 必须是对象(dict)")
    for key in ("rps", "daily"):
        val = rate_limit.get(key)
        if isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0:
            raise ValueError(f"rate_limit.{key} 必须是正数")

    hitl_required = bool(data.get("hitl_required", False))
    if risk_level == "high" and not hitl_required:
        raise ValueError("高风险(high)插件必须声明 hitl_required=True，否则拒绝注册")

    # 出网域名白名单合规校验（合规红线）
    for domain in extract_network_domains(permissions):
        _check_domain_compliance(domain)

    normalized: dict[str, Any] = {
        "id": data["id"].strip(),
        "name": data["name"].strip(),
        "version": data["version"].strip(),
        "author": data["author"].strip(),
        "entry": {"type": etype, **{k: v for k, v in entry.items() if k != "type"}},
        "permissions": list(permissions),
        "data_policy": {
            "outbound": outbound,
            "regions": list(regions),
            **{k: v for k, v in data_policy.items() if k not in ("outbound", "regions")},
        },
        "risk_level": risk_level,
        "rate_limit": {
            "rps": rate_limit["rps"],
            "daily": rate_limit["daily"],
            **{k: v for k, v in rate_limit.items() if k not in ("rps", "daily")},
        },
        "hitl_required": hitl_required,
        "enabled": bool(data.get("enabled", True)),
    }

    try:
        manifest = PluginManifest(**normalized)
    except Exception as exc:  # pydantic.ValidationError -> 可展示原因，不含堆栈
        raise ValueError(_short_validation_error(exc)) from None

    return manifest.model_dump() if hasattr(manifest, "model_dump") else manifest.dict()
