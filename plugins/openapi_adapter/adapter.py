"""OpenAPI / Swagger → 工具 schema 自动适配与风险分级（RQ-14 · L2 接入层）。

* 不做任何网络请求，只解析 dict 形态的 spec；
* ``security`` / ``securitySchemes`` 仅提取为 ``auth`` 提示字段，
  **绝不把密钥写进输出**（只白名单复制类型/位置等元数据）；
* ``import_openapi`` 明确返回 **二元组** ``(tools, warnings)``，
  warnings 通过返回值暴露（未使用模块级全局变量）。

支持 OpenAPI 3.x（``servers`` / ``requestBody`` / ``components``）与
Swagger 2.0（``swagger`` / ``host`` + ``basePath`` / ``securityDefinitions`` /
``in: body`` 参数 / ``consumes``）。
"""
from __future__ import annotations

import re
from typing import Any

# 付款 / 转账 / 删除 / 下单类高危关键词（自动风险分级依据）
RISK_KEYWORDS: tuple[str, ...] = (
    "payment", "charge", "pay", "transfer", "delete", "remove", "purchase", "order",
)
# 中文同义补充：需求地图描述为「付款/删除/转账/删除类」
_RISK_KEYWORDS_ZH: tuple[str, ...] = ("付款", "支付", "转账", "删除", "充值", "下单", "购买")

_HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options", "trace")
_NAME_RE = re.compile(r"[^a-z0-9]+")
_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])")
_EN_RISK_RE = re.compile(r"\b(?:" + "|".join(RISK_KEYWORDS) + r")\b", re.I)
_PATH_VAR_RE = re.compile(r"\{([^}]+)\}")


def _operation_text(operation: dict) -> str:
    parts: list[str] = []
    for key in ("operationId", "summary", "description"):
        val = operation.get(key)
        if isinstance(val, str):
            parts.append(val)
    tags = operation.get("tags")
    if isinstance(tags, list):
        parts.extend(str(t) for t in tags)
    return " ".join(parts)


def _has_risk_keyword(text: str) -> bool:
    """词边界匹配英文关键词（避免 'payload' 被 'pay' 误伤），先拆 camelCase。"""
    src = text or ""
    split = _CAMEL_RE.sub(r"\1 \2", src)
    low = split.lower()
    if _EN_RISK_RE.search(low):
        return True
    return any(k in src for k in _RISK_KEYWORDS_ZH)


def classify_risk(method: str, path: str, operation: dict | None = None) -> str:
    """自动风险分级。

    * ``GET/HEAD/OPTIONS`` -> ``low``（只读）
    * ``POST/PUT/PATCH``   -> ``medium``（写入）；若 method/path/operation 文本
      含 :data:`RISK_KEYWORDS`（付款/转账/删除/下单等）-> ``high``
    * ``DELETE``           -> ``high``
    * 其它方法             -> ``medium``（保守）

    返回 ``low | medium | high`` 之一。
    """
    m = str(method or "").upper()
    op = operation if isinstance(operation, dict) else {}
    text = f"{path or ''} {_operation_text(op)}"
    if m in ("GET", "HEAD", "OPTIONS"):
        return "low"
    if m == "DELETE":
        return "high"
    if m in ("POST", "PUT", "PATCH"):
        return "high" if _has_risk_keyword(text) else "medium"
    return "medium"


def _resolve_server(spec: dict) -> str:
    """取 OpenAPI 3 ``servers[0].url``，或 Swagger 2 ``scheme://host + basePath``。"""
    servers = spec.get("servers")
    if isinstance(servers, list) and servers and isinstance(servers[0], dict):
        url = servers[0].get("url")
        if isinstance(url, str) and url:
            return url
    host = spec.get("host")
    base = spec.get("basePath") or ""
    if isinstance(host, str) and host:
        schemes = spec.get("schemes")
        scheme = schemes[0] if isinstance(schemes, list) and schemes else "https"
        return f"{scheme}://{host}{base}"
    return base if isinstance(base, str) else ""


def _normalize_name(raw: str) -> str:
    """工具名规范化：仅小写字母+数字+下划线，长度 <= 64。

    先把 camelCase 的 operationId 拆成下划线（submitPayment -> submit_payment）。
    """
    split = _CAMEL_RE.sub(r"\1_\2", str(raw))
    name = _NAME_RE.sub("_", split.lower()).strip("_")
    if not name:
        name = "tool"
    if name[0].isdigit():
        name = "t_" + name
    return name[:64].rstrip("_") or "tool"


def _extract_auth(spec: dict, operation: dict) -> dict:
    """提取 security/securitySchemes 为 auth 提示字段，绝不输出任何密钥值。

    只白名单复制 ``type/in/scheme/bearerFormat`` 与 scope 名；
    securitySchemes 里的示例密钥、``name``（header 名）等一律不复制。
    """
    components = spec.get("components")
    defs = components.get("securitySchemes", {}) if isinstance(components, dict) else {}
    if not defs:
        defs = spec.get("securityDefinitions", {})
    if not isinstance(defs, dict):
        defs = {}

    security = operation.get("security", None)
    if security is None:
        security = spec.get("security", None)
    if not isinstance(security, list):
        security = []

    used: list[tuple[str, list[str]]] = []
    for req in security:
        if isinstance(req, dict):
            for name, scopes in req.items():
                used.append((str(name), scopes if isinstance(scopes, list) else []))

    schemes_out: list[dict] = []
    scope_set: set[str] = set()
    for name, scopes in used:
        d = defs.get(name, {})
        info: dict[str, str] = {"name": name}
        if isinstance(d, dict):
            for key in ("type", "in", "scheme", "bearerFormat"):
                v = d.get(key)
                if isinstance(v, str):
                    info[key] = v
        schemes_out.append(info)
        for s in scopes:
            if isinstance(s, str):
                scope_set.add(s)

    return {
        "required": bool(security),
        "schemes": schemes_out,
        "scopes": sorted(scope_set),
        "note": "凭据由调用方在运行时注入；本输出不包含任何密钥。",
    }


def _merge_parameters(path_item: dict, operation: dict, method: str, path: str,
                      consumes: Any, warnings: list[str]) -> dict:
    """合并 path/query/header 参数 + requestBody(application/json) 的 schema。"""
    props: dict[str, Any] = {}
    required: list[str] = []

    # 收集 path 级 + operation 级 parameters，operation 级覆盖同名同位置参数
    params: list[dict] = []
    for source in (path_item.get("parameters"), operation.get("parameters")):
        if isinstance(source, list):
            params.extend(p for p in source if isinstance(p, dict))
    dedup: dict[tuple, dict] = {}
    for p in params:
        dedup[(p.get("name"), p.get("in"))] = p

    def add_body_schema(schema: Any, is_required: bool) -> None:
        if not isinstance(schema, dict):
            return
        if schema.get("type") == "object" or "properties" in schema:
            bprops = schema.get("properties", {})
            if isinstance(bprops, dict):
                for key, val in bprops.items():
                    props.setdefault(key, val if isinstance(val, dict) else {"type": "string"})
            for r in schema.get("required", []) or []:
                if isinstance(r, str) and r not in required:
                    required.append(r)
        else:
            props["body"] = schema
            if is_required and "body" not in required:
                required.append("body")

    for (name, loc), p in dedup.items():
        if loc == "body":  # Swagger 2.0 in: body
            add_body_schema(p.get("schema"), bool(p.get("required")))
            continue
        if loc not in ("path", "query", "header", "cookie"):
            continue
        if not isinstance(name, str) or not name:
            continue
        schema = p.get("schema")
        if not isinstance(schema, dict):
            schema = {"type": p.get("type", "string")}
        prop = dict(schema)
        if p.get("description") and "description" not in prop:
            prop["description"] = p["description"]
        props[name] = prop
        if (p.get("required") or loc == "path") and name not in required:
            required.append(name)

    # path 模板 {id} 未显式声明为参数时补一个 string 属性
    for var in _PATH_VAR_RE.findall(path or ""):
        if var not in props:
            props[var] = {"type": "string"}
        if var not in required:
            required.append(var)

    # OpenAPI 3 requestBody：仅支持 application/json
    rb = operation.get("requestBody")
    if isinstance(rb, dict) and isinstance(rb.get("content"), dict):
        json_schema = None
        for ctype, media in rb["content"].items():
            base = str(ctype).split(";")[0].strip().lower()
            if base == "application/json":
                if isinstance(media, dict):
                    json_schema = media.get("schema")
            else:
                warnings.append(
                    f"跳过不支持的 content type: {ctype} ({method.upper()} {path})"
                )
        add_body_schema(json_schema, bool(rb.get("required")))

    # Swagger 2.0 consumes：非 json 记 warning
    if isinstance(consumes, list):
        for ct in consumes:
            if str(ct).split(";")[0].strip().lower() != "application/json":
                warnings.append(f"跳过不支持的 consumes: {ct} ({method.upper()} {path})")

    return {"type": "object", "properties": props, "required": required}


def import_openapi(spec: dict, tenant_id: str) -> tuple[list[dict], list[str]]:
    """解析 OpenAPI 3.x / Swagger 2.0，为每个 operation 生成工具 schema。

    明确返回 **二元组** ``(tools, warnings)``：

    * ``tools``: ``list[dict]``，每项含
      ``name / description / parameters / method / path / risk_level / server / auth``；
    * ``warnings``: ``list[str]``，记录被跳过的 content type、缺失 paths 等。

    工具名只用小写字母+数字+下划线，长度 <= 64，重名加 ``_2`` 等后缀去重。
    ``description`` 明确写出「该操作会做什么 + 属于哪个风险级」等边界。
    不做任何网络请求；security 仅提取为 auth 提示，绝不写密钥。

    ``tenant_id`` 保留用于按租户溯源/审计，当前工具 schema 与租户无关，
    故不参与生成计算。
    """
    tools: list[dict] = []
    warnings: list[str] = []
    if not isinstance(spec, dict):
        warnings.append("spec 必须是对象(dict)，未生成任何工具")
        return tools, warnings

    paths = spec.get("paths")
    if not isinstance(paths, dict) or not paths:
        warnings.append("spec 缺少 paths（或 paths 为空），未生成任何工具")
        return tools, warnings

    server = _resolve_server(spec)
    global_consumes = spec.get("consumes") or []
    consumed_names: set[str] = set()

    for path, path_item in paths.items():
        if not isinstance(path, str) or not isinstance(path_item, dict):
            continue
        for method in _HTTP_METHODS:
            operation = path_item.get(method)
            if not isinstance(operation, dict):
                continue

            op_id = operation.get("operationId")
            raw_name = op_id if isinstance(op_id, str) and op_id.strip() else f"{method}_{path}"
            name = _normalize_name(raw_name)
            if name in consumed_names:
                suffix = 2
                while True:
                    head = name[:64 - len(str(suffix)) - 1].rstrip("_")
                    candidate = f"{head}_{suffix}"
                    if candidate not in consumed_names:
                        name = candidate
                        break
                    suffix += 1
            consumed_names.add(name)

            risk = classify_risk(method, path, operation)
            parameters = _merge_parameters(
                path_item, operation, method, path,
                operation.get("consumes") or global_consumes, warnings,
            )
            summary = (operation.get("summary") or "").strip()
            description = (operation.get("description") or "").strip()
            lead = "。".join(p for p in (summary, description) if p) or f"调用 {method.upper()} {path}"
            boundary = (
                f"【边界】该操作为 {method.upper()} {path}，风险级别 {risk}"
                f"（low=只读 / medium=写入 / high=删除或资金类，需人工批准）；"
                f"仅访问已声明的服务器 {server or '（未声明 server）'}，不越权访问其他路径。"
            )
            full_desc = f"{lead}。{boundary}"

            tools.append({
                "name": name,
                "description": full_desc,
                "parameters": parameters,
                "method": method.upper(),
                "path": path,
                "risk_level": risk,
                "server": server,
                "auth": _extract_auth(spec, operation),
            })

    return tools, warnings
