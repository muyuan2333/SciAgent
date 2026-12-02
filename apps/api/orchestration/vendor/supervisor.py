"""
SciLoop Orchestrator — Supervisor（DAG 拆解）
================================================
supervisor 按 brief 生成 DAG；拆解粒度原则：一个任务 ≤ 一次模型调用能完成的量。

拆太细 → 调度开销爆炸；拆太粗 → 并行不了、失败重跑代价大。
判定公式与实测数据见 DecompositionHint。

使用书生·端砚 API 做智能拆解，也可纯离线拆解（mock 模式）。

关联需求：RQ-03（编排）
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Optional

from .models import (
    DecompositionHint,
    Task,
    TaskKind,
    TaskBudget,
    TaskStatus,
)


# ─── 离线拆解模板（mock 模式用） ────────────────────────

OFFLINE_DECOMPOSITION: dict[str, list[dict[str, Any]]] = {
    "default": [
        {"kind": "search", "title": "文献检索", "description": "检索相关文献并去重",
         "depends_on": [], "priority": 8, "rq": "RQ-01"},
        {"kind": "read", "title": "文献阅读与提取", "description": "解析全文、提取 claim 与证据",
         "depends_on": [0], "priority": 7, "rq": "RQ-06"},
        {"kind": "verify", "title": "证据校验", "description": "entailment 四分类校验",
         "depends_on": [1], "priority": 8, "rq": "RQ-06"},
        {"kind": "compute", "title": "数据分析", "description": "数据清洗与建模",
         "depends_on": [1], "priority": 6, "rq": "RQ-07"},
        {"kind": "write", "title": "撰写报告", "description": "生成结构化 Block 草稿",
         "depends_on": [2, 3], "priority": 7, "rq": "RQ-09"},
        {"kind": "cite", "title": "引用管理", "description": "插入引用、格式校验",
         "depends_on": [4], "priority": 6, "rq": "RQ-12"},
    ],
    "literature_review": [
        {"kind": "search", "title": "多源文献检索", "description": "arXiv/Crossref/OpenAlex 等多源检索",
         "depends_on": [], "priority": 9, "rq": "RQ-01"},
        {"kind": "search", "title": "补充检索", "description": "基于初始结果的滚雪球检索",
         "depends_on": [0], "priority": 7, "rq": "RQ-01"},
        {"kind": "read", "title": "摘要翻译与结构化", "description": "L1 翻译 + 结构化提取",
         "depends_on": [0], "priority": 8, "rq": "RQ-02"},
        {"kind": "read", "title": "全文精读与 claim 提取", "description": "逐篇提取 claim-evidence 对",
         "depends_on": [0, 1], "priority": 8, "rq": "RQ-06"},
        {"kind": "verify", "title": "引用真实性核验", "description": "DOI 核验 + 撤稿检查",
         "depends_on": [3], "priority": 9, "rq": "RQ-06"},
        {"kind": "memory", "title": "知识库入库", "description": "归一化入库、术语表更新",
         "depends_on": [2, 3], "priority": 6, "rq": "RQ-04"},
        {"kind": "write", "title": "综述撰写", "description": "按章节生成结构化 Block",
         "depends_on": [4, 5], "priority": 8, "rq": "RQ-09"},
        {"kind": "verify", "title": "全文校核", "description": "格式校验 + 证据链核查",
         "depends_on": [6], "priority": 8, "rq": "RQ-11"},
    ],
    "experiment_analysis": [
        {"kind": "compute", "title": "数据导入与清洗", "description": "导入实验数据、缺失值三态处理",
         "depends_on": [], "priority": 8, "rq": "RQ-07"},
        {"kind": "compute", "title": "探索性分析", "description": "统计摘要、异常检测",
         "depends_on": [0], "priority": 7, "rq": "RQ-07"},
        {"kind": "compute", "title": "建模与仿真", "description": "可复现建模、参数扫描",
         "depends_on": [1], "priority": 8, "rq": "RQ-08"},
        {"kind": "verify", "title": "模型验证", "description": "假设检验前提检查、模型诊断",
         "depends_on": [2], "priority": 8, "rq": "RQ-06"},
        {"kind": "write", "title": "结果报告", "description": "生成带 run_id 追溯的结果报告",
         "depends_on": [3], "priority": 7, "rq": "RQ-09"},
    ],
}


class Supervisor:
    """
    任务拆解 Supervisor。

    两种模式：
    1. LLM 模式：调用书生 API 做智能拆解（brief → DAG）
    2. Mock 模式：使用离线模板拆解（不需要 API）

    拆解粒度判定：DecompositionHint
    """

    def __init__(
        self,
        api_key: str = "",
        base_url: str = "https://discovery-api.intern-ai.org.cn/v1",
        model: str = "qwen3.8-27b",
        use_mock: bool = False,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url
        self.model = model
        self.use_mock = use_mock or not api_key
        self._client = None

    def _get_client(self):
        """延迟初始化 LLM 客户端。"""
        if self._client is not None:
            return self._client
        if self.use_mock:
            return None

        try:
            import sys
            import os
            # 尝试导入 intern_client（如果在路径中）
            from intern_client import InternClient
            self._client = InternClient(self.api_key, model=self.model)
            return self._client
        except ImportError:
            # 回退到 mock
            self.use_mock = True
            return None

    def decompose(
        self,
        brief: dict[str, Any],
        template: str = "default",
    ) -> tuple[list[Task], DecompositionHint]:
        """
        将 brief 拆解为 Task DAG。

        Args:
            brief: 任务描述/研究简报
            template: 离线模板名称（mock 模式用）

        Returns:
            (tasks, hint) — 任务列表和拆解粒度评估
        """
        if self.use_mock:
            return self._decompose_offline(brief, template)
        return self._decompose_llm(brief)

    def _decompose_offline(
        self,
        brief: dict[str, Any],
        template: str = "default",
    ) -> tuple[list[Task], DecompositionHint]:
        """离线模板拆解。"""
        spec = OFFLINE_DECOMPOSITION.get(template, OFFLINE_DECOMPOSITION["default"])

        # 创建任务
        tasks: list[Task] = []
        id_map: dict[int, str] = {}  # spec index -> task_id

        root_id = f"root_{int(time.time())}"

        for i, s in enumerate(spec):
            task = Task(
                root_id=root_id,
                kind=TaskKind(s["kind"]),
                title=s["title"],
                description=s["description"],
                priority=s.get("priority", 5),
                rq=s.get("rq", ""),
                budget=TaskBudget(max_attempts=3),
            )
            tasks.append(task)
            id_map[i] = task.task_id

        # 解析依赖（spec 里用索引表示）
        for i, s in enumerate(spec):
            dep_indices = s.get("depends_on", [])
            tasks[i].depends_on = [id_map[d] for d in dep_indices if d in id_map]

        # 标记无依赖的任务为 READY
        for t in tasks:
            if not t.depends_on:
                t.status = TaskStatus.READY

        # 评估拆解粒度
        hint = DecompositionHint(
            total_estimated_tokens=len(tasks) * 2000,
            estimated_independent_branches=self._count_branches(tasks),
            total_tasks=len(tasks),
        )

        return tasks, hint

    def _decompose_llm(
        self,
        brief: dict[str, Any],
    ) -> tuple[list[Task], DecompositionHint]:
        """
        使用书生 API 做智能拆解。
        prompt 遵循「输出结构化 JSON」规范。
        """
        client = self._get_client()
        if not client:
            return self._decompose_offline(brief)

        prompt = self._build_decompose_prompt(brief)

        try:
            resp = client.chat(
                [{"role": "user", "content": prompt}],
                model=self.model,
                max_tokens=2048,
                temperature=0.2,
            )
            text = resp.content.strip()
            # 提取 JSON
            data = self._extract_json(text)
            tasks = self._tasks_from_json(data, brief)
            hint = DecompositionHint(
                total_estimated_tokens=data.get("estimated_total_tokens", len(tasks) * 2000),
                estimated_independent_branches=self._count_branches(tasks),
                total_tasks=len(tasks),
            )
            return tasks, hint
        except Exception as e:
            # LLM 失败 → 回退到离线模板
            return self._decompose_offline(brief)

    def _build_decompose_prompt(self, brief: dict[str, Any]) -> str:
        return f"""你是科研任务编排专家。请将以下科研任务拆解为可并行的 DAG 任务列表。

## 任务简报
{json.dumps(brief, ensure_ascii=False, indent=2)}

## 拆解要求
1. 每个任务 ≤ 一次模型调用能完成的量（500-5000 token）
2. 尽量识别可并行的分支
3. 明确任务间依赖关系
4. 每个任务关联 RQ 编号

## 输出格式（只输出 JSON，不要代码块）
{{
  "tasks": [
    {{
      "index": 0,
      "kind": "search|read|verify|compute|write|cite|memory|plan",
      "title": "任务标题",
      "description": "详细描述",
      "depends_on": [前置任务的 index],
      "priority": 1-10,
      "rq": "RQ-xx"
    }}
  ],
  "estimated_total_tokens": 12000
}}"""

    @staticmethod
    def _extract_json(text: str) -> dict[str, Any]:
        """从 LLM 输出提取 JSON。"""
        text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            m = re.search(r"\{.*\}", text, re.S)
            if m:
                return json.loads(m.group(0))
            raise ValueError(f"无法从 LLM 输出提取 JSON: {text[:200]}")

    def _tasks_from_json(
        self,
        data: dict[str, Any],
        brief: dict[str, Any],
    ) -> list[Task]:
        """从 JSON 数据构造 Task 列表。"""
        task_specs = data.get("tasks", [])
        root_id = f"root_{int(time.time())}"
        tasks: list[Task] = []
        id_map: dict[int, str] = {}

        for spec in task_specs:
            idx = spec.get("index", len(tasks))
            task = Task(
                root_id=root_id,
                kind=TaskKind(spec.get("kind", "write")),
                title=spec.get("title", f"任务 {idx}"),
                description=spec.get("description", ""),
                priority=spec.get("priority", 5),
                rq=spec.get("rq", ""),
            )
            tasks.append(task)
            id_map[idx] = task.task_id

        for i, spec in enumerate(task_specs):
            dep_indices = spec.get("depends_on", [])
            tasks[i].depends_on = [id_map[d] for d in dep_indices if d in id_map]

        for t in tasks:
            if not t.depends_on:
                t.status = TaskStatus.READY

        return tasks

    @staticmethod
    def _count_branches(tasks: list[Task]) -> int:
        """估算独立分支数（简化：根任务数 + 最大并行宽度）。"""
        roots = [t for t in tasks if not t.depends_on]
        # 简单估算：按层计算最大宽度
        depth_map: dict[str, int] = {}
        for t in tasks:
            if not t.depends_on:
                depth_map[t.task_id] = 0
            else:
                depth_map[t.task_id] = 1 + max(
                    depth_map.get(d, 0) for d in t.depends_on
                )
        if not depth_map:
            return 1
        from collections import Counter
        depth_counts = Counter(depth_map.values())
        max_width = max(depth_counts.values())
        return max(len(roots), max_width)


def should_use_multi_agent(
    num_tasks: int,
    parallel_benefit: float,
    has_sequential_deps: bool = False,
    debugging: bool = False,
) -> tuple[bool, str]:
    """
    单/多智能体的判据。

    明确写出何时**不启用**多智能体：
    - 任务数 < 3
    - 无并行收益
    - 强顺序依赖
    - 调试期

    Returns:
        (use_multi, reason)
    """
    if debugging:
        return False, "调试期不启用多智能体（复杂度高，不易定位问题）"

    if num_tasks < 3:
        return False, f"任务数 {num_tasks} < 3，编排开销无收益"

    if parallel_benefit < 0.3:
        return False, (
            f"并行收益 {parallel_benefit:.2f} < 0.3，"
            f"无并行收益，用单 agent 顺序执行更高效"
        )

    if has_sequential_deps and num_tasks < 5:
        return False, (
            f"强顺序依赖且任务数 {num_tasks} < 5，"
            f"多智能体调度开销 > 并行收益"
        )

    return True, (
        f"任务数 {num_tasks} ≥ 3，并行收益 {parallel_benefit:.2f} ≥ 0.3，"
        f"适合多智能体并行"
    )
