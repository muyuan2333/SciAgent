"""
SciLoop Orchestrator — 任务分发与编排引擎
==========================================
多智能体协作的心脏——协作好不好用，90% 看这一层。

模块一览：
- models: 核心数据模型（Task、Capability、Lease、DecisionRecord 等）
- registry: 能力注册表（发现机制，新角色零代码上线）
- dispatcher: 可解释的分发算法（每条决策有 DecisionRecord）
- lease: 资源级租约（TTL + 心跳续约 + 过期回收）
- blackboard: 内容寻址 Artifact 存储 + 黑板索引
- arbiter: 冲突仲裁（第三方证据裁决 → HITL）
- degrade: 失败降级链（6 级降级）
- budget: 预算与背压
- supervisor: DAG 拆解（LLM / 离线模板）

关联需求：RQ-03（编排）、RQ-06（验证）
"""

from .models import (
    Artifact,
    CandidateScore,
    ConflictRecord,
    ConflictResolution,
    Capability,
    DecisionRecord,
    DegradationLevel,
    DecompositionHint,
    GlobalBudget,
    Lease,
    LeaseStatus,
    Task,
    TaskBudget,
    TaskKind,
    TaskStatus,
    TaskTrace,
    WorkerProfile,
)
from .registry import CapabilityRegistry
from .dispatcher import Dispatcher
from .lease import LeaseManager, LeaseConflict
from .blackboard import Blackboard
from .arbiter import Arbiter
from .degrade import DegradationChain, DegradationPlan
from .budget import BudgetManager
from .supervisor import Supervisor, should_use_multi_agent

__all__ = [
    "Artifact",
    "CandidateScore",
    "ConflictRecord",
    "ConflictResolution",
    "Capability",
    "CapabilityRegistry",
    "DecisionRecord",
    "DegradationLevel",
    "DegradationChain",
    "DegradationPlan",
    "DecompositionHint",
    "Dispatcher",
    "GlobalBudget",
    "Lease",
    "LeaseConflict",
    "LeaseManager",
    "LeaseStatus",
    "Blackboard",
    "Arbiter",
    "BudgetManager",
    "Supervisor",
    "Task",
    "TaskBudget",
    "TaskKind",
    "TaskStatus",
    "TaskTrace",
    "WorkerProfile",
    "should_use_multi_agent",
]
