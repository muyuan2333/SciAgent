"""
SciLoop Orchestrator — 失败降级链（Degradation Chain）
========================================================
worker 失败 → 换同能力实例 → 降级模型 → 缩小任务范围 → 上报 supervisor 局部重规划 → HITL
每级都有明确触发条件与预算消耗上限。

关联需求：RQ-03（编排）
"""

from __future__ import annotations

import time
from typing import Any, Callable, Optional

from .models import DegradationLevel, Task, TaskStatus, TaskTrace
from .registry import CapabilityRegistry


class DegradationPlan:
    """一次降级决策的结果。"""
    def __init__(
        self,
        level: DegradationLevel,
        action: str,
        new_assignee: str = "",
        new_model_tier: str = "",
        scope_reduction: dict[str, Any] | None = None,
        reason: str = "",
    ) -> None:
        self.level = level
        self.action = action
        self.new_assignee = new_assignee
        self.new_model_tier = new_model_tier
        self.scope_reduction = scope_reduction or {}
        self.reason = reason
        self.timestamp = time.time()

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level.value,
            "action": self.action,
            "new_assignee": self.new_assignee,
            "new_model_tier": self.new_model_tier,
            "scope_reduction": self.scope_reduction,
            "reason": self.reason,
        }


class DegradationChain:
    """
    失败降级链管理器。

    降级级别（从轻到重）：
    L0 RETRY_SAME     — 重试同实例（幂等，无副作用）
    L1 SWITCH_INSTANCE — 换同能力实例
    L2 DOWNGRADE_MODEL — 降级模型（fast → mock 或 slow → fast）
    L3 SHRINK_SCOPE    — 缩小任务范围
    L4 REPLAN          — 上报 supervisor 局部重规划
    L5 HITL            — 人工介入

    触发条件：
    - attempt < max_attempts 且预算充足 → L0
    - 有同能力的其他实例 → L1
    - 当前 model_tier != 'fast' → L2
    - 任务可缩小（inputs 有子集可运行）→ L3
    - 连续 2 次失败 → L4
    - 预算耗尽或 L4 后仍失败 → L5

    预算消耗上限：
    - L0/L1: 各消耗 1 次 attempt
    - L2: 额外消耗 0.5x 成本
    - L3: 额外消耗 0.3x 成本
    - L4: 消耗 supervisor 调用成本
    - L5: 不消耗（人工）
    """

    # 降级级别顺序
    LEVELS = [
        DegradationLevel.RETRY_SAME,
        DegradationLevel.SWITCH_INSTANCE,
        DegradationLevel.DOWNGRADE_MODEL,
        DegradationLevel.SHRINK_SCOPE,
        DegradationLevel.REPLAN,
        DegradationLevel.HITL,
    ]

    def __init__(self, registry: CapabilityRegistry) -> None:
        self.registry = registry
        self._degradation_history: dict[str, list[DegradationPlan]] = {}  # task_id -> [plans]
        self._consecutive_failures: dict[str, int] = {}  # worker_id -> count

    def handle_failure(
        self,
        task: Task,
        error: str = "",
        worker_id: str = "",
    ) -> Optional[DegradationPlan]:
        """
        处理任务失败，返回降级计划。
        返回 None 表示已到 HITL 级别，需要人工介入。
        """
        wid = worker_id or task.assignee
        task.attempt += 1

        # 记录连续失败
        self._consecutive_failures[wid] = self._consecutive_failures.get(wid, 0) + 1

        # 查看当前已用的降级级别
        history = self._degradation_history.get(task.task_id, [])
        current_level_idx = -1
        if history:
            last_level = history[-1].level
            current_level_idx = self.LEVELS.index(last_level) if last_level in self.LEVELS else -1

        # 决定下一级降级
        next_level = self._decide_next_level(task, current_level_idx, wid)

        if next_level is None:
            # 已到 HITL
            task.add_trace("degrade_hitl", worker_id=wid, error=error)
            task.mark(
                TaskStatus.BLOCKED,
                reason=f"降级链耗尽，需人工介入。错误：{error}",
                worker_id=wid,
            )
            plan = DegradationPlan(
                level=DegradationLevel.HITL,
                action="请求人工介入",
                reason=f"降级链耗尽。错误：{error}",
            )
            history.append(plan)
            self._degradation_history[task.task_id] = history
            return plan

        plan = self._execute_degradation(next_level, task, wid, error, history)
        history.append(plan)
        self._degradation_history[task.task_id] = history

        task.add_trace(
            f"degrade:{next_level.value}",
            worker_id=wid,
            **plan.to_dict(),
        )
        return plan

    def _decide_next_level(
        self,
        task: Task,
        current_level_idx: int,
        worker_id: str,
    ) -> Optional[DegradationLevel]:
        """决定下一级降级。返回 None 表示应走 HITL。"""
        next_idx = current_level_idx + 1

        if next_idx >= len(self.LEVELS):
            return None  # 已到最高级

        # 检查每级的触发条件
        for i in range(next_idx, len(self.LEVELS)):
            level = self.LEVELS[i]

            if level == DegradationLevel.RETRY_SAME:
                if task.attempt < task.budget.max_attempts and not task.budget.exhausted:
                    return level

            elif level == DegradationLevel.SWITCH_INSTANCE:
                # 是否有同能力的其他实例
                alternatives = [
                    w for w in self.registry.discover(task.kind)
                    if w.worker_id != worker_id and w.active
                ]
                if alternatives:
                    return level

            elif level == DegradationLevel.DOWNGRADE_MODEL:
                w = self.registry.get(worker_id)
                if w and w.model_tier != "fast":
                    return level
                # 尝试找一个 fast 模型
                fast_alts = [
                    w for w in self.registry.discover(task.kind)
                    if w.model_tier == "fast" and w.active
                ]
                if fast_alts:
                    return level

            elif level == DegradationLevel.SHRINK_SCOPE:
                # 判断任务是否可缩小（有可选输入参数）
                if task.inputs and len(task.inputs) > 1:
                    return level

            elif level == DegradationLevel.REPLAN:
                failures = self._consecutive_failures.get(worker_id, 0)
                if failures >= 2:
                    return level

            elif level == DegradationLevel.HITL:
                return level

        return DegradationLevel.HITL

    def _execute_degradation(
        self,
        level: DegradationLevel,
        task: Task,
        worker_id: str,
        error: str,
        history: list[DegradationPlan],
    ) -> DegradationPlan:
        """执行降级，返回计划。"""
        if level == DegradationLevel.RETRY_SAME:
            task.status = TaskStatus.PENDING  # 回到待分发
            return DegradationPlan(
                level=level,
                action=f"重试同实例 {worker_id}（第 {task.attempt} 次）",
                reason=f"前次失败：{error}",
            )

        elif level == DegradationLevel.SWITCH_INSTANCE:
            alternatives = [
                w for w in self.registry.discover(task.kind)
                if w.worker_id != worker_id and w.active
            ]
            if alternatives:
                # 选负载最低的
                best = min(alternatives, key=lambda w: self.registry.get_load_ratio(w.worker_id))
                task.assignee = best.worker_id
                task.status = TaskStatus.PENDING
                return DegradationPlan(
                    level=level,
                    action=f"换实例：{worker_id} → {best.worker_id}",
                    new_assignee=best.worker_id,
                    reason=f"前次失败：{error}",
                )

        elif level == DegradationLevel.DOWNGRADE_MODEL:
            fast_alts = [
                w for w in self.registry.discover(task.kind)
                if w.model_tier == "fast" and w.active
            ]
            if fast_alts:
                best = min(fast_alts, key=lambda w: self.registry.get_load_ratio(w.worker_id))
                task.assignee = best.worker_id
                task.status = TaskStatus.PENDING
                return DegradationPlan(
                    level=level,
                    action=f"降级模型：→ {best.worker_id}（fast 档）",
                    new_assignee=best.worker_id,
                    new_model_tier="fast",
                    reason=f"前次失败：{error}",
                )

        elif level == DegradationLevel.SHRINK_SCOPE:
            # 缩小范围：只保留前 2 个输入参数
            if task.inputs:
                keys = sorted(task.keys())
                task.inputs = {k: task.inputs[k] for k in keys[:2]}
            task.status = TaskStatus.PENDING
            return DegradationPlan(
                level=level,
                action="缩小任务范围（减少输入参数）",
                scope_reduction={"kept_inputs": list(task.inputs.keys())},
                reason=f"前次失败：{error}",
            )

        elif level == DegradationLevel.REPLAN:
            task.status = TaskStatus.PENDING
            return DegradationPlan(
                level=level,
                action="上报 supervisor 局部重规划",
                reason=f"连续失败 {self._consecutive_failures.get(worker_id, 0)} 次。错误：{error}",
            )

        elif level == DegradationLevel.HITL:
            return DegradationPlan(
                level=level,
                action="请求人工介入",
                reason=f"降级链耗尽。错误：{error}",
            )

        # fallback
        return DegradationPlan(
            level=DegradationLevel.HITL,
            action="请求人工介入",
            reason=f"降级处理异常。错误：{error}",
        )

    def get_history(self, task_id: str) -> list[DegradationPlan]:
        return list(self._degradation_history.get(task_id, []))

    def reset_worker_failures(self, worker_id: str) -> None:
        self._consecutive_failures.pop(worker_id, None)

    def stats(self) -> dict[str, Any]:
        total_degradations = sum(len(v) for v in self._degradation_history.values())
        by_level: dict[str, int] = {}
        for plans in self._degradation_history.values():
            for p in plans:
                by_level[p.level.value] = by_level.get(p.level.value, 0) + 1
        return {
            "total_degradations": total_degradations,
            "by_level": by_level,
            "tasks_degraded": len(self._degradation_history),
        }
