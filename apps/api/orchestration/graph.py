"""DAG 图执行器：把 A9 的 Task DAG 真正跑起来并逐节点产事件。

这是源工作区缺失的那一层（`agent.graph` / `agent.nodes` 在 A9 目录并不存在）。
本实现遵循 A9 的 `Task` / `TaskStatus` 契约，并复用仓库既有的 v1 + v1.1 事件类型。

执行语义（每一条都有对应测试）：
1. **依赖优先**：只执行 `depends_on` 已全部完成的节点；拓扑序 + 环检测。
2. **实派发**：每个任务交给 A9 `Dispatcher` 打分选角色，`DecisionRecord` 里的
   `selection_reason` 直接进事件，用户能看到「为什么派给它」。
3. **失败降级**：节点抛错先按 L0 重试，仍失败则标记 failed，并把**具体原因**
   写进下游任务的 blocked_reason（A9 dispatch.md §2.3 禁止「无法分配」类空话）。
4. **HITL 闸门**：高成本节点（compute）执行前必须拿到人工裁决；拒绝则整条 DAG 终止。
5. **不伪造**：节点返回 `skipped=True` 时如实标记，不写结论。

节点级回边（replan）支持：``external_done`` 里的 task_id 是上一轮已完成、本轮**复用**
的节点。它们不进执行队列，但会被当成已满足的依赖，因此子集 DAG 的拓扑排序不会因
「依赖指向不在列表里的任务」而失败，Dispatcher 也不会把它们判成未满足依赖。
"""
from __future__ import annotations

import time
from typing import Any, Callable, Iterable

from ..services.dispatch_adapter import A9_TO_A3_STATE
from .context import GraphResult, NodeResult, RunContext
from .nodes import NODES
from .vendor import Task, TaskStatus

# 需要人工闸门的 TaskKind（高成本/不可逆）
HITL_KINDS: frozenset[str] = frozenset({"compute"})


class GraphError(ValueError):
    """DAG 结构非法（未知依赖 / 环）。"""


def _kind_of(task: Task) -> str:
    kind = getattr(task, "kind", "")
    return getattr(kind, "value", str(kind))


def topo_order(tasks: list[Task],
               external: Iterable[str] | None = None) -> list[Task]:
    """拓扑排序（同时检测未知依赖与环）。稳定：同层按原顺序。

    ``external`` 是「本轮不执行、上一轮已完成」的 task_id 集合。依赖指向它们时
    视为已满足，既不报错也不递归访问——这是节点级回边能只跑子集的前提。
    """
    by_id = {t.task_id: t for t in tasks}
    ext = set(external or ())
    for task in tasks:
        for dep in task.depends_on:
            if dep in ext:
                continue
            if dep not in by_id:
                raise GraphError(f"任务 {task.task_id} 依赖不存在的任务 {dep}")

    ordered: list[Task] = []
    state: dict[str, int] = {}          # 0=未访问 1=访问中 2=已完成

    def visit(task: Task, trail: tuple[str, ...]) -> None:
        mark = state.get(task.task_id, 0)
        if mark == 2:
            return
        if mark == 1:
            cycle = " → ".join(trail + (task.task_id,))
            raise GraphError(f"任务 DAG 存在环：{cycle}")
        state[task.task_id] = 1
        for dep in task.depends_on:
            if dep in ext:
                continue
            visit(by_id[dep], trail + (task.task_id,))
        state[task.task_id] = 2
        ordered.append(task)

    for task in tasks:
        visit(task, ())
    return ordered


class TaskGraph:
    """按 DAG 执行任务集合。一个实例对应一次 run。"""

    def __init__(self, tasks: list[Task], ctx: RunContext,
                 dispatcher: Any = None,
                 nodes: dict[str, Callable[[Any, RunContext], NodeResult]] | None = None,
                 hitl_gate: Callable[[str, Task, RunContext], bool] | None = None,
                 max_attempts: int = 2,
                 hitl_kinds: frozenset[str] = HITL_KINDS,
                 cancel_check: Callable[[], bool] | None = None,
                 external_done: Iterable[str] | None = None) -> None:
        self.tasks = list(tasks)
        self.ctx = ctx
        self.dispatcher = dispatcher
        self.nodes = nodes or NODES
        self.hitl_gate = hitl_gate
        self.max_attempts = max(1, max_attempts)
        self.hitl_kinds = hitl_kinds
        self.cancel_check = cancel_check       # 读 runs.status（唯一真相源）
        self.external_done = frozenset(external_done or ())
        self._skipped: set[str] = set()

    def _cancelled(self) -> bool:
        """节点边界自查。查询异常按「未取消」，绝不因探测失败误杀正常 run。"""
        if self.cancel_check is None:
            return False
        try:
            return bool(self.cancel_check())
        except Exception:
            return False

    # ---------------- 对外入口 ----------------
    def run(self) -> GraphResult:
        # 子集 DAG 的依赖可以指向「上一轮已完成、本轮复用」的节点
        order = topo_order(self.tasks, external=self.external_done)
        result = GraphResult()
        done: set[str] = set(self.external_done)
        total = len(order)

        for index, task in enumerate(order, 1):
            kind = _kind_of(task)

            # 取消是协作式的：只在**节点边界**自查，不强杀正在执行的节点。
            # 放在派发/事件之前，保证取消后不再产生任何新的节点动作。
            if self._cancelled():
                result.status = "cancelled"
                result.note = "运行已被用户取消，后续任务不再执行"
                self.ctx.publish("stage.changed", "a9.cancel", {
                    "stage": "cancelled", "status": "cancelled",
                    "description": "已在节点边界停止：当前及后续任务不再执行",
                    "task_id": task.task_id, "index": index, "total": total,
                }, event_key=f"a9:{self.ctx.run_id}:cancelled")
                self._cancel_rest(order, index, "用户取消运行", include_current=True)
                break

            # 上游失败/阻塞 → 本任务带具体原因阻塞，不执行
            bad = [d for d in task.depends_on if d in result.failed or d in result.blocked]
            if bad:
                reasons = "; ".join(
                    f"{d}={result.failed.get(d) or result.blocked.get(d)}" for d in bad)
                self._block(task, f"上游任务未成功：{reasons}（需先修复上游才能执行 {kind}）")
                result.blocked[task.task_id] = task.blocked_reason
                continue

            self.ctx.publish("stage.changed", f"a9.{kind}", {
                "stage": kind,
                "description": task.title or task.description or kind,
                "index": index,
                "total": total,
                "task_id": task.task_id,
                "rq": getattr(task, "rq", ""),
            }, event_key=f"a9:{self.ctx.run_id}:stage:{task.task_id}")

            outcome = self._run_task(task, done)
            if outcome == "cancelled":
                result.status = "cancelled"
                result.note = "运行已被用户取消（在 HITL 闸门 / 节点启动前检出），后续任务不再执行"
                self._cancel_rest(order, index, "用户取消运行")
                break
            if outcome == "rejected":
                result.status = "rejected"
                result.note = "人工驳回 HITL 闸门，后续任务不再执行"
                self._cancel_rest(order, index, "上游 HITL 闸门被驳回")
                break
            if outcome == "completed":
                done.add(task.task_id)
                result.executed.append(task.task_id)
                if task.task_id in self._skipped:
                    result.skipped.append(task.task_id)
            elif outcome == "failed":
                result.failed[task.task_id] = task.blocked_reason or "节点执行失败"
            else:                                # blocked
                result.blocked[task.task_id] = task.blocked_reason

        result.artifacts = sorted(self.ctx.artifacts)
        if result.status == "completed":
            if result.failed:
                result.status = "failed"
            elif result.blocked:
                result.status = "blocked"
        return result

    # ---------------- 单任务 ----------------
    def _cancel_current(self, task: Task, kind: str) -> str:
        """把当前任务如实标成 cancelled（不冒充「驳回」或「失败」）。"""
        task.mark(TaskStatus.CANCELLED, reason="用户取消运行")
        self._persist(task, "cancelled", "用户取消运行")
        self.ctx.publish("task.state", f"a9.{kind}", {
            "task_id": task.task_id, "kind": kind, "state": "cancelled",
            "reason": "用户取消运行", "stage": kind,
        }, event_key=f"a9:{self.ctx.run_id}:task:{task.task_id}:cancelled")
        return "cancelled"

    def _run_task(self, task: Task, done: set[str]) -> str:
        kind = _kind_of(task)

        # HITL 闸门可能等待很久，闸门结束后必须再查一次取消，否则会继续派发/执行
        if self._cancelled():
            return self._cancel_current(task, kind)

        # 1) 实派发：A9 Dispatcher 打分选角色
        if self.dispatcher is not None:
            record = self.dispatcher.dispatch(task, done)
            if not getattr(record, "selected", ""):
                reason = getattr(record, "blocked_reason", "") or "无可用角色"
                self._block(task, reason)
                return "blocked"
            task.assignee = record.selected
            self.ctx.publish("task.state", f"a9.{kind}", {
                "task_id": task.task_id, "kind": kind, "state": "dispatched",
                "assignee": task.assignee, "stage": kind,
                "selection_reason": getattr(record, "selection_reason", ""),
                "candidates": [
                    {"worker_id": c.worker_id, "total": round(c.total, 3),
                     "eligible": c.eligible, "reject_reason": c.reject_reason}
                    for c in getattr(record, "candidates", [])
                ],
            }, event_key=f"a9:{self.ctx.run_id}:task:{task.task_id}:dispatch")
            if self.ctx.notes is not None and getattr(record, "selection_reason", ""):
                self.ctx.note(f"[dispatch] {kind} → {task.assignee}：{record.selection_reason}")

        # 2) HITL 闸门
        if kind in self.hitl_kinds and self.hitl_gate is not None:
            approved = False
            try:
                approved = bool(self.hitl_gate(kind, task, self.ctx))
            except Exception as exc:
                self.ctx.note(f"[hitl] 闸门异常，按拒绝处理：{type(exc).__name__}")
                approved = False
            if not approved:
                # 闸门期间被取消 ≠ 人工驳回：区分开，否则终态会被写成 rejected
                if self._cancelled():
                    return self._cancel_current(task, kind)
                task.mark(TaskStatus.CANCELLED, reason="人工驳回 HITL 闸门")
                self._persist(task, "cancelled", "人工驳回")
                self.ctx.publish("task.state", f"a9.{kind}", {
                    "task_id": task.task_id, "kind": kind, "state": "cancelled",
                    "reason": "人工驳回", "stage": kind,
                }, event_key=f"a9:{self.ctx.run_id}:task:{task.task_id}:cancelled")
                return "rejected"

        # 3) 执行节点（含降级重试）
        if self._cancelled():
            return self._cancel_current(task, kind)
        node_fn = self.nodes.get(kind)
        self._persist(task, "running")
        self.ctx.publish("node.started", f"a9.{kind}", {
            "task_id": task.task_id, "kind": kind,
            "title": task.title or kind, "assignee": task.assignee, "stage": kind,
        }, event_key=f"a9:{self.ctx.run_id}:node:{task.task_id}:start")

        started = time.perf_counter()
        last_error = ""
        outcome: NodeResult | None = None

        if node_fn is None:
            last_error = f"没有 {kind} 类型的节点实现"
        else:
            for attempt in range(1, self.max_attempts + 1):
                try:
                    outcome = node_fn(task, self.ctx)
                    last_error = ""
                    if attempt > 1:
                        self.ctx.note(f"[degrade] {kind} 第 {attempt} 次尝试成功")
                    break
                except Exception as exc:                  # 节点异常 → L0 重试
                    last_error = f"{type(exc).__name__}: {exc}"[:300]
                    task.attempt = attempt
                    self.ctx.note(f"[degrade] {kind} 第 {attempt} 次失败：{last_error}")
                    if attempt < self.max_attempts:
                        time.sleep(min(0.3 * attempt, 1.0))

        elapsed_ms = int((time.perf_counter() - started) * 1000)

        if outcome is None:                              # 重试耗尽
            task.blocked_reason = f"{kind} 节点执行失败（重试 {self.max_attempts} 次）：{last_error}"
            task.mark(TaskStatus.FAILED, reason=task.blocked_reason)
            self._persist(task, "failed", task.blocked_reason)
            self.ctx.publish("node.finished", f"a9.{kind}", {
                "task_id": task.task_id, "kind": kind, "status": "failed",
                "error": last_error, "duration_ms": elapsed_ms, "stage": kind,
            }, event_key=f"a9:{self.ctx.run_id}:node:{task.task_id}:failed")
            return "failed"

        if outcome.skipped:
            self._skipped.add(task.task_id)
        task.mark(TaskStatus.COMPLETED)
        self._persist(task, "completed")
        self.ctx.node_outputs[task.task_id] = outcome.data
        self.ctx.publish("node.finished", f"a9.{kind}", {
            "task_id": task.task_id, "kind": kind,
            "status": "skipped" if outcome.skipped else "completed",
            "summary": outcome.summary, "duration_ms": elapsed_ms,
            "assignee": task.assignee, "artifacts": outcome.artifacts,
            "skipped": outcome.skipped, "skip_reason": outcome.skip_reason,
            "stage": kind,
        }, event_key=f"a9:{self.ctx.run_id}:node:{task.task_id}:done")

        # 释放派发时占用的并发槽位
        registry = getattr(self.dispatcher, "registry", None)
        if registry is not None and task.assignee:
            try:
                registry.release_slot(task.assignee)
                registry.record_completion(task.assignee, success=True)
            except Exception:
                pass
        return "completed"

    def _cancel_rest(self, order: list[Task], index: int, reason: str,
                     include_current: bool = False) -> None:
        """取消剩余任务。index 是 1-based 当前位置，order[index:] 即其后所有任务；
        include_current=True 时连当前（尚未启动）任务一并标 cancelled。"""
        start = index - 1 if include_current else index
        for task in order[max(0, start):]:
            kind = _kind_of(task)
            task.mark(TaskStatus.CANCELLED, reason=reason)
            self._persist(task, "cancelled", reason)
            self.ctx.publish("task.state", f"a9.{kind}", {
                "task_id": task.task_id, "kind": kind, "state": "cancelled",
                "reason": reason, "stage": kind,
            }, event_key=f"a9:{self.ctx.run_id}:task:{task.task_id}:cancelled")

    # ---------------- 持久化 ----------------
    def _block(self, task: Task, reason: str) -> None:
        reason = (reason or "").strip() or "缺少具体阻塞原因，已拒绝静默阻塞"
        task.mark(TaskStatus.BLOCKED, reason=reason)
        self._persist(task, "blocked", reason)
        self.ctx.publish("task.state", f"a9.{_kind_of(task)}", {
            "task_id": task.task_id, "kind": _kind_of(task), "state": "blocked",
            "reason": reason, "stage": _kind_of(task),
        }, event_key=f"a9:{self.ctx.run_id}:task:{task.task_id}:blocked")

    def _persist(self, task: Task, a9_state: str, reason: str = "") -> None:
        """把内存里的 A9 状态投影到 A3 tasks 表（A3 状态用 dispatch_adapter 的映射）。"""
        db = self.ctx.db
        if db is None:
            return
        state = A9_TO_A3_STATE.get(a9_state, "pending")
        import json
        try:
            db.execute(
                "UPDATE tasks SET state=?, attempt=?, assignee=?, worker_id=?, "
                "blocked_reason=?, trace_json=?, updated_at=?, "
                "finished_at=CASE WHEN ? IN ('done','failed','cancelled') THEN ? ELSE finished_at END "
                "WHERE tenant_id=? AND task_uid=?",
                (state, int(getattr(task, "attempt", 0) or 0),
                 getattr(task, "assignee", "") or "", getattr(task, "assignee", "") or "",
                 reason if state == "blocked" else "",
                 json.dumps([t.model_dump() for t in getattr(task, "trace", [])],
                            ensure_ascii=False),
                 time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + ".000Z",
                 state, time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + ".000Z",
                 self.ctx.tenant_id, task.task_id))
        except Exception as exc:
            self.ctx.note(f"[persist] 任务 {task.task_id} 状态落库失败：{type(exc).__name__}")
