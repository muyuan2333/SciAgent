"""A9 任务分发契约 ↔ A3 任务服务的双向映射适配器。

背景
----
真实 A9（任务分发与编排引擎，共享根 `docs/contracts/dispatch.md` +
`agent/orchestrator/models.py`）在 README §6 把「Task schema 与 HTTP API 对接」
列为「待 A3 落地」。A3 不改动 A9 的任何代码，只在本模块做字段/状态映射。

两套模型的差异（详见 `docs/contracts/api.md` §11.3）：
- A9 Task 是「编排域」模型：task_id(12hex) / kind / status(10 态) /
  root_id / rq / budget / artifacts / trace / blocked_reason(必填) / assignee
- A3 tasks 表是「持久化域」模型：task_uid / type / state(7 态) /
  version / lease_token / lease_until / attempt / worker_id

两套租约并存、互不替代：
- A9 `LeaseManager`：资源级互斥（doc_id/claim_id/block_id/kb_entry_id）
- A3 `TaskService`：任务级领取互斥（claim + 乐观锁 version + lease_token）
A3 不在 /v1/tasks 里重复实现资源锁。

本模块纯标准库，不 import A9 的 pydantic 模型（避免跨任务目录依赖），
对 A9 Task 用鸭子类型：接受 dict 或具有同名属性的对象。
"""
from __future__ import annotations

import json
from typing import Any

# ---- 状态映射（A9 dispatch.md §1.3 / models.py TaskStatus） ----
# A9: pending ready dispatched running completed failed blocked cancelled arbitration
# A3: pending ready running done failed blocked cancelled
A9_TO_A3_STATE: dict[str, str] = {
    "pending": "pending",
    "ready": "ready",
    "dispatched": "ready",       # 已派发待领取 → A3 的可领取态
    "running": "running",
    "completed": "done",
    "failed": "failed",
    "blocked": "blocked",
    "cancelled": "cancelled",
    "arbitration": "blocked",    # 冲突仲裁中 → 阻塞并写 blocked_reason
}

A3_TO_A9_STATUS: dict[str, str] = {
    "pending": "pending",
    "ready": "dispatched",       # A3 待领取 → A9 已派发
    "running": "running",
    "done": "completed",
    "failed": "failed",
    "blocked": "blocked",
    "cancelled": "cancelled",
}

# A9 TaskKind（11 种）与 A3 tasks.type 同名，仅登记用于校验，不做转换
A9_TASK_KINDS: frozenset[str] = frozenset({
    "search", "read", "memory", "verify", "compute", "write",
    "cite", "extend", "plan", "review", "arbitrate",
})

# A9 dispatch.md §2.3：blocked 原因必须具体，禁止空话
VAGUE_BLOCKED_REASONS: frozenset[str] = frozenset({
    "无法分配", "unassignable", "unknown", "unknown reason", "n/a", "none", "",
})


class DispatchAdapterError(ValueError):
    """映射失败：字段/状态/blocked_reason 不合法。"""


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _json(value: Any, default: Any) -> str:
    if value is None:
        value = default
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def validate_blocked_reason(reason: str | None) -> str:
    """A9 §2.3：blocked 必须有具体原因，禁止「无法分配」这类空话。"""
    r = (reason or "").strip()
    if not r or r.lower() in VAGUE_BLOCKED_REASONS or r in VAGUE_BLOCKED_REASONS:
        raise DispatchAdapterError(
            "blocked_reason 必须给出具体原因（缺哪种能力/哪个依赖/配额不足/租约占用），"
            "禁止「无法分配」等空话（A9 dispatch.md §2.3）")
    return r


def from_a9(task: Any, tenant_id: str, run_id: str | None = None) -> dict:
    """A9 Task → A3 tasks 表的列字典（可直接喂给 INSERT / UPSERT）。

    未知 status 显式报错，不静默降级 —— 防止编排状态被悄悄吞掉。
    """
    raw_status = _get(task, "status", "pending")
    # ★ 必须是枚举的 .value：TaskStatus 继承 (str, Enum)，直接 str() 会得到
    #   "TaskStatus.READY" 而不是 "ready"（原实现因此对真实 A9 Task 全部报未知状态）。
    status = getattr(raw_status, "value", None) or str(raw_status)
    if status not in A9_TO_A3_STATE:
        raise DispatchAdapterError(f"未知 A9 status: {status}")

    kind = _get(task, "kind", None)
    kind_val = getattr(kind, "value", kind) if kind is not None else None
    if kind_val is not None and str(kind_val) not in A9_TASK_KINDS:
        raise DispatchAdapterError(f"未知 A9 TaskKind: {kind_val}")

    state = A9_TO_A3_STATE[status]
    reason = ""
    if state == "blocked":
        reason = validate_blocked_reason(_get(task, "blocked_reason", ""))

    depends = _get(task, "depends_on", []) or []
    budget = _get(task, "budget", None)
    if budget is not None and not isinstance(budget, (str, dict)):
        budget = {
            "max_tokens": getattr(budget, "max_tokens", None),
            "max_time_ms": getattr(budget, "max_time_ms", None),
            "max_cost": getattr(budget, "max_cost", None),
            "max_attempts": getattr(budget, "max_attempts", None),
        }

    return {
        "task_uid": str(_get(task, "task_id")),
        "tenant_id": tenant_id,
        "run_id": run_id or None,
        "type": str(kind_val or ""),
        "payload_json": _json(_get(task, "inputs", {}), {}),
        "depends_on_json": _json(list(depends), []),
        "state": state,
        "version": 1,
        "attempt": int(_get(task, "attempt", 0) or 0),
        "max_attempts": 3,
        "priority": int(_get(task, "priority", 5) or 5),
        "worker_id": str(_get(task, "assignee", "") or ""),
        "result_json": None,
        "error_json": None,
        "root_id": str(_get(task, "root_id", "") or ""),
        "parent_id": str(_get(task, "parent_id", "") or ""),
        "rq": str(_get(task, "rq", "") or ""),
        "title": str(_get(task, "title", "") or ""),
        "description": str(_get(task, "description", "") or ""),
        "assignee": str(_get(task, "assignee", "") or ""),
        "budget_json": _json(budget, {}),
        "artifacts_json": _json(list(_get(task, "artifacts", []) or []), []),
        "trace_json": _json(list(_get(task, "trace", []) or []), []),
        "blocked_reason": reason,
    }


def to_a9(row: Any) -> dict:
    """A3 tasks 表行 → A9 Task 形状的字典（供 DecisionRecord / 前端展示）。"""
    state = str(_get(row, "state", "pending") or "pending")
    if state not in A3_TO_A9_STATUS:
        raise DispatchAdapterError(f"未知 A3 state: {state}")
    status = A3_TO_A9_STATUS[state]
    return {
        "task_id": str(_get(row, "task_uid")),
        "root_id": _get(row, "root_id", "") or "",
        "parent_id": _get(row, "parent_id", "") or "",
        "rq": _get(row, "rq", "") or "",
        "kind": _get(row, "type", "") or "",
        "title": _get(row, "title", "") or "",
        "description": _get(row, "description", "") or "",
        "inputs": _parse(_get(row, "payload_json"), {}),
        "depends_on": _parse(_get(row, "depends_on_json"), []),
        "status": status,
        "assignee": _get(row, "assignee", None) or _get(row, "worker_id", "") or "",
        "priority": int(_get(row, "priority", 5) or 5),
        "budget": _parse(_get(row, "budget_json"), {}),
        "attempt": int(_get(row, "attempt", 0) or 0),
        "artifacts": _parse(_get(row, "artifacts_json"), []),
        "trace": _parse(_get(row, "trace_json"), []),
        "blocked_reason": _get(row, "blocked_reason", "") or "",
    }


def _parse(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


if __name__ == "__main__":
    # 内置自测：python apps/api/services/dispatch_adapter.py
    from dataclasses import dataclass, field

    @dataclass
    class FakeA9Task:
        task_id: str = "a1b2c3d4e5f6"
        root_id: str = "a1b2c3d4e5f6"
        rq: str = "RQ-06"
        kind: str = "search"
        title: str = "检索钙钛矿稳定性"
        description: str = "D1 搜"
        inputs: dict = field(default_factory=lambda: {"query": "perovskite"})
        depends_on: list = field(default_factory=list)
        status: str = "dispatched"
        assignee: str = "data-context"
        priority: int = 7
        budget: dict = field(default_factory=lambda: {"max_tokens": 50000})
        attempt: int = 0
        artifacts: list = field(default_factory=list)
        trace: list = field(default_factory=list)
        blocked_reason: str = ""
        parent_id: str = ""

    row = from_a9(FakeA9Task(), tenant_id="t1", run_id="run_1")
    assert row["task_uid"] == "a1b2c3d4e5f6"
    assert row["state"] == "ready", row["state"]
    assert row["type"] == "search"
    assert row["rq"] == "RQ-06"
    assert row["priority"] == 7
    assert json.loads(row["payload_json"])["query"] == "perovskite"
    back = to_a9(row)
    assert back["status"] == "dispatched" and back["kind"] == "search"
    assert back["task_id"] == row["task_uid"]

    # 状态全集
    for a9, a3 in A9_TO_A3_STATE.items():
        t = FakeA9Task(status=a9)
        if a3 == "blocked":
            t.blocked_reason = "依赖未完成：dep1, dep2"
        assert from_a9(t, "t1")["state"] == a3, (a9, a3)

    # blocked_reason 强制
    try:
        validate_blocked_reason("无法分配")
        raise AssertionError("should reject vague reason")
    except DispatchAdapterError:
        pass
    try:
        from_a9(FakeA9Task(status="blocked"), "t1")
        raise AssertionError("should reject empty reason")
    except DispatchAdapterError:
        pass

    # 未知状态 / 未知 kind 显式报错
    for bad in (FakeA9Task(status="mystery"), FakeA9Task(kind="mystery")):
        try:
            from_a9(bad, "t1")
            raise AssertionError("should reject unknown")
        except DispatchAdapterError:
            pass

    print("dispatch_adapter self-test: ALL PASS (9 A9 states, roundtrip, blocked_reason, negative cases)")
