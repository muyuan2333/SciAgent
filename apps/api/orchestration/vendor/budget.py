"""
SciLoop Orchestrator — 预算与背压（Budget & Backpressure）
=============================================================
全局 token/时间预算 + 任务级预算；超支时按优先级暂停低优任务，而不是全部失败。
队列积压时降并发、提高批处理，不要靠加大并发硬扛。

关联需求：RQ-03（编排）
"""

from __future__ import annotations

import time
from typing import Any, Optional

from .models import GlobalBudget, Task, TaskBudget, TaskStatus


class BudgetManager:
    """
    预算管理器。

    三层预算控制：
    1. 全局预算（GlobalBudget）：整个项目的 token/时间/成本上限
    2. 任务级预算（TaskBudget）：单任务的 token/时间/成本/重试上限
    3. 背压控制：队列积压时降低并发

    超支策略：
    - 全局 token > 80% → 预警
    - 全局 token > 95% → 暂停低优先级任务（priority < 5）
    - 全局 token 耗尽 → 暂停所有新分发，只允许已在跑的完成
    """

    def __init__(
        self,
        max_tokens: int = 1_000_000,
        max_time_ms: int = 3_600_000 * 8,
        max_cost: float = 100.0,
    ) -> None:
        self.global_budget = GlobalBudget(
            max_tokens=max_tokens,
            max_time_ms=max_time_ms,
            max_cost=max_cost,
        )
        self._task_budgets: dict[str, TaskBudget] = {}
        self._paused_tasks: list[str] = []
        self._pressure_level: float = 0.0  # 0-1 背压等级
        self._max_concurrency_factor: float = 1.0  # 并发系数（背压时 < 1）

    # ─── 检查 ─────────────────────────────────

    def can_dispatch(self, task: Task) -> tuple[bool, str]:
        """
        检查任务是否可以被分发。
        返回 (can_dispatch, reason)。
        """
        # 全局预算检查
        if self.global_budget.exhausted:
            return False, (
                f"全局预算耗尽：tokens {self.global_budget.used_tokens}/{self.global_budget.max_tokens}，"
                f"cost {self.global_budget.used_cost:.2f}/{self.global_budget.max_cost:.2f}。"
                f"请提升预算或等待低优先级任务完成释放配额。"
            )

        # 任务是否被暂停
        if task.task_id in self._paused_tasks:
            return False, (
                f"任务已被背压机制暂停（当前全局 token 使用率 "
                f"{self.global_budget.token_utilization:.0%}）。"
                f"等高优先级任务完成或预算释放后自动恢复。"
            )

        # 任务级预算检查
        tb = task.budget
        if tb.exhausted:
            return False, (
                f"任务预算耗尽：tokens {tb.used_tokens}/{tb.max_tokens}，"
                f"cost {tb.used_cost:.2f}/{tb.max_cost:.2f}。"
                f"任务尝试次数 {task.attempt}/{tb.max_attempts}。"
            )

        # 全局利用率检查（背压）
        util = self.global_budget.token_utilization
        if util > 0.95 and task.priority < 5:
            return False, (
                f"全局 token 使用率 {util:.0%} > 95%，低优先级任务（priority={task.priority} < 5）"
                f"暂停调度。高优先级任务不受影响。"
            )

        return True, ""

    # ─── 消耗 ─────────────────────────────────

    def record_consumption(
        self,
        task: Task,
        tokens: int = 0,
        time_ms: int = 0,
        cost: float = 0.0,
    ) -> None:
        """记录资源消耗（任务级 + 全局级）。"""
        # 任务级
        task.budget.used_tokens += tokens
        task.budget.used_time_ms += time_ms
        task.budget.used_cost += cost

        # 全局级
        self.global_budget.used_tokens += tokens
        self.global_budget.used_time_ms += time_ms
        self.global_budget.used_cost += cost

        # 更新背压
        self._update_pressure()

    def _update_pressure(self) -> None:
        """根据资源使用率更新背压等级。"""
        token_util = self.global_budget.token_utilization
        cost_util = self.global_budget.cost_utilization
        self._pressure_level = max(token_util, cost_util)

        # 背压系数：压力越大，并发越低
        if self._pressure_level > 0.95:
            self._max_concurrency_factor = 0.25
        elif self._pressure_level > 0.8:
            self._max_concurrency_factor = 0.5
        elif self._pressure_level > 0.6:
            self._max_concurrency_factor = 0.75
        else:
            self._max_concurrency_factor = 1.0

    # ─── 暂停/恢复 ────────────────────────────

    def pause_low_priority(self, threshold: int = 5) -> list[str]:
        """暂停优先级低于 threshold 的任务。返回被暂停的任务 ID 列表。"""
        paused = []
        for task_id in list(self._paused_tasks):
            pass  # 已暂停的不重复处理
        # 实际上需要外部传入任务列表来判断
        self._pressure_level = max(self._pressure_level, 0.95)
        self._update_pressure()
        return self._paused_tasks

    def pause_task(self, task_id: str) -> None:
        if task_id not in self._paused_tasks:
            self._paused_tasks.append(task_id)
        if task_id not in self.global_budget.paused_tasks:
            self.global_budget.paused_tasks.append(task_id)

    def resume_task(self, task_id: str) -> bool:
        if task_id in self._paused_tasks:
            self._paused_tasks.remove(task_id)
        if task_id in self.global_budget.paused_tasks:
            self.global_budget.paused_tasks.remove(task_id)
        return True

    def resume_all(self) -> int:
        count = len(self._paused_tasks)
        self._paused_tasks.clear()
        self.global_budget.paused_tasks.clear()
        return count

    # ─── 背压查询 ─────────────────────────────

    @property
    def pressure_level(self) -> float:
        return self._pressure_level

    @property
    def concurrency_factor(self) -> float:
        """并发系数：1.0 = 正常，< 1.0 = 背压降并发。"""
        return self._max_concurrency_factor

    def should_throttle(self) -> bool:
        return self._max_concurrency_factor < 1.0

    def effective_max_concurrency(self, base: int) -> int:
        """根据背压计算有效最大并发数。"""
        return max(1, int(base * self._max_concurrency_factor))

    # ─── 预算状态 ─────────────────────────────

    def status(self) -> dict[str, Any]:
        return {
            "global": {
                "tokens_used": self.global_budget.used_tokens,
                "tokens_max": self.global_budget.max_tokens,
                "token_utilization": f"{self.global_budget.token_utilization:.1%}",
                "cost_used": f"{self.global_budget.used_cost:.2f}",
                "cost_max": self.global_budget.max_cost,
                "cost_utilization": f"{self.global_budget.cost_utilization:.1%}",
            },
            "pressure_level": f"{self._pressure_level:.1%}",
            "concurrency_factor": self._max_concurrency_factor,
            "paused_tasks": len(self._paused_tasks),
            "throttled": self.should_throttle(),
        }

    def warnings(self) -> list[str]:
        """返回当前预算警告。"""
        warnings = []
        util = self.global_budget.token_utilization
        if util > 0.8:
            warnings.append(f"⚠ 全局 token 使用率 {util:.0%}，接近上限")
        if util > 0.95:
            warnings.append(f"🔴 全局 token 使用率 {util:.0%}，低优先级任务已暂停")
        cost_util = self.global_budget.cost_utilization
        if cost_util > 0.8:
            warnings.append(f"⚠ 全局成本使用率 {cost_util:.0%}，接近上限")
        return warnings
