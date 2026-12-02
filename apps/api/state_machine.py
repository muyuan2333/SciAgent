"""任务状态机（契约 §3）：pending→ready→running→(blocked|done|failed|cancelled)。

只允许显式列出的迁移；非法迁移抛 StateTransitionError -> HTTP 409 CONFLICT。
"""
from __future__ import annotations

from typing import Iterable

PENDING = "pending"
READY = "ready"
RUNNING = "running"
BLOCKED = "blocked"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"

TERMINAL = frozenset({DONE, FAILED, CANCELLED})
ALL_STATES = (PENDING, READY, RUNNING, BLOCKED, DONE, FAILED, CANCELLED)

# from_state -> 允许的 to_state
TRANSITIONS: dict[str, frozenset[str]] = {
    PENDING: frozenset({READY, CANCELLED}),
    READY: frozenset({RUNNING, BLOCKED, CANCELLED}),
    RUNNING: frozenset({DONE, FAILED, BLOCKED, READY, CANCELLED}),  # READY = 租约失效回收
    BLOCKED: frozenset({READY, CANCELLED}),
    DONE: frozenset(),
    FAILED: frozenset({READY, CANCELLED}),  # 重试 / 死信重放
    CANCELLED: frozenset({READY}),  # 人工重放
}

JOB_STATES = ("queued", "running", "succeeded", "failed", "cancelled")
JOB_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"running", "cancelled"}),
    "running": frozenset({"succeeded", "failed", "cancelled"}),
    "succeeded": frozenset(),
    "failed": frozenset({"queued", "cancelled"}),
    "cancelled": frozenset({"queued"}),
}


class StateTransitionError(ValueError):
    def __init__(self, from_state: str, to_state: str, kind: str = "task"):
        super().__init__(f"illegal {kind} transition: {from_state} -> {to_state}")
        self.from_state = from_state
        self.to_state = to_state


def can_transition(from_state: str, to_state: str, kind: str = "task") -> bool:
    table = TRANSITIONS if kind == "task" else JOB_TRANSITIONS
    return to_state in table.get(from_state, frozenset())


def assert_transition(from_state: str, to_state: str, kind: str = "task") -> None:
    if not can_transition(from_state, to_state, kind):
        raise StateTransitionError(from_state, to_state, kind)


def validate_dag(tasks: Iterable[dict]) -> list[str]:
    """批量创建 DAG：校验 client_ref 唯一、依赖存在、无环。返回拓扑序（client_ref 列表）。

    tasks: [{client_ref, depends_on:[client_ref,...], ...}]
    """
    items = list(tasks)
    refs = [t["client_ref"] for t in items]
    if len(set(refs)) != len(refs):
        raise ValueError("duplicate client_ref in batch")
    ref_set = set(refs)
    deps: dict[str, list[str]] = {t["client_ref"]: list(t.get("depends_on") or []) for t in items}
    for ref, ds in deps.items():
        for d in ds:
            if d not in ref_set:
                raise ValueError(f"unknown dependency {d!r} referenced by {ref!r}")
            if d == ref:
                raise ValueError(f"self-dependency on {ref!r}")

    # Kahn 拓扑排序；剩余节点即成环
    indeg = {r: 0 for r in refs}
    adj: dict[str, list[str]] = {r: [] for r in refs}
    for ref, ds in deps.items():
        for d in ds:
            adj[d].append(ref)
            indeg[ref] += 1
    queue = [r for r in refs if indeg[r] == 0]
    order: list[str] = []
    while queue:
        node = queue.pop(0)
        order.append(node)
        for nxt in adj[node]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                queue.append(nxt)
    if len(order) != len(refs):
        raise ValueError("dependency cycle detected in batch")
    return order
