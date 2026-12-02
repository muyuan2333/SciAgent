"""MCP 一键接入模板与配置导入。

为什么要有这个
--------------
让用户手填 `npx -y @modelcontextprotocol/server-filesystem D:\\work` 是不合理的——
参数顺序、`-y` 的含义、目录要绝对路径，任何一处错都要来回试。
这里把常见 server 固化成一两个填空，并且**只收录核验过包名的**，
避免出现「列表里有、点了装不上」的假模板。

两份入口：
- `PRESETS`：预置模板，前端渲染成卡片，只填关键参数；
- `parse_mcp_config()`：接受 Claude Desktop / Cursor 那种 `mcpServers` 配置，
  粘进来就能导——已经有 MCP 配置的人不必重填一遍。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

# 占位符形如 {dir}，由前端传入的 params 填充
_PH = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")

PRESETS: list[dict[str, Any]] = [
    {
        "id": "filesystem",
        "name": "本地文件系统",
        "description": "让 agent 读写指定目录下的文件。接上后可以说「分析 D:\\data\\a.csv」直接生效。",
        "transport": "stdio",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", "{dir}"],
        "params": [{
            "name": "dir", "label": "允许访问的目录", "kind": "directory",
            "required": True, "placeholder": "D:\\work\\data",
            "help": "只能访问这个目录及其子目录，建议单独建一个工作目录",
        }],
        "risk_level": "medium",
        "package": "@modelcontextprotocol/server-filesystem",
        "tools_hint": ["read_text_file", "list_directory", "write_file", "get_file_info"],
    },
    {
        "id": "memory",
        "name": "记忆库",
        "description": "基于知识图谱的持久记忆，跨会话记住事实与关系。",
        "transport": "stdio",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-memory"],
        "params": [{
            "name": "memory_file", "label": "记忆文件（可留空）", "kind": "file",
            "required": False, "placeholder": "D:\\work\\memory.json",
            "help": "留空则用 server 默认位置",
        }],
        "env_map": {"MEMORY_FILE_PATH": "memory_file"},
        "risk_level": "low",
        "package": "@modelcontextprotocol/server-memory",
        "tools_hint": ["create_entities", "search_nodes", "read_graph"],
    },
    {
        "id": "everything",
        "name": "协议自测台",
        "description": "官方参考实现，工具齐全（echo/add/longTask 等），用来验证客户端是否接对。",
        "transport": "stdio",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-everything"],
        "params": [],
        "risk_level": "low",
        "package": "@modelcontextprotocol/server-everything",
        "tools_hint": ["echo", "add"],
    },
]

PRESET_BY_ID = {p["id"]: p for p in PRESETS}


def env_dirs() -> dict[str, str]:
    """给前端「常用目录」快捷入口用；取不到的就不给。"""
    home = Path.home()
    out: dict[str, str] = {"home": str(home)}
    for label, name in (("desktop", "Desktop"), ("documents", "Documents"),
                        ("downloads", "Downloads")):
        p = home / name
        if p.is_dir():
            out[label] = str(p)
    return out


def _fill(template: str, params: dict[str, Any]) -> str:
    def sub(m: re.Match) -> str:
        key = m.group(1)
        val = params.get(key)
        return str(val) if val is not None else m.group(0)
    return _PH.sub(sub, template)


def resolve_preset(preset: dict[str, Any], params: dict[str, Any] | None = None
                   ) -> dict[str, Any]:
    """把模板 + 参数解析成可执行的 entry（args / env 都填好）。

    必填项缺失抛 ValueError，交由路由转 400——不要拿半成品去起进程。
    """
    params = {k: v for k, v in (params or {}).items() if v is not None and str(v).strip()}
    missing = []
    for spec in preset.get("params") or []:
        name = str(spec.get("name") or "")
        if spec.get("required", True) and not params.get(name):
            missing.append(str(spec.get("label") or name))
    if missing:
        raise ValueError(f"缺少必填项：{'、'.join(missing)}")

    args = [_fill(str(a), params) for a in (preset.get("args") or [])]
    if any("{" in a for a in args):
        raise ValueError("参数未填完整，仍有占位符未替换")
    entry: dict[str, Any] = {
        "type": "mcp",
        "command": preset["command"],
        "args": args,
        "timeout": 180,
    }
    env_map = preset.get("env_map") or {}
    env = {}
    for env_key, param_name in env_map.items():
        val = params.get(param_name)
        if val:
            env[env_key] = str(val)
    if env:
        entry["env"] = env
    return entry


def parse_mcp_config(raw: Any) -> list[dict[str, Any]]:
    """解析 mcpServers 配置，归一化成 [{name, entry}]。

    兼容三种写法：
    1. `{"mcpServers": {...}}`（Claude Desktop / Cursor）
    2. 直接是 `{name: {...}}` 的映射
    3. `{name, command, args}` 的单个对象
    """
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ValueError("配置为空")
        try:
            raw = json.loads(text)
        except Exception as exc:
            raise ValueError(f"不是合法 JSON：{exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("配置必须是 JSON 对象")

    if isinstance(raw.get("mcpServers"), dict):
        servers = raw["mcpServers"]
    elif "command" in raw or "url" in raw:
        servers = {str(raw.get("name") or "mcp"): raw}
    else:
        servers = raw

    out: list[dict[str, Any]] = []
    for name, spec in servers.items():
        if not isinstance(spec, dict):
            continue
        entry: dict[str, Any] = {"type": "mcp"}
        if spec.get("command"):
            entry["command"] = str(spec["command"])
            args = spec.get("args") or []
            if isinstance(args, str):
                args = [args]
            entry["args"] = [str(a) for a in args]
        elif spec.get("url") or spec.get("server"):
            entry["url"] = str(spec.get("url") or spec.get("server"))
            if isinstance(spec.get("headers"), dict):
                entry["headers"] = {str(k): str(v) for k, v in spec["headers"].items()}
        else:
            continue
        if isinstance(spec.get("env"), dict):
            entry["env"] = {str(k): str(v) for k, v in spec["env"].items()}
        if spec.get("timeout"):
            try:
                entry["timeout"] = int(spec["timeout"])
            except Exception:
                pass
        out.append({"name": str(name), "entry": entry})
    if not out:
        raise ValueError("没有解析出任何可用的 MCP server（需要 command 或 url）")
    return out


def default_plugin_id(name: str, prefix: str = "mcp") -> str:
    """把 server 名转成稳定的 plugin_id。

    纯中文名会被清空，早先直接回落成 `mcp.server`——装第二个中文模板就撞车了。
    这里改成按名字哈希补一个短后缀，保证不同名字永远不同 id。
    """
    raw = str(name or "")
    slug = re.sub(r"[^a-zA-Z0-9_.-]+", "-", raw).strip("-").lower()
    if not slug:
        slug = "server-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:6]
    return f"{prefix}.{slug}"[:64]


def default_manifest(name: str, entry: dict[str, Any],
                     tools: list[str] | None = None,
                     tool_meta: list[dict[str, Any]] | None = None,
                     plugin_id: str | None = None) -> dict[str, Any]:
    """生成可直接提交给 /v1/plugins/manifests 的清单。"""
    # 注意：register() 的契约字段是 `id`（路由层才叫 plugin_id），别写成 plugin_id，
    # 否则会得到「缺少必填字段：id」。
    return {
        "id": plugin_id or default_plugin_id(name),
        "name": f"MCP · {name}",
        "version": "1.0.0",
        "author": "mcp",
        "entry": {
            **entry,
            "tools": list(tools or []),
            "tool_meta": list(tool_meta or []),
        },
        "permissions": [],
        "data_policy": {"outbound": "none"},
        "risk_level": "medium",
        "rate_limit": {"rps": 5, "daily": 500},
    }


__all__ = ["PRESETS", "PRESET_BY_ID", "env_dirs", "resolve_preset",
           "parse_mcp_config", "default_manifest", "default_plugin_id"]
