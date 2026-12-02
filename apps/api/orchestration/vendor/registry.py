"""
SciLoop Orchestrator — 能力注册表（Capability Registry）
=========================================================
「发现」机制：新角色上线即可被调度，不需要改分发器代码。

注册表是整个编排引擎的第一步——分发器只依赖注册表的接口，
不知道具体有哪些角色。加角色 = 改 roster.yaml，零代码改动。

关联需求：RQ-03（编排）
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

import yaml

from .models import Capability, TaskKind, WorkerProfile


# 默认 roster 路径
DEFAULT_ROSTER_PATH = Path(__file__).parent / "roster.yaml"


class CapabilityRegistry:
    """
    线程安全的能力注册表。
    
    核心设计：
    1. register() 注册角色，不需要改任何调度代码
    2. discover() 按任务类型发现可用 worker
    3. roster.yaml 是声明式配置，改配置即上线新角色
    4. 所有查询都是 O(n)（角色数 <100 时无性能问题）
    """

    def __init__(self) -> None:
        self._workers: dict[str, WorkerProfile] = {}
        self._lock = threading.RLock()
        # 负载跟踪：worker_id -> 当前并发任务数
        self._load: dict[str, int] = {}
        # 历史统计：worker_id -> {completed, failed, total_latency_ms}
        self._stats: dict[str, dict[str, float]] = {}

    # ─── 注册 ─────────────────────────────────

    def register(self, profile: WorkerProfile) -> None:
        """注册或更新一个 worker。"""
        with self._lock:
            self._workers[profile.worker_id] = profile
            if profile.worker_id not in self._load:
                self._load[profile.worker_id] = 0
            if profile.worker_id not in self._stats:
                self._stats[profile.worker_id] = {
                    "completed": 0,
                    "failed": 0,
                    "total_latency_ms": 0,
                }

    def unregister(self, worker_id: str) -> bool:
        with self._lock:
            return self._workers.pop(worker_id, None) is not None

    def load_roster(self, path: str | Path | None = None) -> int:
        """
        从 roster.yaml 加载角色声明。
        返回加载的 worker 数量。
        """
        roster_path = Path(path) if path else DEFAULT_ROSTER_PATH
        if not roster_path.exists():
            raise FileNotFoundError(f"roster 文件不存在：{roster_path}")

        with open(roster_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)

        workers = data.get("workers", [])
        count = 0
        for w in workers:
            capabilities = []
            for cap_def in w.get("capabilities", []):
                task_kinds = [TaskKind(k) for k in cap_def.get("task_kinds", [])]
                capabilities.append(
                    Capability(
                        name=cap_def["name"],
                        description=cap_def.get("description", ""),
                        task_kinds=task_kinds,
                    )
                )
            profile = WorkerProfile(
                worker_id=w["worker_id"],
                role=w.get("role", ""),
                display_name=w.get("display_name", ""),
                capabilities=capabilities,
                writable_domains=w.get("writable_domains", []),
                cost_per_call=w.get("cost_per_call", 1.0),
                latency_p50_ms=w.get("latency_p50_ms", 1000),
                max_concurrency=w.get("max_concurrency", 1),
                permissions=w.get("permissions", []),
                model_tier=w.get("model_tier", "fast"),
                active=w.get("active", True),
            )
            self.register(profile)
            count += 1
        return count

    # ─── 查询 ─────────────────────────────────

    def get(self, worker_id: str) -> Optional[WorkerProfile]:
        with self._lock:
            return self._workers.get(worker_id)

    def all_workers(self) -> list[WorkerProfile]:
        with self._lock:
            return list(self._workers.values())

    def active_workers(self) -> list[WorkerProfile]:
        with self._lock:
            return [w for w in self._workers.values() if w.active]

    def discover(self, kind: TaskKind) -> list[WorkerProfile]:
        """
        发现能处理指定任务类型的 worker。
        只返回 active 且有匹配能力的。
        """
        with self._lock:
            return [
                w for w in self._workers.values()
                if w.active and w.has_capability(kind)
            ]

    def discover_all_kinds(self, kinds: list[TaskKind]) -> list[WorkerProfile]:
        """发现能处理所有指定类型的 worker。"""
        with self._lock:
            return [
                w for w in self._workers.values()
                if w.active and all(w.has_capability(k) for k in kinds)
            ]

    # ─── 负载管理 ─────────────────────────────

    def get_load(self, worker_id: str) -> int:
        with self._lock:
            return self._load.get(worker_id, 0)

    def get_load_ratio(self, worker_id: str) -> float:
        """负载率：当前并发 / 最大并发。0 = 空闲，1 = 满载。"""
        with self._lock:
            w = self._workers.get(worker_id)
            if not w:
                return 1.0
            current = self._load.get(worker_id, 0)
            return min(1.0, current / max(w.max_concurrency, 1))

    def acquire_slot(self, worker_id: str) -> bool:
        """尝试获取一个执行槽位。返回 False 表示已满载。"""
        with self._lock:
            w = self._workers.get(worker_id)
            if not w or not w.active:
                return False
            current = self._load.get(worker_id, 0)
            if current >= w.max_concurrency:
                return False
            self._load[worker_id] = current + 1
            return True

    def release_slot(self, worker_id: str) -> None:
        with self._lock:
            if worker_id in self._load and self._load[worker_id] > 0:
                self._load[worker_id] -= 1

    # ─── 统计 ─────────────────────────────────

    def record_completion(
        self, worker_id: str, success: bool, latency_ms: float = 0
    ) -> None:
        with self._lock:
            if worker_id not in self._stats:
                self._stats[worker_id] = {
                    "completed": 0,
                    "failed": 0,
                    "total_latency_ms": 0,
                }
            s = self._stats[worker_id]
            if success:
                s["completed"] += 1
            else:
                s["failed"] += 1
            s["total_latency_ms"] += latency_ms

    def get_stats(self, worker_id: str) -> dict[str, float]:
        with self._lock:
            return dict(self._stats.get(worker_id, {}))

    def get_success_rate(self, worker_id: str) -> float:
        s = self.get_stats(worker_id)
        total = s.get("completed", 0) + s.get("failed", 0)
        return s.get("completed", 0) / max(total, 1)

    # ─── 便捷方法 ─────────────────────────────

    def set_active(self, worker_id: str, active: bool) -> bool:
        with self._lock:
            w = self._workers.get(worker_id)
            if not w:
                return False
            w.active = active
            return True

    def summary(self) -> dict[str, Any]:
        """返回注册表概览（调试/前端用）。"""
        with self._lock:
            return {
                "total": len(self._workers),
                "active": sum(1 for w in self._workers.values() if w.active),
                "workers": {
                    wid: {
                        "role": w.role,
                        "active": w.active,
                        "load": self._load.get(wid, 0),
                        "max_concurrency": w.max_concurrency,
                        "capabilities": [c.name for c in w.capabilities],
                    }
                    for wid, w in self._workers.items()
                },
            }
