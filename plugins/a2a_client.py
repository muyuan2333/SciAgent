"""A2A 客户端：发现远端 Agent、派任务、取结果。

方向与 ``mcp_client`` 相反，别混：
* MCP  = 我去用别人的**工具**（一次调用一个工具，参数明确）
* A2A  = 我把**一个目标**委派给另一个 Agent，不看它内部怎么拆（黑盒执行）

协议版本 0.3.0 的 JSON-RPC 绑定。响应 ``result`` 是**裸对象 + kind 判别**：
``kind: "task" | "message"``；写成 ``{"task": ...}`` 是 1.0 的写法。

传输选择：这里只走 ``message/send`` + 轮询 ``tasks/get``，不用
``message/stream`` 的 SSE。理由是可测、可超时、断线不丢任务；代价是
中间进度看不到。远端只支持流式而不支持 send 时无法对接（当前未遇到）。

放在 ``plugins/`` 下：插件运行时是独立包，不反向依赖 ``apps.api``。
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
import uuid
from typing import Any
from urllib.parse import urlsplit, urlunsplit

A2A_PROTOCOL_VERSION = "0.3.0"
DEFAULT_TIMEOUT = 30.0
DEFAULT_TASK_TIMEOUT = 300.0
POLL_SECONDS = 0.8

TERMINAL_STATES = frozenset({"completed", "failed", "canceled", "rejected"})

#: 远端 A2A 错误码 → 中文可执行提示
_ERROR_HINTS: dict[int, str] = {
    -32700: "报文不是合法 JSON",
    -32600: "JSON-RPC 信封非法",
    -32601: "远端不支持该方法",
    -32602: "参数不合法",
    -32603: "远端内部错误",
    -32001: "任务不存在（可能已过期或被清理）",
    -32002: "任务已进入终态，无法取消",
    -32003: "远端未启用 push notification",
    -32004: "远端不支持该操作",
    -32005: "远端不接受该内容类型（本客户端只发 text/plain）",
    -32006: "远端返回了不符合规范的响应",
}


class A2AError(RuntimeError):
    pass


def _card_url(url: str) -> str:
    """把用户填的地址规整成 AgentCard 地址。

    支持三种写法：站点根、``/a2a`` 端点、已经是 card 的完整地址。
    """
    raw = str(url or "").strip()
    if not raw:
        raise A2AError("A2A 插件未配置目标地址（entry.url）")
    if not raw.startswith(("http://", "https://")):
        raw = "http://" + raw
    parts = urlsplit(raw)
    path = parts.path.rstrip("/")
    if path.endswith("/.well-known/agent-card.json"):
        return raw
    if path.endswith("/a2a") or path.endswith("/a2a/v1"):
        path = path.rsplit("/a2a", 1)[0]
    return urlunsplit((parts.scheme, parts.netloc, path + "/.well-known/agent-card.json",
                       "", ""))


def _rpc_url(url: str) -> str:
    """卡片里的 ``url`` 字段优先；没有就退回站点根下的 /a2a。"""
    raw = str(url or "").strip()
    if not raw.startswith(("http://", "https://")):
        raw = "http://" + raw
    parts = urlsplit(raw)
    path = parts.path.rstrip("/")
    if path.endswith("/.well-known/agent-card.json"):
        path = path.rsplit("/.well-known/agent-card.json", 1)[0]
    if not path.endswith("/a2a"):
        path = path + "/a2a"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def flatten_task(task: dict) -> str:
    """把 Task 的内容压成纯文本：状态消息 + 各产物的 text/data part。"""
    if not isinstance(task, dict):
        return ""
    chunks: list[str] = []
    status = task.get("status") if isinstance(task.get("status"), dict) else {}
    msg = status.get("message") if isinstance(status.get("message"), dict) else {}
    for part in msg.get("parts") or []:
        text = _part_text(part)
        if text:
            chunks.append(text)
    for art in task.get("artifacts") or []:
        if not isinstance(art, dict):
            continue
        for part in art.get("parts") or []:
            text = _part_text(part)
            if text:
                chunks.append(text)
    return "\n\n".join(c for c in chunks if c).strip()


def _part_text(part: Any) -> str:
    if not isinstance(part, dict):
        return ""
    kind = str(part.get("kind") or part.get("type") or "")
    if kind == "text":
        return str(part.get("text") or "")
    if kind == "data" and isinstance(part.get("data"), dict):
        data = part["data"]
        # 我们自己的服务端会带 note；别家可能只有 name+sizeBytes，都按产物处理
        if "name" in data and ("sizeBytes" in data or "note" in data):
            return f"[产物] {data.get('name')}（{data.get('sizeBytes', 0)} 字节，二进制）"
        return json.dumps(data, ensure_ascii=False)[:2000]
    if kind == "file":
        f = part.get("file") or {}
        return f"[文件] {f.get('name') or f.get('uri') or ''}"
    return ""


class A2AClient:
    """一个远端 A2A Agent 的客户端。无持久连接，方法间无状态（除卡片缓存）。"""

    def __init__(self, url: str, headers: dict[str, str] | None = None,
                 timeout: float = DEFAULT_TIMEOUT, bearer: str = "") -> None:
        self.entry_url = str(url or "")
        self.headers = {"Content-Type": "application/json",
                        "Accept": "application/json",
                        **(headers or {})}
        if bearer and "Authorization" not in self.headers:
            self.headers["Authorization"] = f"Bearer {bearer}"
        self.timeout = timeout
        self._card: dict[str, Any] | None = None
        self._next_id = 1

    # ------------------------------------------------------------ 基础收发
    def _post(self, url: str, payload: dict) -> dict:
        req = urllib.request.Request(
            url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method="POST", headers=self.headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            raise A2AError(f"HTTP {exc.code}：{detail or exc.reason}") from exc
        except urllib.error.URLError as exc:
            raise A2AError(f"网络不可达：{exc.reason}") from exc
        try:
            return json.loads(raw.decode("utf-8", "replace")) if raw else {}
        except Exception as exc:
            raise A2AError("远端返回的不是 JSON") from exc

    def _get_json(self, url: str) -> dict:
        req = urllib.request.Request(url, method="GET", headers={
            k: v for k, v in self.headers.items() if k.lower() != "content-type"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raise A2AError(f"取 AgentCard 失败：HTTP {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise A2AError(f"网络不可达：{exc.reason}") from exc
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except Exception as exc:
            raise A2AError("AgentCard 不是合法 JSON") from exc

    def rpc(self, method: str, params: dict | None = None) -> dict:
        rid = self._next_id
        self._next_id += 1
        body = self._post(self.rpc_url(), {"jsonrpc": "2.0", "id": rid,
                                           "method": method, "params": params or {}})
        if not isinstance(body, dict):
            raise A2AError("远端返回的不是 JSON-RPC 响应")
        err = body.get("error")
        if isinstance(err, dict):
            code = int(err.get("code") or 0)
            hint = _ERROR_HINTS.get(code, "远端拒绝")
            raise A2AError(f"{hint}（{code}）：{err.get('message') or ''}"[:300])
        result = body.get("result")
        if result is None:
            raise A2AError(f"{method} 没有返回 result")
        return result

    # ------------------------------------------------------------ 发现
    def fetch_card(self, refresh: bool = False) -> dict:
        if self._card is not None and not refresh:
            return self._card
        card = self._get_json(_card_url(self.entry_url))
        if not isinstance(card, dict) or "skills" not in card:
            raise A2AError("远端 AgentCard 结构不符合 A2A 规范（缺 skills）")
        self._card = card
        return card

    def rpc_url(self) -> str:
        """卡片声明的 url 优先——远端可能挂在反代子路径下。"""
        try:
            declared = str(self.fetch_card().get("url") or "").strip()
        except A2AError:
            declared = ""
        return _rpc_url(declared or self.entry_url)

    def skills(self) -> list[dict]:
        return list(self.fetch_card().get("skills") or [])

    # ------------------------------------------------------------ 任务
    def message_send(self, message: dict) -> dict:
        result = self.rpc("message/send", {"message": message})
        kind = str(result.get("kind") or "")
        if kind == "message":                      # 远端直接回消息，没有建任务
            return {"kind": "task", "id": "", "contextId": "",
                    "status": {"state": "completed", "message": result},
                    "artifacts": [], "history": []}
        if kind != "task":
            raise A2AError(f"远端返回的 result 既不是 task 也不是 message（kind={kind or '空'}）")
        return result

    def get_task(self, task_id: str, history_length: int | None = None) -> dict:
        params: dict[str, Any] = {"id": task_id}
        if history_length is not None:
            params["historyLength"] = history_length
        result = self.rpc("tasks/get", params)
        return result

    def cancel(self, task_id: str) -> dict:
        return self.rpc("tasks/cancel", {"id": task_id})

    def run(self, text: str = "", skill_id: str = "",
            skill_params: dict | None = None, metadata: dict | None = None,
            wait: bool = True, timeout: float = DEFAULT_TASK_TIMEOUT,
            poll: float = POLL_SECONDS) -> dict:
        """派一个任务并（默认）等它到终态。返回 {task, state, text, taskId}。"""
        meta: dict[str, Any] = dict(metadata or {})
        if skill_id:
            meta["skillId"] = skill_id
        if skill_params:
            meta["skillParams"] = {str(k): str(v) for k, v in skill_params.items()}
        message: dict[str, Any] = {
            "kind": "message", "role": "user", "messageId": uuid.uuid4().hex,
            "parts": [{"kind": "text", "text": text or "（按技能参数执行）"}],
        }
        if meta:
            message["metadata"] = meta
        task = self.message_send(message)
        task_id = str(task.get("id") or "")
        state = str((task.get("status") or {}).get("state") or "")
        if not wait or not task_id or state in TERMINAL_STATES:
            return {"task": task, "state": state, "text": flatten_task(task),
                    "taskId": task_id}

        deadline = time.time() + max(float(timeout), 1.0)
        while time.time() < deadline:
            time.sleep(min(poll, max(deadline - time.time(), 0.05)))
            task = self.get_task(task_id)
            state = str((task.get("status") or {}).get("state") or "")
            if state in TERMINAL_STATES:
                break
        if state not in TERMINAL_STATES:
            raise A2AError(f"等待远端任务超时（{int(timeout)}s），任务仍为 {state or '未知'}；"
                           f"taskId={task_id} 可稍后用 tasks/get 续查")
        return {"task": task, "state": state, "text": flatten_task(task),
                "taskId": task_id}


def probe(url: str, headers: dict[str, str] | None = None, bearer: str = "",
          timeout: float = DEFAULT_TIMEOUT) -> dict:
    """注册前的连通性检查：拉 AgentCard，列出它声明的 skills。"""
    client = A2AClient(url, headers=headers, bearer=bearer, timeout=timeout)
    card = client.fetch_card()
    skills = []
    for s in card.get("skills") or []:
        if not isinstance(s, dict):
            continue
        skills.append({
            "name": str(s.get("id") or ""),
            "description": str(s.get("description") or ""),
            "input_schema": {"tags": s.get("tags") or [],
                             "examples": s.get("examples") or []},
        })
    return {
        "ok": True,
        "agent": {"name": card.get("name"), "description": card.get("description"),
                  "version": card.get("version"), "url": card.get("url")},
        "protocol_version": card.get("protocolVersion"),
        "tools": skills,
    }


__all__ = ["A2AClient", "A2AError", "probe", "flatten_task",
           "A2A_PROTOCOL_VERSION", "TERMINAL_STATES"]
