"""
SciLoop Orchestrator — 黑板（Blackboard）
===========================================
worker 之间**不直接对话**，只通过 Task + Artifact（内容寻址）+ 黑板索引交换。

好处：可观测、可回放、可重放、可替换 worker。
任何「两个 agent 私聊」的设计都不许进主干。

黑板 = 内容寻址的 Artifact 存储 + 索引。
- Artifact 按 SHA-256 hash 命名（取前 16 位）
- 通过黑板索引按 task_id / worker_id / kind 查询
- 支持 conflict 检测：同一 object_id 出现不同 artifact 时标记冲突

关联需求：RQ-03（编排）、RQ-06（验证）
"""

from __future__ import annotations

import threading
import time
from typing import Any, Optional

from .models import Artifact, ConflictRecord, ConflictResolution


class Blackboard:
    """
    线程安全的黑板。

    核心语义：
    1. put() 写入 Artifact（内容寻址）
    2. get() 通过 hash 读取
    3. find() 按条件查询索引
    4. 检测冲突：同一 object_id 出现不一致结论
    """

    def __init__(self) -> None:
        self._artifacts: dict[str, Artifact] = {}  # hash -> Artifact
        self._by_task: dict[str, list[str]] = {}   # task_id -> [hash]
        self._by_worker: dict[str, list[str]] = {}  # worker_id -> [hash]
        self._by_kind: dict[str, list[str]] = {}   # kind -> [hash]
        # object_id -> [{worker_id, hash, conclusion, confidence}]
        self._object_positions: dict[str, list[dict[str, Any]]] = {}
        self._conflicts: dict[str, ConflictRecord] = {}
        self._lock = threading.RLock()

    # ─── 写入 ─────────────────────────────────

    def put(self, artifact: Artifact) -> str:
        """
        写入 Artifact。返回 content_hash。
        如果内容已存在（同 hash），不重复存储。
        """
        with self._lock:
            h = artifact.content_hash
            if h not in self._artifacts:
                self._artifacts[h] = artifact

            # 更新索引
            if artifact.task_id:
                self._by_task.setdefault(artifact.task_id, [])
                if h not in self._by_task[artifact.task_id]:
                    self._by_task[artifact.task_id].append(h)
            if artifact.worker_id:
                self._by_worker.setdefault(artifact.worker_id, [])
                if h not in self._by_worker[artifact.worker_id]:
                    self._by_worker[artifact.worker_id].append(h)
            self._by_kind.setdefault(artifact.kind, [])
            if h not in self._by_kind[artifact.kind]:
                self._by_kind[artifact.kind].append(h)

            return h

    def put_position(
        self,
        object_id: str,
        worker_id: str,
        artifact_hash: str,
        conclusion: str,
        confidence: float = 1.0,
    ) -> Optional[ConflictRecord]:
        """
        记录 worker 对某个对象的立场（结论）。
        如果同一对象出现不一致结论 → 检测到冲突 → 生成 ConflictRecord。
        """
        with self._lock:
            positions = self._object_positions.setdefault(object_id, [])
            positions.append({
                "worker_id": worker_id,
                "artifact_hash": artifact_hash,
                "conclusion": conclusion,
                "confidence": confidence,
                "ts": time.time(),
            })

            # 检测冲突：不同结论
            conclusions = set(p["conclusion"] for p in positions)
            if len(conclusions) > 1:
                conflict = ConflictRecord(
                    object_id=object_id,
                    positions=list(positions),
                )
                self._conflicts[conflict.conflict_id] = conflict
                return conflict
            return None

    # ─── 读取 ─────────────────────────────────

    def get(self, content_hash: str) -> Optional[Artifact]:
        with self._lock:
            return self._artifacts.get(content_hash)

    def get_by_task(self, task_id: str) -> list[Artifact]:
        with self._lock:
            hashes = self._by_task.get(task_id, [])
            return [self._artifacts[h] for h in hashes if h in self._artifacts]

    def get_by_worker(self, worker_id: str) -> list[Artifact]:
        with self._lock:
            hashes = self._by_worker.get(worker_id, [])
            return [self._artifacts[h] for h in hashes if h in self._artifacts]

    def get_by_kind(self, kind: str) -> list[Artifact]:
        with self._lock:
            hashes = self._by_kind.get(kind, [])
            return [self._artifacts[h] for h in hashes if h in self._artifacts]

    def get_positions(self, object_id: str) -> list[dict[str, Any]]:
        """获取某个对象的所有立场。"""
        with self._lock:
            return list(self._object_positions.get(object_id, []))

    # ─── 冲突 ─────────────────────────────────

    def get_conflict(self, conflict_id: str) -> Optional[ConflictRecord]:
        with self._lock:
            return self._conflicts.get(conflict_id)

    def get_unresolved_conflicts(self) -> list[ConflictRecord]:
        with self._lock:
            return [
                c for c in self._conflicts.values()
                if c.resolution == ConflictResolution.UNRESOLVED
            ]

    def get_conflicts_for_object(self, object_id: str) -> list[ConflictRecord]:
        with self._lock:
            return [
                c for c in self._conflicts.values()
                if c.object_id == object_id
            ]

    def resolve_conflict(
        self,
        conflict_id: str,
        resolution: ConflictResolution,
        detail: str = "",
    ) -> bool:
        with self._lock:
            c = self._conflicts.get(conflict_id)
            if not c:
                return False
            c.resolution = resolution
            c.resolution_detail = detail
            c.resolved_at = time.time()
            return True

    # ─── 统计 ─────────────────────────────────

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "total_artifacts": len(self._artifacts),
                "tasks_with_artifacts": len(self._by_task),
                "workers_with_artifacts": len(self._by_worker),
                "kinds": {k: len(v) for k, v in self._by_kind.items()},
                "conflicts_total": len(self._conflicts),
                "conflicts_unresolved": sum(
                    1 for c in self._conflicts.values()
                    if c.resolution == ConflictResolution.UNRESOLVED
                ),
            }
