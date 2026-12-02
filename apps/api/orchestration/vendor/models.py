"""
SciLoop Orchestrator — 核心数据模型
====================================
任务分发与编排引擎的数据契约层。

设计原则：
1. 所有模型用 Pydantic v2，保证序列化/反序列化与校验
2. Task 是一等公民：DAG 节点、分发单位、追踪单位
3. DecisionRecord 保证每条分发决策可解释
4. Lease 保证资源互斥，防止脏写
5. Artifact 内容寻址（hash 命名），支持回放/重放

关联需求：RQ-03（编排）、RQ-06（验证）
"""

from __future__ import annotations

import hashlib
import time
import uuid
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator


# ─── 枚举 ──────────────────────────────────────────────


class TaskStatus(str, Enum):
    """任务生命周期状态。"""
    PENDING = "pending"          # 已创建，等待依赖完成
    READY = "ready"              # 依赖全部完成，可被分发
    DISPATCHED = "dispatched"    # 已派发给 worker，等待领取
    RUNNING = "running"          # worker 已领取并执行中
    COMPLETED = "completed"      # 成功完成
    FAILED = "failed"            # 失败（经过降级链后仍失败）
    BLOCKED = "blocked"          # 无法分发（缺能力/缺依赖/配额不足）
    CANCELLED = "cancelled"      # 被取消
    ARBITRATION = "arbitration"  # 冲突仲裁中


class TaskKind(str, Enum):
    """任务类型（对应能力域）。"""
    SEARCH = "search"            # D1 搜
    READ = "read"                # D2 读
    MEMORY = "memory"            # D3 忆
    VERIFY = "verify"            # D4 验
    COMPUTE = "compute"          # D5 算
    WRITE = "write"              # D6 写
    CITE = "cite"                # D7 引
    EXTEND = "extend"            # D8 扩
    ARBITRATE = "arbitrate"      # 冲突仲裁（R9）
    PLAN = "plan"                # 规划/拆解
    REVIEW = "review"            # 审查


class LeaseStatus(str, Enum):
    ACTIVE = "active"
    EXPIRED = "expired"
    RELEASED = "released"


class ConflictResolution(str, Enum):
    ARBITER_DECIDED = "arbiter_decided"    # 仲裁者裁决
    EVIDENCE_WINS = "evidence_wins"        # 证据更强者胜
    HITL_ESCALATED = "hitl_escalated"      # 升级人工
    MERGED = "merged"                      # 合并双方结论
    UNRESOLVED = "unresolved"              # 未解决


class DegradationLevel(str, Enum):
    """降级链级别（从轻到重）。"""
    RETRY_SAME = "retry_same"              # L0: 重试同实例
    SWITCH_INSTANCE = "switch_instance"    # L1: 换同能力实例
    DOWNGRADE_MODEL = "downgrade_model"    # L2: 降级模型
    SHRINK_SCOPE = "shrink_scope"          # L3: 缩小任务范围
    REPLAN = "replan"                      # L4: 上报 supervisor 局部重规划
    HITL = "hitl"                          # L5: 人工介入


# ─── 能力注册 ──────────────────────────────────────────


class Capability(BaseModel):
    """单条能力声明。"""
    name: str = Field(..., description="能力标识，如 search_literature")
    description: str = Field("", description="能力描述（给分发器和人看）")
    task_kinds: list[TaskKind] = Field(default_factory=list, description="可处理的任务类型")


class WorkerProfile(BaseModel):
    """运行时角色画像——注册表的基本单元。"""
    worker_id: str = Field(..., description="角色唯一 ID，如 ai-engineer-node")
    role: str = Field(..., description="角色代号，如 A2")
    display_name: str = Field("", description="人类可读名称")
    capabilities: list[Capability] = Field(default_factory=list)
    writable_domains: list[str] = Field(
        default_factory=list,
        description="可写产物域，如 [agent/nodes/, agent/tools/]",
    )
    cost_per_call: float = Field(
        1.0, ge=0, description="单次调用成本（token/秒 归一化）"
    )
    latency_p50_ms: int = Field(1000, ge=0, description="P50 延迟（毫秒）")
    max_concurrency: int = Field(1, ge=1, description="最大并发任务数")
    permissions: list[str] = Field(default_factory=list, description="权限标签")
    model_tier: str = Field("fast", description="模型档位: fast / slow / mock")
    active: bool = Field(True, description="是否在线")

    def has_capability(self, kind: TaskKind) -> bool:
        return any(kind in cap.task_kinds for cap in self.capabilities)

    def capability_score(self, kind: TaskKind) -> float:
        """计算能力匹配度：完全匹配 1.0，部分匹配 0.5，不匹配 0.0。"""
        for cap in self.capabilities:
            if kind in cap.task_kinds:
                return 1.0
        # 检查是否声明了相关能力名
        for cap in self.capabilities:
            if kind.value in cap.name:
                return 0.5
        return 0.0


# ─── 任务模型 ──────────────────────────────────────────


class TaskBudget(BaseModel):
    """任务级预算。"""
    max_tokens: int = Field(50_000, ge=0)
    max_time_ms: int = Field(300_000, ge=0)
    max_cost: float = Field(10.0, ge=0)
    max_attempts: int = Field(3, ge=1)
    used_tokens: int = 0
    used_time_ms: int = 0
    used_cost: float = 0.0

    @property
    def exhausted(self) -> bool:
        return (
            self.used_tokens >= self.max_tokens
            or self.used_time_ms >= self.max_time_ms
            or self.used_cost >= self.max_cost
        )


class TaskTrace(BaseModel):
    """任务执行轨迹条目。"""
    ts: float = Field(default_factory=time.time)
    event: str = Field(..., description="事件类型")
    worker_id: str = ""
    detail: dict[str, Any] = Field(default_factory=dict)


class Task(BaseModel):
    """
    任务模型 —— DAG 节点、分发单位、追踪单位。
    拆解粒度原则：一个任务 ≤ 一次模型调用能完成的量。
    """
    task_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    root_id: str = Field("", description="根任务 ID（整个 DAG 的根）")
    rq: str = Field("", description="关联需求编号，如 RQ-06")
    kind: TaskKind = Field(..., description="任务类型")
    title: str = Field("", description="任务标题（人看的）")
    description: str = Field("", description="任务详细描述")
    inputs: dict[str, Any] = Field(default_factory=dict, description="输入参数")
    depends_on: list[str] = Field(
        default_factory=list, description="前置任务 ID 列表"
    )
    assignee: str = Field("", description="被分配的 worker_id")
    status: TaskStatus = Field(TaskStatus.PENDING)
    priority: int = Field(5, ge=1, le=10, description="优先级 1-10，10 最高")
    budget: TaskBudget = Field(default_factory=TaskBudget)
    attempt: int = Field(0, description="当前尝试次数")
    artifacts: list[str] = Field(
        default_factory=list, description="产出的 artifact hash 列表"
    )
    trace: list[TaskTrace] = Field(default_factory=list)
    blocked_reason: str = Field(
        "", description="blocked 时的具体原因（必填，不许写'无法分配'）"
    )
    parent_id: str = Field("", description="父任务 ID（用于任务拆解层级）")
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)

    def add_trace(self, event: str, worker_id: str = "", **detail: Any) -> None:
        self.trace.append(TaskTrace(event=event, worker_id=worker_id, detail=detail))
        self.updated_at = time.time()

    def mark(self, status: TaskStatus, reason: str = "", worker_id: str = "") -> None:
        self.status = status
        self.updated_at = time.time()
        if status == TaskStatus.BLOCKED:
            if not reason:
                raise ValueError("blocked 任务必须给出具体原因，禁止空原因")
            self.blocked_reason = reason
        self.add_trace(f"status:{status.value}", worker_id=worker_id, reason=reason)


# ─── 分发决策记录 ──────────────────────────────────────


class CandidateScore(BaseModel):
    """候选 worker 的评分明细。"""
    worker_id: str
    capability_match: float = 0.0    # w1
    load_score: float = 0.0          # w2: 1 - load
    cost_score: float = 0.0          # w3: 1 - cost_norm
    user_pref: float = 0.0           # w4
    total: float = 0.0
    eligible: bool = False
    reject_reason: str = ""


class DecisionRecord(BaseModel):
    """
    每条分发决策的可解释记录。
    前端可直接展示「为什么派给它」。
    """
    decision_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:10])
    task_id: str
    timestamp: float = Field(default_factory=time.time)
    algorithm_version: str = "v1"
    weights: dict[str, float] = Field(
        default_factory=lambda: {
            "w1_capability": 0.4,
            "w2_load": 0.3,
            "w3_cost": 0.2,
            "w4_pref": 0.1,
        }
    )
    candidates: list[CandidateScore] = Field(default_factory=list)
    selected: str = Field("", description="被选中的 worker_id")
    selection_reason: str = Field("", description="人类可读的决策理由")
    blocked_reason: str = Field("", description="若 blocked，具体原因")

    def explain(self) -> str:
        """生成人类可读的决策说明。"""
        if self.blocked_reason:
            return f"任务 {self.task_id} 无法分发：{self.blocked_reason}"
        if not self.selected:
            return f"任务 {self.task_id} 尚未分发"
        chosen = next(
            (c for c in self.candidates if c.worker_id == self.selected), None
        )
        if not chosen:
            return f"任务 {self.task_id} → {self.selected}"
        parts = [
            f"任务 {self.task_id} → {self.selected}",
            f"综合评分 {chosen.total:.3f}",
            f"（能力匹配 {chosen.capability_match:.2f}，"
            f"负载 {chosen.load_score:.2f}，"
            f"成本 {chosen.cost_score:.2f}，"
            f"偏好 {chosen.user_pref:.2f}）",
        ]
        if self.selection_reason:
            parts.append(f"理由：{self.selection_reason}")
        return "，".join(parts)


# ─── 租约 ──────────────────────────────────────────────


class Lease(BaseModel):
    """
    资源级租约：防止两个 worker 同时改同一块内容。
    资源粒度：doc_id / claim_id / block_id / kb_entry_id
    """
    lease_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:10])
    resource_id: str = Field(..., description="被锁定的资源 ID")
    resource_type: str = Field("block", description="资源类型")
    holder_id: str = Field(..., description="持有者 worker_id")
    task_id: str = Field("", description="关联任务 ID")
    status: LeaseStatus = Field(LeaseStatus.ACTIVE)
    ttl_ms: int = Field(30_000, ge=1, description="租约 TTL（毫秒）")
    acquired_at: float = Field(default_factory=time.time)
    last_heartbeat: float = Field(default_factory=time.time)
    released_at: float = Field(0.0)

    @property
    def is_expired(self) -> bool:
        if self.status != LeaseStatus.ACTIVE:
            return False
        return (time.time() - self.last_heartbeat) * 1000 > self.ttl_ms

    def heartbeat(self) -> bool:
        """续约。返回 False 表示租约已过期，无法续约。"""
        if self.is_expired:
            self.status = LeaseStatus.EXPIRED
            return False
        self.last_heartbeat = time.time()
        return True

    def release(self) -> None:
        self.status = LeaseStatus.RELEASED
        self.released_at = time.time()


# ─── Artifact（内容寻址） ──────────────────────────────


class Artifact(BaseModel):
    """内容寻址产物：hash 命名，支持回放/重放/替换 worker。"""
    content_hash: str = Field(..., description="SHA-256 内容哈希")
    task_id: str = ""
    worker_id: str = ""
    kind: str = "generic"
    content: str = Field("", description="实际内容（文本类）")
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: float = Field(default_factory=time.time)

    @staticmethod
    def compute_hash(content: str) -> str:
        return hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]

    @classmethod
    def create(
        cls,
        content: str,
        task_id: str = "",
        worker_id: str = "",
        kind: str = "generic",
        **metadata: Any,
    ) -> "Artifact":
        return cls(
            content_hash=cls.compute_hash(content),
            task_id=task_id,
            worker_id=worker_id,
            kind=kind,
            content=content,
            metadata=metadata,
        )


# ─── 冲突仲裁 ──────────────────────────────────────────


class ConflictRecord(BaseModel):
    """冲突记录：同一对象出现不一致结论时生成。"""
    conflict_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:10])
    object_id: str = Field(..., description="冲突对象 ID（如 claim_id）")
    object_type: str = Field("claim")
    positions: list[dict[str, Any]] = Field(
        default_factory=list,
        description="各方立场：[{worker_id, artifact_hash, conclusion, confidence}]",
    )
    arbiter_task_id: str = Field("", description="仲裁任务 ID")
    resolution: ConflictResolution = Field(ConflictResolution.UNRESOLVED)
    resolution_detail: str = Field("")
    escalated_to_hitl: bool = False
    created_at: float = Field(default_factory=time.time)
    resolved_at: float = Field(0.0)


# ─── 预算 ──────────────────────────────────────────────


class GlobalBudget(BaseModel):
    """全局预算。"""
    max_tokens: int = Field(1_000_000, ge=0)
    max_time_ms: int = Field(3_600_000 * 8, ge=0)  # 8 小时
    max_cost: float = Field(100.0, ge=0)
    used_tokens: int = 0
    used_time_ms: int = 0
    used_cost: float = 0.0
    paused_tasks: list[str] = Field(default_factory=list)

    @property
    def exhausted(self) -> bool:
        return (
            self.used_tokens >= self.max_tokens
            or self.used_cost >= self.max_cost
        )

    @property
    def token_utilization(self) -> float:
        return self.used_tokens / max(self.max_tokens, 1)

    @property
    def cost_utilization(self) -> float:
        return self.used_cost / max(self.max_cost, 1)


# ─── 任务拆解粒度 ──────────────────────────────────────


class DecompositionHint(BaseModel):
    """
    拆解粒度判定公式：
    - 拆太细 → 调度开销爆炸（每个任务至少 1 次调度决策 + 1 次租约获取）
    - 拆太粗 → 并行不了、失败重跑代价大

    判定公式（经验）：
      optimal_task_tokens ∈ [500, 5000]   # 一次模型调用能完成的量
      parallel_benefit = independent_branches / total_tasks
      retry_cost_ratio = task_work / total_work

    规则：
      - parallel_benefit < 0.3 → 不拆（无并行收益）
      - task_work / total_work > 0.5 → 拆太粗
      - total_tasks > 20 → 拆太细
    """
    total_estimated_tokens: int = 0
    estimated_independent_branches: int = 1
    total_tasks: int = 1

    @property
    def parallel_benefit(self) -> float:
        return self.estimated_independent_branches / max(self.total_tasks, 1)

    @property
    def granularity_score(self) -> float:
        """0-1，越高越好。0.5-0.8 是理想区间。"""
        ideal_tokens = 2000
        token_score = max(
            0, 1 - abs(self.total_estimated_tokens / max(self.total_tasks, 1) - ideal_tokens) / ideal_tokens
        )
        parallel_score = min(1.0, self.parallel_benefit * 2)
        count_score = max(0, 1 - abs(self.total_tasks - 8) / 20)
        return (token_score + parallel_score + count_score) / 3

    @property
    def recommendation(self) -> str:
        if self.total_tasks < 3:
            return "不拆（任务数 <3，编排开销无收益）"
        if self.total_tasks > 20:
            return "拆太细（调度开销爆炸），合并同类任务"
        if self.parallel_benefit < 0.3:
            return "不拆（无并行收益，强顺序依赖）"
        task_tokens = self.total_estimated_tokens / max(self.total_tasks, 1)
        if task_tokens > 5000:
            return "拆太粗（单任务超一次模型调用），继续细分"
        if task_tokens < 500:
            return "拆太细（单任务太小），合并到 500-5000 token"
        return "粒度合适"
