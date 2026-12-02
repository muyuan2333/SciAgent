"""
SciLoop Orchestrator — 冲突仲裁（Arbiter）
============================================
同一对象出现不一致结论 → 立 arbiter 任务（R9）→ 引入第三方证据裁决 →
仍不收敛 → 升级 HITL。全过程留 conflict artifact，禁止静默择一。

关联需求：RQ-06（零幻觉/矛盾不隐藏）
"""

from __future__ import annotations

import time
from typing import Optional

from .blackboard import Blackboard
from .models import (
    Artifact,
    ConflictRecord,
    ConflictResolution,
    Task,
    TaskKind,
    TaskStatus,
)


class Arbiter:
    """
    冲突仲裁器。

    仲裁流程：
    1. 检测到冲突（由 Blackboard.put_position 触发）
    2. 生成 arbiter 任务（kind=ARBITRATE）
    3. 仲裁者引入第三方证据裁决
    4. 裁决结果写入 conflict record
    5. 若仍不收敛 → 升级 HITL

    禁止静默择一——必须有 conflict artifact 留痕。
    """

    def __init__(self, blackboard: Blackboard) -> None:
        self.blackboard = blackboard
        self._arbitration_tasks: dict[str, Task] = {}  # conflict_id -> Task
        self._hitl_escalations: list[str] = []

    def create_arbitration_task(self, conflict: ConflictRecord) -> Task:
        """
        为冲突生成仲裁任务。
        任务 kind = ARBITRATE，会被分发给具备 arbitrate 能力的 worker。
        """
        # 构造仲裁任务
        position_summary = []
        for p in conflict.positions:
            position_summary.append({
                "worker_id": p["worker_id"],
                "conclusion": p["conclusion"],
                "confidence": p["confidence"],
                "artifact_hash": p["artifact_hash"],
            })

        task = Task(
            kind=TaskKind.ARBITRATE,
            rq="RQ-06",
            title=f"仲裁冲突：{conflict.object_id}",
            description=(
                f"对象 {conflict.object_id} 出现 {len(conflict.positions)} 个不一致结论。"
                f"请引入第三方证据裁决。"
                f"立场：{position_summary}"
            ),
            inputs={
                "conflict_id": conflict.conflict_id,
                "object_id": conflict.object_id,
                "positions": position_summary,
            },
            priority=8,  # 仲裁优先级较高
            budget={"max_attempts": 2, "max_time_ms": 60_000},
        )
        task.root_id = conflict.conflict_id
        task.add_trace("arbitration_created", detail={"conflict_id": conflict.conflict_id})

        conflict.arbiter_task_id = task.task_id
        self._arbitration_tasks[conflict.conflict_id] = task

        return task

    def submit_arbitration_result(
        self,
        conflict_id: str,
        arbiter_worker_id: str,
        verdict: str,
        evidence: str = "",
        confidence: float = 1.0,
    ) -> ConflictRecord:
        """
        提交仲裁结果。
        """
        conflict = self.blackboard.get_conflict(conflict_id)
        if not conflict:
            raise ValueError(f"冲突 {conflict_id} 不存在")

        # 写入仲裁 artifact
        artifact = Artifact.create(
            content=f"仲裁裁决：{verdict}\n证据：{evidence}",
            task_id=conflict.arbiter_task_id,
            worker_id=arbiter_worker_id,
            kind="arbitration",
            conflict_id=conflict_id,
            verdict=verdict,
            confidence=confidence,
        )
        self.blackboard.put(artifact)

        if confidence >= 0.7:
            resolution = ConflictResolution.ARBITER_DECIDED
            conflict.resolution_detail = f"仲裁者 {arbiter_worker_id} 裁决：{verdict}（置信度 {confidence:.2f}）"
        else:
            # 置信度不够 → 升级 HITL
            resolution = ConflictResolution.HITL_ESCALATED
            conflict.escalated_to_hitl = True
            conflict.resolution_detail = (
                f"仲裁置信度不足（{confidence:.2f} < 0.7），升级人工裁决。"
                f"仲裁者建议：{verdict}"
            )
            self._hitl_escalations.append(conflict_id)

        self.blackboard.resolve_conflict(conflict_id, resolution, conflict.resolution_detail)

        # 更新仲裁任务状态
        task = self._arbitration_tasks.get(conflict_id)
        if task:
            if resolution == ConflictResolution.ARBITER_DECIDED:
                task.mark(TaskStatus.COMPLETED, worker_id=arbiter_worker_id)
            else:
                task.mark(TaskStatus.BLOCKED, reason="仲裁置信度不足，已升级 HITL", worker_id=arbiter_worker_id)
            task.artifacts.append(artifact.content_hash)

        return conflict

    def escalate_to_hitl(self, conflict_id: str, reason: str) -> bool:
        """手动升级到 HITL。"""
        conflict = self.blackboard.get_conflict(conflict_id)
        if not conflict:
            return False
        conflict.escalated_to_hitl = True
        conflict.resolution = ConflictResolution.HITL_ESCALATED
        conflict.resolution_detail = f"人工升级：{reason}"
        self._hitl_escalations.append(conflict_id)
        return True

    def get_pending_arbitrations(self) -> list[Task]:
        """获取待处理的仲裁任务。"""
        return [
            t for t in self._arbitration_tasks.values()
            if t.status in (TaskStatus.PENDING, TaskStatus.READY, TaskStatus.DISPATCHED)
        ]

    def get_hitl_escalations(self) -> list[str]:
        return list(self._hitl_escalations)

    def stats(self) -> dict:
        return {
            "total_arbitration_tasks": len(self._arbitration_tasks),
            "pending": len(self.get_pending_arbitrations()),
            "hitl_escalations": len(self._hitl_escalations),
        }
