"""A9 编排引擎接入层。

分层：
- `vendor/`  A9 原样副本（调度内核：registry / dispatcher / supervisor / lease / blackboard …）
- `graph.py` A3 补的图执行器：把 Task DAG 真正跑起来并逐节点产事件
- `nodes.py` 各 TaskKind 的真实节点实现（检索 / 阅读 / 校验 / 计算 / 撰写 / 复核 / 引用）
- `executor.py` 执行器：轮询 queued run → 拆解 → 派发 → 执行 → 完成

事件契约沿用仓库既有的 v1 + v1.1 事件类型，前端无需改动。
"""
from __future__ import annotations

from .executor import OrchestratorExecutor, orchestrator_enabled
from .graph import GraphResult, RunContext, TaskGraph
from .nodes import NODES, NodeResult

__all__ = [
    "GraphResult",
    "NODES",
    "NodeResult",
    "OrchestratorExecutor",
    "RunContext",
    "TaskGraph",
    "orchestrator_enabled",
]
