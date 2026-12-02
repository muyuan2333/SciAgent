"""MCP（Model Context Protocol）客户端：stdio 传输的 JSON-RPC 实现。

放在 plugins/ 下而不是 apps/api/：插件运行时是独立包，不反向依赖 apps.api。

协议要点（照官方 spec，别凭印象写）：
1. stdio 传输是**按行分隔的 JSON-RPC 2.0**，不是 LSP 的 Content-Length 头；
2. 握手三步：`initialize` → 等响应 → 发 `notifications/initialized`；
3. 之后才允许 `tools/list` / `tools/call`；
4. 服务端可能主动发通知（日志）或请求（roots/list、sampling），必须应答，
   否则对方会一直等、表现为「调用卡住」。

安全：只允许启动白名单里的可执行文件（node / npx / python / uvx …），
命令以列表形式传入、不经 shell 拼接；每次启动都落审计。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from queue import Empty, Queue
from typing import Any

MCP_PROTOCOL_VERSION = "2024-11-05"
DEFAULT_TIMEOUT = 30.0
INIT_TIMEOUT = 120.0          # npx 首次会现下载包，给足冷启动时间

# 允许启动的可执行文件（按 basename 比对，不含扩展名）
_DEFAULT_ALLOWED = {
    "node", "npx", "npm", "python", "python3", "py", "uvx", "uv", "bunx", "deno",
}


class MCPError(RuntimeError):
    """MCP 调用失败。

    保留 JSON-RPC 的 `code`：`resources/list`、`prompts/list` 这类**可选能力**，
    服务端不支持时也回 -32601，若把「没有这个能力」和「真的坏了」混为一谈，
    报告里就会把正常 server 误标成故障。
    """

    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


METHOD_NOT_FOUND = -32601


class _OptionalCapabilities:
    """MCP 的 resources / prompts：两组**可选**能力。

    服务端没在 initialize 里声明就别问（问也只会吃 -32601），声明了才发请求；
    真失败照样抛 MCPError，由上层决定是降级还是报错。
    """

    capabilities: dict[str, Any] = {}

    def _supports(self, name: str) -> bool:
        # 用「键存在」判断，不用真值：`"resources": {}` 是合法的「支持、无选项」，
        # 按 `bool({})` 判会把它当成不支持。
        caps = getattr(self, "capabilities", None)
        return isinstance(caps, dict) and name in caps

    def list_resources(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(20):                      # 分页上限，防服务端异常刷屏
            result = self.request("resources/list", {"cursor": cursor} if cursor else {})
            items.extend(result.get("resources") or [])
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return items

    def read_resource(self, uri: str) -> dict[str, Any]:
        return self.request("resources/read", {"uri": uri})

    def list_prompts(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(20):
            result = self.request("prompts/list", {"cursor": cursor} if cursor else {})
            items.extend(result.get("prompts") or [])
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return items

    def get_prompt(self, name: str,
                   arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.request("prompts/get",
                            {"name": name, "arguments": arguments or {}})


def _allowed_commands() -> set[str]:
    raw = os.getenv("SCILOOP_MCP_ALLOWED_COMMANDS", "").strip()
    if raw:
        return {x.strip().lower() for x in raw.split(",") if x.strip()}
    return set(_DEFAULT_ALLOWED)


def _basename(cmd: str) -> str:
    name = os.path.basename(str(cmd or "")).lower()
    if name.endswith(".exe"):
        name = name[:-4]
    if name.endswith((".cmd", ".bat")):
        name = name.rsplit(".", 1)[0]
    return name


def check_command_allowed(command: str) -> None:
    base = _basename(command)
    if base not in _allowed_commands():
        allowed = ", ".join(sorted(_allowed_commands()))
        raise MCPError(f"不允许启动「{base or command}」，仅支持：{allowed}"
                       "（可用 SCILOOP_MCP_ALLOWED_COMMANDS 覆盖）")


def build_argv(command: str, args: list[str] | None = None) -> list[str]:
    """拼出可执行的 argv。Windows 上 .cmd/.bat 必须经 cmd.exe 才能起。"""
    exe = shutil.which(command) or command
    argv = [exe, *(str(a) for a in (args or []))]
    if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
        return [os.environ.get("COMSPEC", "cmd.exe"), "/c", *argv]
    return argv


class StdioMCPClient(_OptionalCapabilities):
    """一个 MCP server 进程 + 一条 JSON-RPC 会话。"""

    def __init__(self, command: str, args: list[str] | None = None,
                 env: dict[str, str] | None = None, cwd: str | None = None,
                 timeout: float = DEFAULT_TIMEOUT) -> None:
        check_command_allowed(command)
        self.command = command
        self.args = list(args or [])
        self.env = {**os.environ, **(env or {})}
        self.env.setdefault("PYTHONIOENCODING", "utf-8")
        self.cwd = cwd
        self.timeout = timeout
        self.proc: subprocess.Popen | None = None
        self.server_info: dict[str, Any] = {}
        self.protocol_version = ""
        self.capabilities: dict[str, Any] = {}
        self._stdout_q: Queue = Queue()
        self._stderr: list[str] = []
        self._next_id = 1
        self._lock = threading.Lock()

    # ------------------------------------------------------------ 生命周期
    def start(self) -> "StdioMCPClient":
        argv = build_argv(self.command, self.args)
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self.proc = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, encoding="utf-8",
                errors="replace", bufsize=1, env=self.env, cwd=self.cwd,
                creationflags=creationflags)
        except FileNotFoundError as exc:
            raise MCPError(self._missing_command_hint()) from exc
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()
        self.initialize()
        return self

    def _missing_command_hint(self) -> str:
        """命令不存在时给可执行的下一步，而不是只回一句「不存在」。

        真机上最常见的是机器没装 Node.js：用户选了「本地文件系统」模板，
        报「命令不存在：npx」等于什么都没说。
        """
        name = os.path.basename(self.command or "").lower()
        base = name.rsplit(".", 1)[0]
        if base in ("npx", "node", "npm", "bunx", "deno"):
            return (f"命令不存在：{self.command}（这个 MCP server 需要 Node.js）。"
                    "请先安装 Node.js（https://nodejs.org）后重试；"
                    "或者改用 HTTP 传输的 MCP 服务（填服务地址而不是启动命令）。")
        if base in ("uvx", "uv"):
            return (f"命令不存在：{self.command}（需要 Python 的 uv 工具）。"
                    "请先安装 uv（https://docs.astral.sh/uv/）后重试。")
        if base.startswith("python"):
            return (f"命令不存在：{self.command}。请确认 Python 在 PATH 上，"
                    "或改用其他启动方式。")
        return f"命令不存在：{self.command}"

    def _read_stdout(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            return
        for line in proc.stdout:
            line = line.strip()
            if line:
                self._stdout_q.put(line)

    def _read_stderr(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        for line in proc.stderr:
            text = line.strip()
            if text:
                self._stderr.append(text)
                if len(self._stderr) > 200:
                    del self._stderr[:100]

    def close(self) -> None:
        proc = self.proc
        self.proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        # Windows：进程是通过 cmd.exe 起的（npx.CMD），terminate 只杀 cmd，
        # 真正的 node 子进程会变成孤儿。必须按进程树杀。
        if os.name == "nt" and proc.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    # 不要 PIPE：taskkill 输出是本地编码，UTF-8 模式下会解码炸掉
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except Exception:
                pass
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def __enter__(self) -> "StdioMCPClient":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    # ------------------------------------------------------------ 基础收发
    def _send(self, payload: dict[str, Any]) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise MCPError("MCP 进程未运行" + (f"：{' | '.join(self._stderr[-3:])}" if self._stderr else ""))
        proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    def _handle_server_message(self, msg: dict[str, Any]) -> bool:
        """处理服务端主动发来的消息。返回 True 表示这是响应（由调用方消费）。"""
        if "id" in msg and ("result" in msg or "error" in msg):
            return True
        method = msg.get("method")
        if method and "id" in msg:
            # 服务端请求：能答就答，答不了给个空结果，避免对方一直等
            if method == "roots/list":
                self._send({"jsonrpc": "2.0", "id": msg["id"], "result": {"roots": []}})
            elif method == "ping":
                self._send({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
            else:
                self._send({"jsonrpc": "2.0", "id": msg["id"],
                            "error": {"code": -32601, "message": f"unsupported: {method}"}})
        return False

    def request(self, method: str, params: dict[str, Any] | None = None,
                timeout: float | None = None) -> dict[str, Any]:
        with self._lock:
            rid = self._next_id
            self._next_id += 1
            self._send({"jsonrpc": "2.0", "id": rid, "method": method,
                        "params": params or {}})
        deadline = time.time() + (timeout or self.timeout)
        while time.time() < deadline:
            try:
                raw = self._stdout_q.get(timeout=0.3)
            except Empty:
                if not self.alive:
                    raise MCPError("MCP 进程已退出" +
                                   (f"：{' | '.join(self._stderr[-3:])}" if self._stderr else ""))
                continue
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            self._handle_server_message(msg)
            if msg.get("id") != rid:
                continue
            if "error" in msg:
                err = msg["error"] or {}
                raise MCPError(f"{method} 失败：{err.get('message') or err}",
                           code=err.get("code"))
            return msg.get("result") or {}
        raise MCPError(f"{method} 超时（{timeout or self.timeout}s）")

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    # ------------------------------------------------------------ MCP 语义
    def initialize(self) -> dict[str, Any]:
        result = self.request("initialize", {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "SciAgent", "version": "1.0.0"},
        }, timeout=INIT_TIMEOUT)
        self.server_info = result.get("serverInfo") or {}
        self.protocol_version = str(result.get("protocolVersion") or MCP_PROTOCOL_VERSION)
        self.capabilities = result.get("capabilities") or {}
        self.notify("notifications/initialized")
        return result

    def list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(20):                      # 分页上限，防服务端异常刷屏
            params = {"cursor": cursor} if cursor else {}
            result = self.request("tools/list", params)
            tools.extend(result.get("tools") or [])
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None,
                  timeout: float | None = None) -> dict[str, Any]:
        result = self.request("tools/call",
                              {"name": name, "arguments": arguments or {}},
                              timeout=timeout)
        return result


def _probe_extras(client: Any) -> dict[str, Any]:
    """探测可选能力：只有服务端声明过才去问，问崩了也只记录、不影响 `ok`。

    返回 `resources` / `prompts`（清单）+ `unsupported`（没声明的能力名）+
    `errors`（声明了却没列出来的原因，通常是真的坏）。
    """
    out: dict[str, Any] = {"resources": [], "prompts": [],
                           "unsupported": [], "errors": {}}
    caps = getattr(client, "capabilities", None) or {}
    for name in ("resources", "prompts"):
        # 键存在即支持：`"resources": {}`（无选项）是合法的声明方式
        if name not in caps:
            out["unsupported"].append(name)
            continue
        try:
            listed = client.list_resources() if name == "resources" else client.list_prompts()
        except MCPError as exc:
            out["errors"][name] = str(exc)[:200]
            continue
        except Exception as exc:                 # 服务端返回结构畸形也不该炸整次探测
            out["errors"][name] = f"{type(exc).__name__}: {exc}"[:200]
            continue
        if name == "resources":
            out["resources"] = [
                {"uri": r.get("uri"), "name": r.get("name", ""),
                 "description": r.get("description", ""),
                 "mime_type": r.get("mimeType", "")}
                for r in listed if isinstance(r, dict)]
        else:
            out["prompts"] = [
                {"name": p.get("name"), "description": p.get("description", ""),
                 "arguments": p.get("arguments") or []}
                for p in listed if isinstance(p, dict)]
    return out


def probe(command: str, args: list[str] | None = None, cwd: str | None = None,
          timeout: float = INIT_TIMEOUT) -> dict[str, Any]:
    """临时起一个 server 列出工具（注册前的连通性检查）。"""
    client = StdioMCPClient(command, args, cwd=cwd, timeout=timeout)
    try:
        client.start()
        tools = client.list_tools()
        return {
            "ok": True,
            "server": client.server_info,
            "protocol_version": client.protocol_version,
            "capabilities": getattr(client, "capabilities", {}) or {},
            "tools": [{"name": t.get("name"), "description": t.get("description", ""),
                       "input_schema": t.get("inputSchema") or {}} for t in tools],
            **_probe_extras(client),
        }
    finally:
        client.close()


def flatten_content(result: dict[str, Any]) -> str:
    """把 tools/call 的 content 数组压成纯文本（text 拼接，其余给个占位）。"""
    parts: list[str] = []
    for item in result.get("content") or []:
        if not isinstance(item, dict):
            parts.append(str(item))
            continue
        kind = item.get("type")
        if kind == "text":
            parts.append(str(item.get("text") or ""))
        elif kind == "resource":
            res = item.get("resource") or {}
            parts.append(str(res.get("text") or res.get("uri") or ""))
        elif kind == "image":
            parts.append(f"[image {item.get('mimeType') or ''}]")
        else:
            parts.append(json.dumps(item, ensure_ascii=False)[:500])
    return "\n".join(p for p in parts if p).strip()


def flatten_resource(result: dict[str, Any]) -> str:
    """把 `resources/read` 的 `contents` 压成纯文本。

    注意字段名：`resources/read` 返回的是 **`contents`（复数）**，而 `tools/call`
    返回 `content`（单数）。用 `flatten_content` 读资源会静默得到空串——
    这种「不报错但拿不到内容」的坑比异常更难查，所以单独一个函数。
    """
    parts: list[str] = []
    for item in result.get("contents") or []:
        if not isinstance(item, dict):
            parts.append(str(item))
            continue
        if item.get("text"):
            parts.append(str(item["text"]))
        elif item.get("blob"):
            parts.append(f"[blob {item.get('mimeType') or ''} "
                         f"{len(str(item['blob']))}B]")
        else:
            parts.append(str(item.get("uri") or ""))
    return "\n".join(p for p in parts if p).strip()


__all__ = ["MCPError", "StdioMCPClient", "probe", "flatten_content",
           "flatten_resource", "check_command_allowed", "build_argv",
           "METHOD_NOT_FOUND", "MCP_PROTOCOL_VERSION"]


# ============================================================ HTTP 传输
class HTTPMCPClient(_OptionalCapabilities):
    """Streamable HTTP 传输：POST JSON-RPC，响应可能是 JSON 或 SSE 流。

    spec 要点：
    - 请求头 `Accept: application/json, text/event-stream`；
    - 服务端可能在响应头返回 `Mcp-Session-Id`，后续请求必须带上；
    - 响应是 SSE 时，逐行读 `data: {...}`，取 id 匹配的那条。
    """

    def __init__(self, url: str, headers: dict[str, str] | None = None,
                 timeout: float = DEFAULT_TIMEOUT) -> None:
        if not str(url or "").startswith(("http://", "https://")):
            raise MCPError(f"非法的 MCP URL：{url}")
        self.url = str(url)
        self.headers = {"Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream",
                        **(headers or {})}
        self.timeout = timeout
        self.session_id = ""
        self.server_info: dict[str, Any] = {}
        self.protocol_version = ""
        self.capabilities: dict[str, Any] = {}
        self._next_id = 1
        self._closed = False

    # ---- 生命周期（与 stdio 客户端保持同一套接口）
    def start(self) -> "HTTPMCPClient":
        self.initialize()
        return self

    @property
    def alive(self) -> bool:
        return not self._closed

    def close(self) -> None:
        self._closed = True

    def __enter__(self) -> "HTTPMCPClient":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ---- 收发
    def _post(self, payload: dict[str, Any]) -> tuple[str, bytes]:
        import urllib.error
        import urllib.request

        headers = dict(self.headers)
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        req = urllib.request.Request(
            self.url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    self.session_id = sid
                ctype = (resp.headers.get("Content-Type") or "").lower()
                return ctype, resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            raise MCPError(f"HTTP {exc.code}：{detail or exc.reason}") from exc
        except urllib.error.URLError as exc:
            raise MCPError(f"网络不可达：{exc.reason}") from exc

    @staticmethod
    def _from_sse(body: bytes, rid: int) -> dict[str, Any] | None:
        found = None
        for raw in body.decode("utf-8", "replace").splitlines():
            line = raw.strip()
            if not line.startswith("data:"):
                continue
            chunk = line[5:].strip()
            if not chunk or chunk == "[DONE]":
                continue
            try:
                msg = json.loads(chunk)
            except Exception:
                continue
            if isinstance(msg, dict) and msg.get("id") == rid:
                found = msg
        return found

    def request(self, method: str, params: dict[str, Any] | None = None,
                timeout: float | None = None) -> dict[str, Any]:
        rid = self._next_id
        self._next_id += 1
        if timeout:
            self.timeout = timeout
        ctype, body = self._post({"jsonrpc": "2.0", "id": rid, "method": method,
                                  "params": params or {}})
        msg: dict[str, Any] | None = None
        if "text/event-stream" in ctype:
            msg = self._from_sse(body, rid)
        elif body:
            try:
                parsed = json.loads(body.decode("utf-8", "replace"))
                if isinstance(parsed, dict) and parsed.get("id") == rid:
                    msg = parsed
                elif isinstance(parsed, dict) and ("result" in parsed or "error" in parsed):
                    msg = parsed
            except Exception:
                msg = None
        if msg is None:
            raise MCPError(f"{method} 未收到有效响应（Content-Type: {ctype or '未知'}）")
        if "error" in msg:
            err = msg["error"] or {}
            raise MCPError(f"{method} 失败：{err.get('message') or err}",
                           code=err.get("code"))
        return msg.get("result") or {}

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        try:
            self._post({"jsonrpc": "2.0", "method": method, "params": params or {}})
        except MCPError:
            pass

    # ---- MCP 语义
    def initialize(self) -> dict[str, Any]:
        result = self.request("initialize", {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "SciAgent", "version": "1.0.0"},
        }, timeout=INIT_TIMEOUT)
        self.server_info = result.get("serverInfo") or {}
        self.protocol_version = str(result.get("protocolVersion") or MCP_PROTOCOL_VERSION)
        self.capabilities = result.get("capabilities") or {}
        self.notify("notifications/initialized")
        return result

    def list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(20):
            result = self.request("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(result.get("tools") or [])
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None,
                  timeout: float | None = None) -> dict[str, Any]:
        return self.request("tools/call",
                            {"name": name, "arguments": arguments or {}},
                            timeout=timeout)


def create_client(entry: dict, timeout: float = DEFAULT_TIMEOUT):
    """按 entry 选传输：有 url 走 HTTP，有 command 走 stdio。"""
    entry = entry or {}
    url = str(entry.get("url") or entry.get("server") or "").strip()
    command = str(entry.get("command") or "").strip()
    if url:
        headers = entry.get("headers") if isinstance(entry.get("headers"), dict) else None
        return HTTPMCPClient(url, headers=headers,
                             timeout=float(entry.get("timeout") or timeout))
    if command:
        return StdioMCPClient(command, [str(a) for a in (entry.get("args") or [])],
                              cwd=entry.get("cwd") or None,
                              timeout=float(entry.get("timeout") or timeout))
    raise MCPError("MCP 插件既没有 command 也没有 url")


def probe_http(url: str, headers: dict[str, str] | None = None,
               timeout: float = INIT_TIMEOUT) -> dict[str, Any]:
    client = HTTPMCPClient(url, headers=headers, timeout=timeout)
    try:
        client.start()
        tools = client.list_tools()
        return {"ok": True, "server": client.server_info,
                "protocol_version": client.protocol_version,
                "capabilities": getattr(client, "capabilities", {}) or {},
                "tools": [{"name": t.get("name"), "description": t.get("description", ""),
                           "input_schema": t.get("inputSchema") or {}} for t in tools],
                **_probe_extras(client)}
    finally:
        client.close()
