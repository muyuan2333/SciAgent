"""编排运行时上下文与结果类型（graph / nodes / executor 共用，避免循环依赖）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class RunContext:
    """一次 run 的共享黑板：节点读写同一份证据/引用/产物。

    节点之间**只通过这里传递数据**，不互相 import 也不猜测对方输出。
    """

    run_id: str
    tenant_id: str
    goal: str
    #: 工作空间归属。空串 = 默认空间；决定长期记忆的 ns_id（不同空间不串味）
    workspace_id: str = ""
    db: Any = None
    bus: Any = None
    runs: Any = None
    llm: Any = None                     # LLMClient 或 None
    memory: Any = None                  # MemoryService 或 None（跨轮复利）
    search_fn: Callable[..., dict] | None = None
    emit: Callable[[str, str, dict, str | None], None] | None = None
    constraints: dict[str, Any] = field(default_factory=dict)
    brief: dict[str, Any] = field(default_factory=dict)

    # ---- 累积状态 ----
    query: str = ""
    sub_questions: list[str] = field(default_factory=list)
    evidence: list[dict[str, Any]] = field(default_factory=list)   # 检索命中的规范化条目
    citations: list[dict[str, Any]] = field(default_factory=list)  # 可引用条目（去重后）
    claims: list[dict[str, Any]] = field(default_factory=list)     # 阅读/校验产出的论断
    results: dict[str, Any] = field(default_factory=dict)          # 计算/统计结果
    notes: list[str] = field(default_factory=list)
    artifacts: dict[str, dict[str, Any]] = field(default_factory=dict)
    search_errors: dict[str, str] = field(default_factory=dict)
    llm_used: bool = False

    # 同一 TaskKind 在 DAG 里可能出现多次（如 literature_review 有 2 个 search / 2 个 read）：
    # 用游标保证第二次执行只处理「尚未处理过」的部分，而不是把前一次结果覆盖掉。
    read_cursor: int = 0
    verified_claims: set[str] = field(default_factory=set)
    #: claim_id → {verdict, reason, mode, traceable}；write 节点靠它决定哪些结论能断言。
    #: verified_claims 只有 id、丢了判定结果，只写不读等于没校验。
    claim_verdicts: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: 本次 run 复用的长期记忆（intake 注入，write 消费）
    memories: list[dict[str, Any]] = field(default_factory=list)

    # A9 仲裁设施：同一 DOI 多源元数据不一致时，不再静默择一，而是留痕后裁决
    blackboard: Any = None
    arbiter: Any = None
    conflicts: list[dict[str, Any]] = field(default_factory=list)

    # 每个节点的产出（task_id → data），供下游节点定向取用
    node_outputs: dict[str, dict[str, Any]] = field(default_factory=dict)

    def publish(self, event_type: str, node: str, payload: dict,
                event_key: str | None = None) -> None:
        """发事件。**绝不因为事件发送失败而中断执行**（事件是投影，不是真相源）。"""
        if self.emit is None:
            return
        try:
            self.emit(event_type, node, payload, event_key)
        except Exception:
            pass

    def note(self, text: str) -> None:
        text = (text or "").strip()
        if text:
            self.notes.append(text[:400])


@dataclass
class NodeResult:
    """单个节点的执行结果。

    `skipped=True` 表示该 TaskKind 本仓库没有真实实现——**必须如实标记**，
    绝不允许用编造内容冒充产出。
    """

    ok: bool = True
    summary: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    artifacts: list[str] = field(default_factory=list)
    skipped: bool = False
    skip_reason: str = ""
    error: str = ""


@dataclass
class GraphResult:
    """整张 DAG 的执行结果。"""

    status: str = "completed"          # completed | failed | rejected | blocked
    executed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    blocked: dict[str, str] = field(default_factory=dict)   # task_id → 具体原因
    failed: dict[str, str] = field(default_factory=dict)
    artifacts: list[str] = field(default_factory=list)
    decisions: list[dict[str, Any]] = field(default_factory=list)
    note: str = ""
