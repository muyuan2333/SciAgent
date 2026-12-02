"""测试用的最小 MCP server（stdio，按行 JSON-RPC）。

不依赖网络与第三方包：CI 里起一个真进程，验证客户端握手与工具调用。

两种模式：
* 默认：声明 tools + resources + prompts（验证可选能力）；
* `--tools-only`：只声明 tools（验证「服务端没有这个能力」不等于故障）。
"""
from __future__ import annotations

import json
import sys


def _send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


TOOLS = [
    {
        "name": "echo",
        "description": "原样返回输入文本",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "add",
        "description": "两数相加",
        "inputSchema": {
            "type": "object",
            "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
            "required": ["a", "b"],
        },
    },
]

RESOURCES = [
    {
        "uri": "file:///notes/paper.md",
        "name": "paper.md",
        "description": "一篇笔记",
        "mimeType": "text/markdown",
    },
]

PROMPTS = [
    {
        "name": "summarize",
        "description": "总结一段文本",
        "arguments": [{"name": "text", "description": "待总结内容", "required": True}],
    },
]

RESOURCE_BODY = "# 笔记\n封装退化实验：未封装 1000 小时后效率降至 8% 以下。\n"


def main() -> int:
    tools_only = "--tools-only" in sys.argv[1:]
    caps = {"tools": {}}
    if not tools_only:
        caps.update({"resources": {"listChanged": False}, "prompts": {"listChanged": False}})

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        method = msg.get("method")
        rid = msg.get("id")

        if method == "initialize":
            _send({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": caps,
                "serverInfo": {"name": "fixture-mcp", "version": "0.1.0"},
            }})
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            params = msg.get("params") or {}
            name = params.get("name")
            args = params.get("arguments") or {}
            if name == "echo":
                text = str(args.get("text", ""))
                _send({"jsonrpc": "2.0", "id": rid, "result": {
                    "content": [{"type": "text", "text": f"echo:{text}"}]}})
            elif name == "add":
                total = float(args.get("a", 0)) + float(args.get("b", 0))
                _send({"jsonrpc": "2.0", "id": rid, "result": {
                    "content": [{"type": "text", "text": str(total)}]}})
            else:
                _send({"jsonrpc": "2.0", "id": rid,
                       "error": {"code": -32602, "message": f"unknown tool {name}"}})
        elif method == "resources/list" and not tools_only:
            _send({"jsonrpc": "2.0", "id": rid, "result": {"resources": RESOURCES}})
        elif method == "resources/read" and not tools_only:
            uri = str((msg.get("params") or {}).get("uri") or "")
            if uri != RESOURCES[0]["uri"]:
                _send({"jsonrpc": "2.0", "id": rid,
                       "error": {"code": -32602, "message": f"unknown resource {uri}"}})
            else:
                _send({"jsonrpc": "2.0", "id": rid, "result": {"contents": [
                    {"uri": uri, "mimeType": "text/markdown", "text": RESOURCE_BODY}]}})
        elif method == "prompts/list" and not tools_only:
            _send({"jsonrpc": "2.0", "id": rid, "result": {"prompts": PROMPTS}})
        elif method == "prompts/get" and not tools_only:
            params = msg.get("params") or {}
            if params.get("name") != "summarize":
                _send({"jsonrpc": "2.0", "id": rid,
                       "error": {"code": -32602, "message": "unknown prompt"}})
            else:
                text = str((params.get("arguments") or {}).get("text") or "")
                _send({"jsonrpc": "2.0", "id": rid, "result": {
                    "description": "总结一段文本",
                    "messages": [{"role": "user",
                                  "content": {"type": "text", "text": f"请总结：{text}"}}],
                }})
        elif rid is not None:
            _send({"jsonrpc": "2.0", "id": rid,
                   "error": {"code": -32601, "message": f"unsupported {method}"}})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
