"""测试用 MCP HTTP server（streamable HTTP，JSON 或 SSE 响应）。

`?mode=sse` 时把响应包成 `text/event-stream`，用来验证 SSE 解析分支。
"""
from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOOLS = [{
    "name": "echo",
    "description": "原样返回",
    "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}},
}]

RESOURCES = [{
    "uri": "https://example.org/data.csv",
    "name": "data.csv",
    "description": "演示数据",
    "mimeType": "text/csv",
}]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        try:
            msg = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            msg = {}
        method = msg.get("method")
        rid = msg.get("id")
        sse = "sse" in (self.path or "")

        if method == "initialize":
            result = {"protocolVersion": "2024-11-05",
                      "capabilities": {"tools": {}, "resources": {}},
                      "serverInfo": {"name": "fixture-http", "version": "0.1.0"}}
        elif method == "notifications/initialized":
            self._send(202, b"", "application/json", sse=False, rid=None)
            return
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "resources/list":
            result = {"resources": RESOURCES}
        elif method == "resources/read":
            uri = str((msg.get("params") or {}).get("uri") or "")
            result = {"contents": [{"uri": uri, "mimeType": "text/csv",
                                    "text": "a,b\n1,2\n"}]}
        elif method == "tools/call":
            params = msg.get("params") or {}
            if params.get("name") == "echo":
                text = str((params.get("arguments") or {}).get("text", ""))
                result = {"content": [{"type": "text", "text": f"http-echo:{text}"}]}
            else:
                self._send_json({"jsonrpc": "2.0", "id": rid,
                                 "error": {"code": -32602, "message": "unknown tool"}},
                                sse=sse)
                return
        else:
            self._send_json({"jsonrpc": "2.0", "id": rid,
                             "error": {"code": -32601, "message": "unsupported"}}, sse=sse)
            return

        self._send_json({"jsonrpc": "2.0", "id": rid, "result": result}, sse=sse)

    def _send_json(self, obj, sse: bool = False):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        if sse:
            body = b"event: message\ndata: " + body + b"\n\n"
            self._send(200, body, "text/event-stream", sse=True, rid=obj.get("id"))
        else:
            self._send(200, body, "application/json", sse=False, rid=obj.get("id"))

    def _send(self, code, body, ctype, sse, rid):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Mcp-Session-Id", "fixture-session")
        self.end_headers()
        if body:
            self.wfile.write(body)


def serve(port: int = 0) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    return srv


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8977
    print(f"listening on {port}", flush=True)
    serve(port).serve_forever()
