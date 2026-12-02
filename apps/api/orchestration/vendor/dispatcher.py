"""
SciLoop Orchestrator — 分发算法（Dispatcher）
==============================================
「任务怎么被派给谁」——必须可解释。

分发公式：
  eligible = capabilities ⊇ task.kind ∧ deps_done ∧ quota_ok ∧ 未被租约占用
  score = w1·capability_match + w2·(1−load) + w3·(1−cost_norm) + w4·user_pref

取 top1；若无 eligible → 任务置 blocked 并给出**具体原因**。

★ 每条分发决策必须能回答「为什么派给它」——存 DecisionRecord，前端可展示。

关联需求：RQ-03（编排）
"""

from __future__ import annotations

import threading
import time
from typing import Optional

from .models import (
    CandidateScore,
    DecisionRecord,
    Task,
    TaskStatus,
)
from .registry import CapabilityRegistry


# 分发权重（可在配置中覆盖）
DEFAULT_WEIGHTS = {
    "w1_capability": 0.4,
    "w2_load": 0.3,
    "w3_cost": 0.2,
    "w4_pref": 0.1,
}


class Dispatcher:
    """
    可解释的任务分发器。

    设计原则：
    1. 每条分发决策存 DecisionRecord，能回答「为什么派给它」
    2. blocked 任务 100% 给出具体原因（缺哪种能力/哪个依赖/配额不足）
    3. 不用 if-else 写死「谁做哪类任务」——全靠能力注册表发现
    4. 评分公式透明，权重可调
    """

    def __init__(
        self,
        registry: CapabilityRegistry,
        weights: dict[str, float] | None = None,
    ) -> None:
        self.registry = registry
        self.weights = dict(DEFAULT_WEIGHTS)
        if weights:
            self.weights.update(weights)
        # 决策历史
        self._decisions: dict[str, DecisionRecord] = {}  # task_id -> record
        # 用户偏好：task_kind -> worker_id 的偏好映射（可选）
        self._user_prefs: dict[str, str] = {}
        self._lock = threading.RLock()

    def set_user_pref(self, kind_value: str, worker_id: str) -> None:
        """设置用户偏好（某类任务优先派给某个 worker）。"""
        self._user_prefs[kind_value] = worker_id

    def dispatch(self, task: Task, completed_tasks: set[str] | None = None) -> DecisionRecord:
        """
        为任务选择最佳 worker。返回 DecisionRecord。

        流程：
        1. 检查依赖是否完成
        2. 筛选 eligible 候选
        3. 加权评分
        4. 取 top1
        5. 记录决策

        线程安全：使用 RLock 保证同一时刻只有一个分发决策。
        """
        with self._lock:
            return self._dispatch_inner(task, completed_tasks)

    def _dispatch_inner(self, task: Task, completed_tasks: set[str] | None = None) -> DecisionRecord:
        completed = completed_tasks or set()
        candidates: list[CandidateScore] = []

        # ── Step 1: 检查依赖 ──────────────────────
        unmet_deps = [d for d in task.depends_on if d not in completed]
        if unmet_deps:
            record = DecisionRecord(
                task_id=task.task_id,
                blocked_reason=(
                    f"依赖未完成：{', '.join(unmet_deps)}。"
                    f"请先完成这些前置任务。"
                ),
                weights=self.weights,
            )
            self._decisions[task.task_id] = record
            task.mark(TaskStatus.BLOCKED, reason=record.blocked_reason)
            return record

        # ── Step 2: 发现候选并评估 ─────────────────
        workers = self.registry.discover(task.kind)
        if not workers:
            record = DecisionRecord(
                task_id=task.task_id,
                blocked_reason=(
                    f"无可用 worker：没有注册的角色声明了 {task.kind.value} 类能力。"
                    f"请在 roster.yaml 中添加具备该能力的角色，"
                    f"或将任务类型改为已有角色可处理的类型。"
                ),
                weights=self.weights,
            )
            self._decisions[task.task_id] = record
            task.mark(TaskStatus.BLOCKED, reason=record.blocked_reason)
            return record

        # 计算 cost 归一化基准
        max_cost = max((w.cost_per_call for w in workers), default=1.0)
        min_cost = min((w.cost_per_call for w in workers), default=1.0)
        cost_range = max(max_cost - min_cost, 0.001)

        for w in workers:
            cap_score = w.capability_score(task.kind)
            load_ratio = self.registry.get_load_ratio(w.worker_id)
            load_score = 1.0 - load_ratio
            cost_norm = (w.cost_per_call - min_cost) / cost_range
            cost_score = 1.0 - cost_norm

            # 用户偏好
            pref_score = 0.0
            preferred = self._user_prefs.get(task.kind.value)
            if preferred == w.worker_id:
                pref_score = 1.0

            total = (
                self.weights["w1_capability"] * cap_score
                + self.weights["w2_load"] * load_score
                + self.weights["w3_cost"] * cost_score
                + self.weights["w4_pref"] * pref_score
            )

            # 检查槽位（acquire 是 CAS 操作）
            has_slot = self.registry.acquire_slot(w.worker_id)
            # 不释放——保留槽位，后续分配时直接占用
            # 如果没被选中，稍后释放

            eligible = has_slot and w.active and cap_score > 0
            reject_reason = ""
            if not w.active:
                reject_reason = "worker 不在线"
            elif not has_slot:
                reject_reason = f"已满载（{load_ratio:.0%} 并发）"
            elif cap_score <= 0:
                reject_reason = f"无匹配能力（需要 {task.kind.value}）"

            candidates.append(
                CandidateScore(
                    worker_id=w.worker_id,
                    capability_match=cap_score,
                    load_score=load_score,
                    cost_score=cost_score,
                    user_pref=pref_score,
                    total=total,
                    eligible=eligible,
                    reject_reason=reject_reason,
                )
            )

        # ── Step 3: 选出 top1 ─────────────────────
        eligible_candidates = [c for c in candidates if c.eligible]

        if not eligible_candidates:
            # 释放所有已获取的槽位
            for c in candidates:
                if c.eligible:
                    self.registry.release_slot(c.worker_id)
            # 给出**具体**blocked 原因
            reasons = []
            for c in candidates:
                if c.reject_reason:
                    reasons.append(f"{c.worker_id}: {c.reject_reason}")
            detail = "；".join(reasons) if reasons else "无任何候选 worker"
            record = DecisionRecord(
                task_id=task.task_id,
                candidates=candidates,
                blocked_reason=f"所有候选均不合格。{detail}",
                weights=self.weights,
            )
            self._decisions[task.task_id] = record
            task.mark(TaskStatus.BLOCKED, reason=record.blocked_reason)
            return record

        # 排序：total 降序，同分按 latency 升序
        eligible_candidates.sort(key=lambda c: c.total, reverse=True)
        best = eligible_candidates[0]
        runner_up = eligible_candidates[1] if len(eligible_candidates) > 1 else None

        # 释放未选中候选的槽位
        for c in eligible_candidates[1:]:
            self.registry.release_slot(c.worker_id)

        # 生成决策理由
        reason_parts = [f"综合评分 {best.total:.3f}"]
        if runner_up:
            margin = best.total - runner_up.total
            reason_parts.append(f"领先次优 {runner_up.worker_id} {margin:.3f}")
        if best.capability_match >= 1.0:
            reason_parts.append("完全匹配任务类型")
        if best.load_score >= 0.8:
            reason_parts.append("低负载")
        if best.cost_score >= 0.8:
            reason_parts.append("低成本")
        if best.user_pref > 0:
            reason_parts.append("用户偏好加成")

        record = DecisionRecord(
            task_id=task.task_id,
            candidates=candidates,
            selected=best.worker_id,
            selection_reason="，".join(reason_parts),
            weights=self.weights,
        )
        self._decisions[task.task_id] = record

        # ── Step 4: 分配 ─────────────────────────
        task.assignee = best.worker_id
        task.status = TaskStatus.DISPATCHED
        task.add_trace("dispatched", worker_id=best.worker_id, score=best.total)

        return record

    def get_decision(self, task_id: str) -> Optional[DecisionRecord]:
        return self._decisions.get(task_id)

    def get_all_decisions(self) -> list[DecisionRecord]:
        return list(self._decisions.values())

    def explain(self, task_id: str) -> str:
        """返回人类可读的分发解释。"""
        record = self._decisions.get(task_id)
        if not record:
            return f"任务 {task_id} 无分发记录"
        return record.explain()
