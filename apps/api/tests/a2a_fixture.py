"""测试用 A2A 服务端（v0.3.0 JSON-RPC）：AgentCard + message/send + tasks/get + tasks/cancel。

只够客户端与插件 handler 的测试用：不执行业务，按固定节奏把任务从
working 推到 completed，并回一个带 text part 的产物。要求 Bearer ``test-token``
（AgentCard 除外），用来验证 401 与错误码翻译。
"""
from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = "test-token"
SKILLS = [
    {"id": "echo", "name": "Echo", "description": "回显目标文本",
     "tags": ["test"], "examples": ["说点什么"]},
    {"id": "slow", "name": "Slow", "description": "永远不结束的任务",
     "tags": ["test"], "examples": []},
]
#: task_id -> {"goal", "polls", "state"}
TASKS: dict[str, dict] = {}


def build_card(base: str) -> dict:
    return {
        "protocolVersion": "0.3.0",
        "name": "Fixture Agent",
        "description": "测试用远端 Agent",
        "url": f"{base}/a2a",
        "preferredTransport": "JSONRPC",
        "version": "0.1.0",
        "capabilities": {"streaming": False, "pushNotifications": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": SKILLS,
        "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}},
        "security": [{"bearer": []}],
    }


def _text_of(message: dict) -> str:
    out = []
    for p in message.get("parts") or []:
        if isinstance(p, dict) and (p.get("kind") or p.get("type")) == "text":
            out.append(str(p.get("text") or ""))
    return "\n".join(out)


def _task_obj(task_id: str) -> dict:
    t = TASKS[task_id]
    obj = {
        "kind": "task",
        "id": task_id,
        "contextId": t["contextId"],
        "status": {"state": t["state"], "timestamp": "2026-11-09T00:00:00.000Z"},
        "history": [t["message"]],
        "artifacts": [],
    }
    if t["state"] == "completed":
        obj["artifacts"] = [{
            "artifactId": "echo.txt",
            "name": "echo.txt",
            "parts": [{"kind": "text", "text": f"远端处理完成：{t['goal']}"}],
        }]
    return obj


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    card: dict = {}

    def log_message(self, *a):        # 别把访问日志塞进测试输出
        pass

    # ---------------------------------------------------------- HTTP
    def _auth_ok(self) -> bool:
        header = self.headers.get("Authorization") or ""
        return header.lower() == f"bearer {TOKEN}".lower()

    def _send(self, code: int, obj: dict | None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8") if obj is not None else b""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _rpc(self, rid, result=None, error=None) -> None:
        payload: dict = {"jsonrpc": "2.0", "id": rid}
        if error is not None:
            payload["error"] = error
        else:
            payload["result"] = result
        self._send(200, payload)

    def do_GET(self):                  # noqa: N802
        path = (self.path or "").rstrip("/")
        if path.endswith("/.well-known/agent-card.json"):
            self._send(200, self.card)
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):                 # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        try:
            msg = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            self._send(400, {"error": "bad json"})
            return
        if not (self.path or "").rstrip("/").endswith("/a2a"):
            self._send(404, {"error": "not found"})
            return
        if not self._auth_ok():
            self._send(401, {"jsonrpc": "2.0", "id": msg.get("id"),
                             "error": {"code": -32600, "message": "bad token"}})
            return

        method = str(msg.get("method") or "")
        rid = msg.get("id")
        params = msg.get("params") or {}

        if method == "message/send":
            message = params.get("message") or {}
            meta = message.get("metadata") or {}
            skill = str(meta.get("skillId") or "")
            if skill and skill not in {s["id"] for s in SKILLS}:
                self._rpc(rid, error={"code": -32602,
                                      "message": f"未知 skillId：{skill}"})
                return
            task_id = f"task_fixture_{len(TASKS) + 1}"
            TASKS[task_id] = {
                "goal": _text_of(message),
                "polls": 0,
                "state": "working",
                "contextId": message.get("contextId") or "ctx_fixture",
                "message": message,
                "skill": skill,
            }
            self._rpc(rid, _task_obj(task_id))
            return

        if method == "tasks/get":
            task_id = str(params.get("id") or "")
            if task_id not in TASKS:
                self._rpc(rid, error={"code": -32001, "message": "task not found"})
                return
            TASKS[task_id]["polls"] += 1
            # 第 1 次仍 working，第 2 次完成 —— 让客户端真的走一轮轮询
            if TASKS[task_id]["polls"] >= 2 and TASKS[task_id]["skill"] != "slow":
                TASKS[task_id]["state"] = "completed"
            self._rpc(rid, _task_obj(task_id))
            return

        if method == "tasks/cancel":
            task_id = str(params.get("id") or "")
            if task_id not in TASKS:
                self._rpc(rid, error={"code": -32001, "message": "task not found"})
                return
            if TASKS[task_id]["state"] in ("completed", "failed", "canceled"):
                self._rpc(rid, error={"code": -32002, "message": "not cancelable"})
                return
            TASKS[task_id]["state"] = "canceled"
            self._rpc(rid, _task_obj(task_id))
            return

        self._rpc(rid, error={"code": -32601, "message": f"unknown method {method}"})


def serve(port: int = 0) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    Handler.card = build_card(f"http://127.0.0.1:{srv.server_address[1]}")
    TASKS.clear()
    return srv


if __name__ == "__main__":
    p = int(sys.argv[1]) if len(sys.argv) > 1 else 8991
    print(f"listening on {p}", flush=True)
    serve(p).serve_forever()
