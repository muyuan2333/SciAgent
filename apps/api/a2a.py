"""A2A（Agent2Agent）协议服务端：让外部 Agent 发现并调用本平台的能力。

## 为什么是 v0.3.0 的 JSON-RPC 绑定

A2A 1.0 把方法名改成了 `SendMessage` / `GetTask` / `CancelTask`，Part 去掉 `kind`
判别符，流式结果改成 `StreamResponse` 的 oneOf 包装（`{"task": {...}}`）。
生态里能互操作的实现目前仍以 0.3.0 为主（官方 Python SDK 1.x 才开始跟 1.0），
所以这里实现 0.3.0，并在 AgentCard 里如实声明 `protocolVersion`。

**0.3.0 的 JSON-RPC result 是裸对象**，靠 `kind` 判别：
`kind: "task" | "message"`；SSE 里另有 `status-update` / `artifact-update`。
写成 `{"task": ...}` 是 1.0 的写法，会被 0.3 客户端判为非法报文。

## 与 MCP 的分工（别混）

* MCP  = 我去用别人的**工具**（``plugins/mcp_client.py``）
* A2A  = 别人来用我的**能力**（本文件）；我反过来调别人见 ``plugins/a2a_client.py``

## 任务模型

一个 A2A Task 对应一个真实 run：经 ``RunService.create`` 落库，由 A9 编排引擎
执行（真实拆解 → 节点执行 → 产物落盘）。A2A 只做协议投影，不另起执行器。

状态映射见 ``_RUN_TO_A2A``，其中 **`waiting_hitl → input-required` 是关键**：
远端 Agent 遇到需人工裁决的节点会停下发问，客户端用同一 ``taskId`` 再发
``message/send`` 回答，任务从 input-required 回到 working。这是 A2A 规范里
唯一能表达「人在回路」的状态，也正好对得上平台既有的 HITL 闸门。

## 已知边界（诚实标注）

1. ``tasks/cancel`` 只能标记取消 + 停止跟踪。底层 DAG 是单趟执行，
   没有抢占式中断，已发出的节点会跑完（与「无回边 / 无重规划」同源）。
2. push notification 未实现（AgentCard 里 ``capabilities.pushNotifications=false``，
   相关方法返回 -32003，不假装支持）。
3. resources/prompts（那是 MCP 的概念）与 A2A 无关；A2A 只有 message/task。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Iterator

from .security import Principal
from .skills import BUILTIN_SKILLS, SkillService, render_prompt

A2A_PROTOCOL_VERSION = "0.3.0"
AGENT_VERSION = "1.1"

#: 单个 A2A 任务最长跟踪时间；超时置 failed 而不是无限挂住
TASK_TIMEOUT_SECONDS = float(os.getenv("SCILOOP_A2A_TASK_TIMEOUT", "600"))
#: 轮询 run 状态的间隔
POLL_SECONDS = float(os.getenv("SCILOOP_A2A_POLL", "0.4"))
#: 文本产物内联上限（字符），超出只给 data part 的元数据
TEXT_INLINE_LIMIT = 20_000
#: 这些后缀的产物直接内联进 text part；其余（docx/pdf/png…）只给 data part 元数据
TEXT_SUFFIXES = (".md", ".txt", ".csv", ".json", ".py", ".yaml", ".yml",
                 ".bib", ".tex", ".html", ".sql", ".log", ".tsv")

TERMINAL_STATES = frozenset({"completed", "failed", "canceled", "rejected"})
ACTIVE_STATES = frozenset({"submitted", "working", "input-required", "auth-required"})

# ---------------------------------------------------------------- JSON-RPC 错误码
E_PARSE = -32700
E_INVALID_REQUEST = -32600
E_METHOD_NOT_FOUND = -32601
E_INVALID_PARAMS = -32602
E_INTERNAL = -32603
# A2A 专有（0.3 绑定 -32001..-32007）
E_TASK_NOT_FOUND = -32001
E_TASK_NOT_CANCELABLE = -32002
E_PUSH_NOT_SUPPORTED = -32003
E_UNSUPPORTED_OPERATION = -32004
E_CONTENT_TYPE_NOT_SUPPORTED = -32005
E_INVALID_AGENT_RESPONSE = -32006

#: run.status → A2A TaskState
_RUN_TO_A2A: dict[str, str] = {
    "queued": "submitted",
    "pending": "submitted",
    "created": "submitted",
    "running": "working",
    "executing": "working",
    "waiting_hitl": "input-required",
    "waiting_human": "input-required",
    "done": "completed",
    "completed": "completed",
    "success": "completed",
    "succeeded": "completed",
    "failed": "failed",
    "error": "failed",
    "cancelled": "canceled",
    "canceled": "canceled",
    "rejected": "rejected",
}

A2A_DDL: list[str] = [
    """CREATE TABLE IF NOT EXISTS a2a_tasks (
        id INTEGER PRIMARY KEY,
        task_id TEXT NOT NULL UNIQUE,
        context_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'submitted',
        goal TEXT NOT NULL DEFAULT '',
        skill_id TEXT,
        run_id TEXT,
        status_message_json TEXT,
        history_json TEXT NOT NULL DEFAULT '[]',
        artifacts_json TEXT NOT NULL DEFAULT '[]',
        error_json TEXT,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        hitl_request_id TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_a2a_tasks_tenant ON a2a_tasks(tenant_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_a2a_tasks_run ON a2a_tasks(run_id)",
]


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _jload(raw: Any, default: Any) -> Any:
    if raw in (None, ""):
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(str(raw))
    except Exception:
        return default


def _jdump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def map_run_state(status: str) -> str:
    """run.status → A2A TaskState；未知状态返回 unknown（不当成终态）。"""
    return _RUN_TO_A2A.get(str(status or "").strip().lower(), "unknown")


class A2AError(Exception):
    """协议级错误，``dispatch`` 会转成 JSON-RPC error 对象，绝不抛出。"""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data

    def to_error(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            out["data"] = self.data
        return out


# ---------------------------------------------------------------- 报文工具
def message_text(message: dict) -> str:
    """从 message.parts 里取可用文本。

    支持 ``kind: text``（0.3 标准）与 ``kind: data`` 里的 goal/query/prompt
    字段——后者是给结构化调用方留的方便门，不改变标准语义。
    """
    parts = message.get("parts") if isinstance(message, dict) else None
    if not isinstance(parts, list):
        return ""
    texts: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        kind = str(part.get("kind") or part.get("type") or "").strip()
        if kind == "text":
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                texts.append(text.strip())
        elif kind == "data" and isinstance(part.get("data"), dict):
            data = part["data"]
            for key in ("goal", "query", "prompt", "text"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    texts.append(value.strip())
                    break
    return "\n".join(texts).strip()


def _agent_message(text: str, context_id: str, task_id: str = "") -> dict:
    msg: dict[str, Any] = {
        "kind": "message",
        "role": "agent",
        "messageId": uuid.uuid4().hex,
        "parts": [{"kind": "text", "text": text}],
        "contextId": context_id,
    }
    if task_id:
        msg["taskId"] = task_id
    return msg


def _status(state: str, text: str = "", context_id: str = "",
            task_id: str = "") -> dict:
    status: dict[str, Any] = {"state": state, "timestamp": _now()}
    if text:
        status["message"] = _agent_message(text, context_id, task_id)
    return status


#: HITL 决策词表。中文按「开头命中」判（拒绝/驳回 一定是动词开头），
#: 英文要词边界，否则 "no" 会误伤 "not sure..."、"none of these"
_REJECT_ZH = ("拒绝", "驳回", "不同意", "不批准", "取消", "暂不", "先不")
_REJECT_EN = ("reject", "deny", "no", "stop", "abort", "cancel")
_APPROVE_ZH = ("同意", "批准", "继续", "可以", "确认", "执行", "通过")
_APPROVE_EN = ("approve", "ok", "okay", "yes", "continue", "proceed")


def decide_from_text(text: str) -> str:
    """把远端 Agent 的一句回答解析成 HITL 决策。

    返回 ``"approve" | "reject" | ""``；**空串表示判不出来**。
    判不出来时不猜——由调用方回问一次，任务停在 input-required。
    HITL 是不可逆动作的门，宁可多问一句，也不能把「我再想想」当成批准放行。
    """
    low = str(text or "").strip().lower()
    if not low:
        return ""
    # 拒绝优先：明确说了「拒绝」就不能因为后面还有「同意」二字而变成批准
    for word in _REJECT_ZH:
        if low.startswith(word):
            return "reject"
    for word in _REJECT_EN:
        if low == word or re.match(rf"^{word}\b", low):
            return "reject"
    for word in _APPROVE_ZH:
        if word in low:
            return "approve"
    for word in _APPROVE_EN:
        if re.search(rf"\b{word}\b", low):
            return "approve"
    return ""


class A2AService:
    """A2A 协议服务端。构造注入 db / bus / runs，均由 app 装配时传入。"""

    def __init__(self, db: Any, bus: Any, runs: Any) -> None:
        self.db = db
        self.bus = bus
        self.runs = runs
        self._lock = threading.Lock()
        self._stops: dict[str, threading.Event] = {}
        self.ensure_schema()

    # ------------------------------------------------------------ schema
    def ensure_schema(self) -> None:
        for sql in A2A_DDL:
            try:
                self.db.execute(sql)
            except Exception:
                pass

    # ------------------------------------------------------------ AgentCard
    @staticmethod
    def _skill_card(skill: dict) -> dict:
        params = skill.get("params") or []
        examples: list[str] = []
        if params:
            first = params[0]
            sample = str(first.get("placeholder") or first.get("default") or "").strip()
            # placeholder 常写成「例：xxx」，去掉前缀当作示例句
            sample = sample.split("：", 1)[-1].split(":", 1)[-1].strip()
            if sample:
                examples.append(sample)
        return {
            "id": skill["id"],
            "name": skill["name"],
            "description": skill.get("description") or skill["name"],
            "tags": [skill.get("category") or "general"],
            "examples": examples,
            "inputModes": ["text/plain"],
            "outputModes": ["text/plain", "text/markdown"],
        }

    def agent_card(self, base_url: str = "") -> dict:
        """公开的 AgentCard（``/.well-known/agent-card.json``，无需认证）。

        声明顺序即能力优先级：先平台原生（跑完整 DAG），再内置技能模板。
        """
        base = (base_url or "").rstrip("/")
        skills: list[dict] = [{
            "id": "platform.research",
            "name": "科研任务编排",
            "description": "输入任意研究目标，由 A9 编排引擎拆解为 DAG 执行，"
                           "产出带引用的综述正文与图件",
            "tags": ["research", "orchestration"],
            "examples": ["CRISPR 脱靶检测的主要方法与争议"],
            "inputModes": ["text/plain"],
            "outputModes": ["text/plain", "text/markdown"],
        }]
        skills.extend(self._skill_card(s) for s in BUILTIN_SKILLS)
        card: dict[str, Any] = {
            "protocolVersion": A2A_PROTOCOL_VERSION,
            "name": "SciAgent",
            "description": "科研多智能体协同平台：文献检索、证据交叉验证、"
                           "带引用的综述生成与产物交付",
            "url": f"{base}/a2a" if base else "/a2a",
            "preferredTransport": "JSONRPC",
            "version": AGENT_VERSION,
            "provider": {"organization": "SciLoop", "url": base or "local"},
            "capabilities": {
                "streaming": True,
                "pushNotifications": False,
                "stateTransitionHistory": True,
                "extendedAgentCard": False,
            },
            "defaultInputModes": ["text/plain"],
            "defaultOutputModes": ["text/plain", "text/markdown"],
            "skills": skills,
            "securitySchemes": {
                "bearer": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": "平台签发的 Bearer 凭证；AgentCard 本身公开可读",
                },
            },
            "security": [{"bearer": []}],
        }
        if base:
            card["additionalInterfaces"] = [
                {"url": f"{base}/a2a", "transport": "JSONRPC"},
            ]
        return card

    # ------------------------------------------------------------ 行读写
    def _row(self, task_id: str, tenant_id: str | None = None) -> dict | None:
        try:
            if tenant_id:
                rows = self.db.query(
                    "SELECT * FROM a2a_tasks WHERE task_id=? AND tenant_id=?",
                    (task_id, tenant_id))
            else:
                rows = self.db.query("SELECT * FROM a2a_tasks WHERE task_id=?", (task_id,))
        except Exception:
            return None
        return dict(rows[0]) if rows else None

    def _task_object(self, row: dict, history_length: int | None = None) -> dict:
        history = _jload(row.get("history_json"), [])
        if isinstance(history_length, int) and history_length >= 0:
            # 0 表示「不要历史」；切片 -0 会拿到全量，必须特判
            history = [] if history_length == 0 else history[-history_length:]
        status = _jload(row.get("status_message_json"), None)
        if not isinstance(status, dict):
            status = _status(str(row.get("state") or "unknown"),
                             context_id=str(row.get("context_id") or ""),
                             task_id=str(row.get("task_id") or ""))
        else:
            status = dict(status)
            status["state"] = str(row.get("state") or status.get("state") or "unknown")
        task: dict[str, Any] = {
            "kind": "task",
            "id": row["task_id"],
            "contextId": row["context_id"],
            "status": status,
            "history": history,
            "artifacts": _jload(row.get("artifacts_json"), []),
            "metadata": {
                "runId": row.get("run_id") or "",
                "skillId": row.get("skill_id") or "",
                "goal": row.get("goal") or "",
            },
        }
        error = _jload(row.get("error_json"), None)
        if isinstance(error, dict) and error:
            task["metadata"]["error"] = error
        return task

    def _history_append(self, task_id: str, message: dict) -> None:
        row = self._row(task_id)
        if row is None:
            return
        history = _jload(row.get("history_json"), [])
        if not isinstance(history, list):
            history = []
        history.append(message)
        # 历史有界：远端长会话不至于把一行撑爆
        if len(history) > 100:
            history = history[-100:]
        try:
            self.db.execute(
                "UPDATE a2a_tasks SET history_json=?, updated_at=? WHERE task_id=?",
                (_jdump(history), _now(), task_id))
        except Exception:
            pass

    def _update(self, task_id: str, **fields: Any) -> None:
        """更新任务字段；已进终态的行不再改（避免竞态把 settled 任务复活）。"""
        if not fields:
            return
        allowed = {"state", "run_id", "skill_id", "goal", "status_message_json",
                   "artifacts_json", "error_json", "cancel_requested", "hitl_request_id"}
        cols = [k for k in fields if k in allowed]
        if not cols:
            return
        sets = ", ".join(f"{k}=?" for k in cols)
        params: list[Any] = [fields[k] for k in cols]
        params.extend([_now(), task_id])
        try:
            self.db.execute(
                f"UPDATE a2a_tasks SET {sets}, updated_at=? WHERE task_id=? "
                f"AND state NOT IN ('completed','failed','canceled','rejected')",  # nosec - 列名白名单
                tuple(params))
        except Exception:
            pass

    def _set_status_message(self, task_id: str, state: str, text: str) -> None:
        row = self._row(task_id)
        if row is None:
            return
        status = _status(state, text, str(row.get("context_id") or ""), task_id)
        self._update(task_id, state=state, status_message_json=_jdump(status))

    # ------------------------------------------------------------ JSON-RPC
    def dispatch(self, principal: Principal, payload: Any) -> dict:
        """处理一次 JSON-RPC 调用，永远返回合法响应对象（不抛异常）。"""
        rid = payload.get("id") if isinstance(payload, dict) else None
        try:
            if not isinstance(payload, dict):
                raise A2AError(E_INVALID_REQUEST, "请求必须是 JSON 对象")
            if str(payload.get("jsonrpc") or "") != "2.0":
                raise A2AError(E_INVALID_REQUEST, "jsonrpc 字段必须是 2.0")
            method = str(payload.get("method") or "").strip()
            if not method:
                raise A2AError(E_INVALID_REQUEST, "缺少 method")
            params = payload.get("params")
            if params is None:
                params = {}
            if not isinstance(params, dict):
                raise A2AError(E_INVALID_PARAMS, "params 必须是对象")
            result = self._call(principal, method, params)
            return {"jsonrpc": "2.0", "id": rid, "result": result}
        except A2AError as exc:
            return {"jsonrpc": "2.0", "id": rid, "error": exc.to_error()}
        except Exception as exc:  # 不把堆栈/内部细节泄给外部 Agent
            return {"jsonrpc": "2.0", "id": rid,
                    "error": {"code": E_INTERNAL, "message": "内部错误",
                              "data": {"type": type(exc).__name__}}}

    def _call(self, principal: Principal, method: str, params: dict) -> dict:
        if method == "message/send":
            return self._message_send(principal, params)
        if method == "tasks/get":
            return self._tasks_get(principal, params)
        if method == "tasks/cancel":
            return self._tasks_cancel(principal, params)
        if method in ("message/stream", "tasks/resubscribe"):
            raise A2AError(E_UNSUPPORTED_OPERATION,
                           f"{method} 是流式方法，请走 SSE 通道（同一 /a2a 端点）")
        if method.startswith("tasks/pushNotificationConfig/"):
            raise A2AError(E_PUSH_NOT_SUPPORTED,
                           "本 Agent 未启用 push notification（capabilities.pushNotifications=false）")
        raise A2AError(E_METHOD_NOT_FOUND, f"未知方法：{method}",
                       {"supported": ["message/send", "message/stream", "tasks/get",
                                      "tasks/cancel", "tasks/resubscribe"]})

    # ------------------------------------------------------------ message/send
    def _message_send(self, principal: Principal, params: dict) -> dict:
        message = params.get("message")
        if not isinstance(message, dict):
            raise A2AError(E_INVALID_PARAMS, "params.message 必须是对象")
        parts = message.get("parts")
        if not isinstance(parts, list) or not parts:
            raise A2AError(E_INVALID_PARAMS, "message.parts 不能为空")
        text = message_text(message)
        message.setdefault("kind", "message")
        message.setdefault("messageId", uuid.uuid4().hex)
        message.setdefault("role", "user")

        task_id = str(message.get("taskId") or "").strip()
        if task_id:
            task = self._continue_task(principal, task_id, text)
            return task

        meta = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
        has_skill = bool(str(meta.get("skillId") or meta.get("skill_id") or "").strip())
        if not text and not has_skill:
            raise A2AError(E_CONTENT_TYPE_NOT_SUPPORTED,
                           "message.parts 里没有可用文本；本 Agent 只接受 text/plain"
                           "（文件请先经平台文件接口上传后在 goal 里引用，"
                           "或改用 metadata.skillId + metadata.skillParams 调技能）")
        context_id = str(message.get("contextId") or "").strip() or f"ctx_{uuid.uuid4().hex[:20]}"
        return self._start_task(principal, text, message, context_id)

    def _resolve_goal(self, principal: Principal, text: str,
                      message: dict) -> tuple[str, dict, str]:
        """按 message.metadata.skillId 决定：走技能模板渲染，还是直接当研究目标。"""
        meta = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
        skill_id = str(meta.get("skillId") or meta.get("skill_id") or "").strip()
        if not skill_id:
            return text, {"a2a": {"skill": "platform.research"}}, ""
        skill = SkillService(self.db).get(principal.tenant_id, skill_id)
        if skill is None:
            raise A2AError(E_INVALID_PARAMS, f"未知 skillId：{skill_id}",
                           {"hint": "先 GET /.well-known/agent-card.json 取 skills[].id"})
        raw_params = meta.get("skillParams") or meta.get("skill_params") or {}
        if not isinstance(raw_params, dict):
            raise A2AError(E_INVALID_PARAMS, "metadata.skillParams 必须是对象")
        prompt, missing = render_prompt(skill, {k: str(v) for k, v in raw_params.items()})
        if missing and text.strip():
            # 跨 Agent 的天然信息差：远端只知道「目标」，不知道我们的参数名。
            # 缺参时用目标文本兜底填第一个缺失的必填参数，而不是直接拒绝——
            # 只填一个，避免把同一段话塞进所有参数。
            filled = {k: str(v) for k, v in raw_params.items()}
            first = next((p["name"] for p in skill["params"] if p["name"] in missing), "")
            if first:
                filled[first] = text.strip()
                prompt, missing = render_prompt(skill, filled)
                if not missing:
                    raw_params = filled
        if missing:
            labels = [str((p.get("label") or p.get("name"))) for p in skill["params"]
                      if p.get("name") in missing]
            raise A2AError(E_INVALID_PARAMS,
                           f"技能「{skill['name']}」缺少必填参数：{'、'.join(labels) or missing}",
                           {"skillId": skill_id, "missing": missing})
        brief = {"category": skill["category"], "skill_id": skill["id"]}
        if raw_params:
            brief["skill_params"] = {k: str(v) for k, v in raw_params.items()}
        brief["a2a"] = {"skill": skill["id"]}
        return prompt, brief, skill["id"]

    def _start_task(self, principal: Principal, text: str,
                    message: dict, context_id: str) -> dict:
        goal, brief, skill_id = self._resolve_goal(principal, text, message)
        tenant_id = principal.tenant_id
        task_id = f"task_{uuid.uuid4().hex[:20]}"
        ts = _now()
        history = [message]
        status = _status("submitted", "已受理，正在创建运行", context_id, task_id)
        with self._lock:
            self.db.execute(
                "INSERT INTO a2a_tasks (task_id, context_id, tenant_id, user_id, state, goal, "
                "skill_id, status_message_json, history_json, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, context_id, tenant_id, principal.user_id, "submitted", goal,
                 skill_id or None, _jdump(status), _jdump(history), ts, ts))
            stop = threading.Event()
            self._stops[task_id] = stop
            worker = threading.Thread(
                target=self._run_task,
                args=(task_id, Principal(tenant_id, principal.user_id, principal.roles),
                      goal, brief, stop),
                name=f"a2a-{task_id}", daemon=True)
            worker.start()
        row = self._row(task_id, tenant_id)
        return self._task_object(row) if row else {
            "kind": "task", "id": task_id, "contextId": context_id,
            "status": status, "history": history, "artifacts": [], "metadata": {}}

    def _continue_task(self, principal: Principal, task_id: str, text: str) -> dict:
        """同一 taskId 的后续消息：input-required 时当 HITL 裁决，否则只记历史。"""
        row = self._row(task_id, principal.tenant_id)
        if row is None:
            raise A2AError(E_TASK_NOT_FOUND, f"任务不存在：{task_id}")
        state = str(row.get("state") or "")
        if state in TERMINAL_STATES:
            raise A2AError(E_UNSUPPORTED_OPERATION,
                           f"任务已结束（{state}），不能继续追加消息",
                           {"taskId": task_id, "state": state})
        msg = {"kind": "message", "role": "user", "messageId": uuid.uuid4().hex,
               "parts": [{"kind": "text", "text": text or "(空回复)"}],
               "contextId": row.get("context_id"), "taskId": task_id}
        self._history_append(task_id, msg)

        if state == "input-required":
            request_id = str(row.get("hitl_request_id") or "")
            decision = decide_from_text(text)
            if not decision:
                # 判不出来就回问，任务保持 input-required（fail-closed）
                self._history_append(task_id, _agent_message(
                    "无法从这条回复判定意图。请明确回复 approve（继续）或 reject（驳回）。",
                    str(row.get("context_id") or ""), task_id))
                return self._task_object(
                    self._row(task_id, principal.tenant_id) or row)
            if request_id:
                try:
                    self.runs.approve(
                        principal, str(row.get("run_id") or ""), decision, request_id,
                        reason=str(text or "")[:200])
                except Exception as exc:
                    raise A2AError(E_UNSUPPORTED_OPERATION,
                                   f"HITL 裁决提交失败：{type(exc).__name__}") from exc
            self._set_status_message(
                task_id, "working",
                f"已收到裁决（{decision}），继续执行" if request_id else "已收到回复，继续执行")
            row = self._row(task_id, principal.tenant_id) or row
        return self._task_object(row)

    # ------------------------------------------------------------ tasks/*
    def _tasks_get(self, principal: Principal, params: dict) -> dict:
        task_id = str(params.get("id") or params.get("taskId") or "").strip()
        if not task_id:
            raise A2AError(E_INVALID_PARAMS, "缺少 id")
        row = self._row(task_id, principal.tenant_id)
        if row is None:
            raise A2AError(E_TASK_NOT_FOUND, f"任务不存在：{task_id}")
        try:
            raw_len = params.get("historyLength")
            history_length = None if raw_len is None else int(raw_len)
        except (TypeError, ValueError):
            raise A2AError(E_INVALID_PARAMS, "historyLength 必须是整数") from None
        return self._task_object(row, history_length)

    def _tasks_cancel(self, principal: Principal, params: dict) -> dict:
        task_id = str(params.get("id") or params.get("taskId") or "").strip()
        if not task_id:
            raise A2AError(E_INVALID_PARAMS, "缺少 id")
        row = self._row(task_id, principal.tenant_id)
        if row is None:
            raise A2AError(E_TASK_NOT_FOUND, f"任务不存在：{task_id}")
        if str(row.get("state") or "") in TERMINAL_STATES:
            raise A2AError(E_TASK_NOT_CANCELABLE,
                           f"任务已处于终态 {row.get('state')}，无法取消",
                           {"taskId": task_id, "state": row.get("state")})
        stop = self._stops.get(task_id)
        if stop is not None:
            stop.set()
        run_id = str(row.get("run_id") or "")
        if run_id:
            # 与 /v1/runs/{id}/cancel 共用同一个真相源（runs.status='cancelled'）。
            # A9/Demo 执行线程会在**节点边界**自查后停止后续任务；HITL 等待循环
            # 也会被唤醒。这里不再只是「标记」，而是真正让 DAG 停下来。
            try:
                self.db.execute(
                    "UPDATE runs SET status='cancelled', updated_at=? "
                    "WHERE run_uid=? AND tenant_id=? AND status IN ('queued','running','waiting_hitl')",
                    (_now(), run_id, principal.tenant_id))
            except Exception:
                pass
            # 事件类型表是冻结契约：零新增类型，复用 run.finished（status=cancelled）
            # 让 SSE 立即收尾。以前写的是 "run.cancelled"，validate_event 会直接
            # 抛错并被下面的 except 吞掉——那帧事件其实从未落库。
            try:
                self.bus.append(run_id, "run.finished", "a2a", {
                    "status": "cancelled", "detail": "cancelled",
                    "source": "a2a", "taskId": task_id,
                    "note": "由 A2A tasks/cancel 请求取消，执行器将在节点边界停止",
                }, tenant_id=principal.tenant_id,
                   event_key=f"a2a:{task_id}:cancel")
            except Exception:
                pass
        self._set_status_message(task_id, "canceled", "已按请求取消（底层节点可能仍在收尾）")
        with self._lock:
            self._stops.pop(task_id, None)
        row = self._row(task_id, principal.tenant_id) or row
        return self._task_object(row)

    # ------------------------------------------------------------ 执行线程
    def _run_task(self, task_id: str, principal: Principal, goal: str,
                  brief: dict, stop: threading.Event) -> None:
        """创建 run 并跟踪到终态；所有异常都落到任务状态里，不抛到线程外。"""
        run_id = ""
        last_state = ""
        try:
            resp = self.runs.create(principal, goal, brief, None, None, 0, None)
            run_id = str(resp.get("run_id") or "")
            self._update(task_id, run_id=run_id, state="working")
            self._set_status_message(task_id, "working", "已创建运行，DAG 编排执行中")
            last_state = "working"
            deadline = time.time() + TASK_TIMEOUT_SECONDS

            while not stop.is_set():
                if time.time() > deadline:
                    self._update(task_id, state="failed",
                                 error_json=_jdump({"reason": "timeout",
                                                    "seconds": TASK_TIMEOUT_SECONDS}),
                                 status_message_json=_jdump(_status(
                                     "failed",
                                     f"超过 {int(TASK_TIMEOUT_SECONDS)}s 未完成，已停止跟踪",
                                     self._ctx(task_id), task_id)))
                    return
                status = self._run_status(run_id)
                state = map_run_state(status)
                if state == "input-required":
                    request_id = self._latest_pending_hitl(run_id)
                    if state != last_state or request_id:
                        question = self._hitl_question(run_id, request_id)
                        self._update(task_id, state="input-required",
                                     hitl_request_id=request_id or None,
                                     status_message_json=_jdump(_status(
                                         "input-required", question,
                                         self._ctx(task_id), task_id)))
                        last_state = "input-required"
                elif state in TERMINAL_STATES:
                    artifacts = self._collect_artifacts(run_id)
                    note = {"completed": "执行完成", "failed": "执行失败",
                            "canceled": "已取消", "rejected": "已被拒绝"}.get(state, state)
                    self._update(
                        task_id, state=state, artifacts_json=_jdump(artifacts),
                        status_message_json=_jdump(_status(
                            state, f"{note}；产物 {len(artifacts)} 个",
                            self._ctx(task_id), task_id)),
                        error_json=_jdump({"reason": status}) if state == "failed" else None)
                    return
                elif state != last_state:
                    self._update(task_id, state=state)
                    last_state = state
                time.sleep(POLL_SECONDS)

            # 线程被 cancel 唤醒
            self._update(task_id, state="canceled",
                         status_message_json=_jdump(_status(
                             "canceled", "已取消", self._ctx(task_id), task_id)))
        except Exception as exc:
            # 把 ApiError 的可读 message 带出去（如「租户小时配额已用尽」），
            # 远端 Agent 才知道是可重试/该换租户，而不是笼统的「内部错误」
            readable = str(getattr(exc, "message", "") or "")
            detail = readable or f"执行异常：{type(exc).__name__}"
            self._update(task_id, state="failed",
                         error_json=_jdump({"type": type(exc).__name__,
                                            "code": str(getattr(exc, "code", "") or ""),
                                            "message": detail[:300]}),
                         status_message_json=_jdump(_status(
                             "failed", detail[:200], self._ctx(task_id), task_id)))
        finally:
            with self._lock:
                self._stops.pop(task_id, None)

    def _ctx(self, task_id: str) -> str:
        row = self._row(task_id)
        return str(row.get("context_id") or "") if row else ""

    def _run_status(self, run_id: str) -> str:
        try:
            rows = self.db.query("SELECT status FROM runs WHERE run_uid=?", (run_id,))
        except Exception:
            return "failed"
        return str(rows[0]["status"] or "") if rows else "failed"

    def _latest_pending_hitl(self, run_id: str) -> str:
        """从未决的 hitl.request 事件里取 request_id（决定后才写 hitl_requests 表）。"""
        try:
            rows = self.db.query(
                "SELECT payload_json FROM run_events WHERE run_id=? AND type='hitl.request' "
                "ORDER BY event_id DESC LIMIT 8", (run_id,))
        except Exception:
            return ""
        for r in rows or []:
            payload = _jload(r["payload_json"], {})
            if not isinstance(payload, dict):
                continue
            if str(payload.get("status") or "") != "pending":
                continue
            rid = str(payload.get("request_id") or "")
            if rid:
                return rid
        return ""

    def _hitl_question(self, run_id: str, request_id: str) -> str:
        question = ""
        try:
            rows = self.db.query(
                "SELECT payload_json FROM run_events WHERE run_id=? AND type='hitl.request' "
                "ORDER BY event_id DESC LIMIT 8", (run_id,))
            for r in rows or []:
                payload = _jload(r["payload_json"], {})
                if str(payload.get("request_id") or "") == request_id:
                    question = str(payload.get("reason") or "")
                    break
        except Exception:
            pass
        base = "需要人工裁决才能继续。"
        if question:
            base += f"原因：{question}。"
        return base + "请回复 approve（继续）或 reject（驳回）。"

    def _collect_artifacts(self, run_id: str) -> list[dict]:
        """run 产物 → A2A Artifact。文本内联进 text part，二进制只给 data part 元数据。"""
        try:
            rows = self.db.query(
                "SELECT name, path, size_bytes, sha256 FROM artifacts WHERE run_id=? ORDER BY id",
                (run_id,))
        except Exception:
            return []
        out: list[dict] = []
        for r in rows or []:
            name = str(r["name"] or "")
            path = str(r["path"] or "")
            size = int(r.get("size_bytes") or 0)
            parts: list[dict] = []
            text = ""
            if name.lower().endswith(TEXT_SUFFIXES):
                try:
                    with open(path, "r", encoding="utf-8", errors="replace") as fh:
                        text = fh.read(TEXT_INLINE_LIMIT + 1)
                except Exception:
                    text = ""
            if text:
                if len(text) > TEXT_INLINE_LIMIT:
                    text = text[:TEXT_INLINE_LIMIT] + "\n\n…（已截断，完整内容见产物路径）"
                parts.append({"kind": "text", "text": text})
            else:
                parts.append({"kind": "data", "data": {
                    "name": name, "sizeBytes": size,
                    "sha256": str(r.get("sha256") or ""),
                    "note": "二进制产物，请通过平台产物接口下载",
                }})
            out.append({
                "artifactId": name,
                "name": name,
                "parts": parts,
                "metadata": {"sizeBytes": size, "sha256": str(r.get("sha256") or "")},
            })
        return out

    # ------------------------------------------------------------ 流式
    def iter_task_updates(self, principal: Principal, method: str, params: dict,
                          stop: threading.Event | None = None) -> Iterator[dict]:
        """产出 A2A StreamResponse（裸 result，不含 JSON-RPC envelope）。

        ``message/stream`` 会先建任务再流；``tasks/resubscribe`` 只订阅已有任务。
        """
        stopper = stop or threading.Event()
        if method == "message/stream":
            message = params.get("message")
            if not isinstance(message, dict):
                raise A2AError(E_INVALID_PARAMS, "params.message 必须是对象")
            task = self._message_send(principal, params)
            task_id = str(task.get("id") or "")
        else:
            task_id = str(params.get("id") or params.get("taskId") or "").strip()
            if not task_id:
                raise A2AError(E_INVALID_PARAMS, "缺少 id")
            row = self._row(task_id, principal.tenant_id)
            if row is None:
                raise A2AError(E_TASK_NOT_FOUND, f"任务不存在：{task_id}")
            task = self._task_object(row)

        row = self._row(task_id, principal.tenant_id) or {}
        context_id = str(row.get("context_id") or task.get("contextId") or "")
        yield task                                    # 首帧：Task 快照
        last_state = str((task.get("status") or {}).get("state") or "")
        seen = len(task.get("artifacts") or [])
        final_sent = False

        while not stopper.is_set():
            row = self._row(task_id, principal.tenant_id)
            if row is None:
                return
            state = str(row.get("state") or "unknown")
            artifacts = _jload(row.get("artifacts_json"), [])
            terminal = state in TERMINAL_STATES

            # 顺序很重要：中间状态 → 产物 → 终态帧。终态帧必须最后发，
            # 否则客户端收到 final=true 就断开，会漏掉紧随其后的 artifact-update。
            if state != last_state and not terminal:
                status = _jload(row.get("status_message_json"), None)
                if not isinstance(status, dict):
                    status = _status(state, "", context_id, task_id)
                yield {
                    "kind": "status-update",
                    "taskId": task_id,
                    "contextId": context_id,
                    "status": status,
                    "final": False,
                }
                last_state = state
            if isinstance(artifacts, list) and len(artifacts) > seen:
                for art in artifacts[seen:]:
                    yield {
                        "kind": "artifact-update",
                        "taskId": task_id,
                        "contextId": context_id,
                        "artifact": art,
                        "append": False,
                        "lastChunk": True,
                    }
                seen = len(artifacts)
            if terminal and not final_sent:
                status = _jload(row.get("status_message_json"), None)
                if not isinstance(status, dict):
                    status = _status(state, "", context_id, task_id)
                yield {
                    "kind": "status-update",
                    "taskId": task_id,
                    "contextId": context_id,
                    "status": status,
                    "final": True,
                }
                last_state = state
                final_sent = True
            if final_sent:
                return
            time.sleep(POLL_SECONDS)


__all__ = [
    "A2AService", "A2AError", "A2A_DDL", "A2A_PROTOCOL_VERSION", "AGENT_VERSION",
    "map_run_state", "message_text", "decide_from_text",
    "E_TASK_NOT_FOUND", "E_TASK_NOT_CANCELABLE", "E_PUSH_NOT_SUPPORTED",
    "TERMINAL_STATES",
]
