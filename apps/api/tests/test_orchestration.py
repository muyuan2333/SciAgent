"""A9 编排接入测试：DAG 拓扑、依赖阻塞、跳过诚实性、HITL、事件契约、整链路落库。

刻意不依赖网络与模型：
- 检索用注入的 fake search（结构与会话真实返回一致）
- 模型不配置（节点自动降级为「元数据可核性」，并如实标注，不做假语义校验）
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

from apps.api.audit import AuditLog
from apps.api.db import SqliteDatabase
from apps.api.events import ALL_EVENT_TYPES, EventBus
from apps.api.orchestration.context import NodeResult, RunContext
from apps.api.orchestration.executor import OrchestratorExecutor, pick_template
from apps.api.orchestration.graph import GraphError, TaskGraph, topo_order
from apps.api.orchestration.decompose import LLMSupervisor
from apps.api.orchestration.nodes import arbitrate, extend, memory, search
from apps.api.orchestration.vendor import (
    CapabilityRegistry, Dispatcher, Supervisor, Task, TaskKind, TaskStatus,
)
from apps.api.schema import initialize_all
from apps.api.security import Principal
from apps.api.services.runs import RunService


def fake_search(query: str, limit: int = 5) -> dict:
    """两条命中：一条有 DOI（可溯源），一条没有（不可溯源）——用来验证统计与自纠正。"""
    return {
        "query": query,
        "per_source": {"crossref": 2, "arxiv": 0, "pubmed": 0},
        "count": 2,
        "errors": {"arxiv": "DNS 解析失败（测试桩）", "pubmed": "DNS 解析失败（测试桩）"},
        "results": [
            {"source": "crossref", "id": "10.1000/a", "title": "Perovskite stability under humidity",
             "authors": ["A. Lee"], "year": "2023", "venue": "Solar RRL",
             "abstract": "x" * 200, "doi": "10.1000/a", "url": "https://doi.org/10.1000/a",
             "confidence": 0.9},
            {"source": "crossref", "id": "10.1000/b", "title": "Degradation pathways in MAPbI3",
             "authors": ["B. Kim"], "year": "2021", "venue": "Joule",
             "abstract": "", "doi": "", "url": "", "confidence": 0.55},
        ],
    }


class FakeRuns:
    """只记录产物登记，验证「产物真的登记进 artifacts 表」这一契约点。"""

    def __init__(self) -> None:
        self.registered: list[dict] = []

    def register_artifact(self, tenant_id, run_id, name, path, size_bytes=0, sha256=None):
        self.registered.append({"tenant_id": tenant_id, "run_id": run_id,
                                "name": name, "path": path, "size": size_bytes})
        return {"name": name}


def make_ctx(events: list, **overrides) -> RunContext:
    ctx = RunContext(
        run_id=overrides.pop("run_id", "run_test"),
        tenant_id="tenant-1",
        goal=overrides.pop("goal", "钙钛矿太阳能电池稳定性"),
        search_fn=overrides.pop("search_fn", fake_search),
        runs=overrides.pop("runs", FakeRuns()),
        emit=lambda etype, node, payload, event_key=None: events.append(
            (etype, node, payload, event_key)),
    )
    for k, v in overrides.items():
        setattr(ctx, k, v)
    return ctx


def make_registry() -> CapabilityRegistry:
    registry = CapabilityRegistry()
    registry.load_roster()
    return registry


class TestTopology(unittest.TestCase):
    def test_topo_order_respects_dependencies(self):
        a = Task(kind=TaskKind.SEARCH, title="a")
        b = Task(kind=TaskKind.READ, title="b", depends_on=[a.task_id])
        c = Task(kind=TaskKind.WRITE, title="c", depends_on=[b.task_id])
        self.assertEqual([t.task_id for t in topo_order([c, a, b])],
                         [a.task_id, b.task_id, c.task_id])

    def test_cycle_raises(self):
        a = Task(kind=TaskKind.SEARCH, title="a")
        b = Task(kind=TaskKind.READ, title="b", depends_on=[a.task_id])
        a.depends_on = [b.task_id]
        with self.assertRaises(GraphError):
            topo_order([a, b])

    def test_unknown_dependency_raises(self):
        a = Task(kind=TaskKind.SEARCH, title="a", depends_on=["does_not_exist"])
        with self.assertRaises(GraphError):
            topo_order([a])


class TestExecutionSemantics(unittest.TestCase):
    def test_failed_upstream_blocks_downstream_with_specific_reason(self):
        events: list = []
        ctx = make_ctx(events)
        bad = Task(kind=TaskKind.SEARCH, title="会失败的检索")
        after = Task(kind=TaskKind.WRITE, title="下游撰写", depends_on=[bad.task_id])

        def boom(task, ctx):
            raise RuntimeError("检索服务 502")

        graph = TaskGraph([bad, after], ctx, nodes={"search": boom, "write": lambda t, c: NodeResult()},
                          max_attempts=1)
        result = graph.run()

        self.assertEqual(result.status, "failed")
        self.assertIn(bad.task_id, result.failed)
        self.assertIn(after.task_id, result.blocked)
        reason = result.blocked[after.task_id]
        self.assertIn(bad.task_id, reason)          # 必须指名上游
        self.assertIn("502", reason)                # 必须带具体原因
        self.assertNotIn("无法分配", reason)

    def test_skipped_node_is_marked_not_fabricated(self):
        """节点自报 skipped 时，事件与汇总都必须如实标记，且不得产生任何产物。"""
        events: list = []
        ctx = make_ctx(events)
        task = Task(kind=TaskKind.MEMORY, title="入库")

        def _skipped(task, ctx):
            return NodeResult(ok=True, summary="跳过", skipped=True,
                              skip_reason="知识库不可用（测试注入）")

        result = TaskGraph([task], ctx, nodes={"memory": _skipped}, max_attempts=1).run()

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.skipped, [task.task_id])
        finished = [p for (t, n, p, _) in events if t == "node.finished"][0]
        self.assertTrue(finished["skipped"])
        self.assertIn("知识库不可用", finished["skip_reason"])
        self.assertEqual(result.artifacts, [])

    def test_hitl_reject_stops_remaining_tasks(self):
        events: list = []
        ctx = make_ctx(events)
        first = Task(kind=TaskKind.SEARCH, title="检索")
        gate_task = Task(kind=TaskKind.COMPUTE, title="统计", depends_on=[first.task_id])
        tail = Task(kind=TaskKind.WRITE, title="撰写", depends_on=[gate_task.task_id])

        graph = TaskGraph([first, gate_task, tail], ctx,
                          hitl_gate=lambda kind, task, ctx: False, max_attempts=1)
        result = graph.run()

        self.assertEqual(result.status, "rejected")
        self.assertEqual(result.executed, [first.task_id])
        cancelled = [p for (t, n, p, _) in events
                     if t == "task.state" and p.get("state") == "cancelled"]
        self.assertTrue(cancelled)
        self.assertIn(tail.task_id, [p["task_id"] for p in cancelled])

    def test_all_emitted_events_use_frozen_contract_types(self):
        events: list = []
        ctx = make_ctx(events)
        tasks, _ = Supervisor(use_mock=True).decompose({"goal": "perovskite stability"})
        TaskGraph(tasks, ctx, dispatcher=Dispatcher(make_registry()), max_attempts=1).run()

        self.assertTrue(events)
        for etype, node, _payload, _key in events:
            self.assertIn(etype, ALL_EVENT_TYPES, f"非法事件类型：{etype}")
            self.assertTrue(node.startswith("a9."), f"节点名未带 a9 前缀：{node}")

    def test_dispatch_records_selected_worker_and_reason(self):
        events: list = []
        ctx = make_ctx(events)
        tasks, _ = Supervisor(use_mock=True).decompose({"goal": "perovskite stability"})
        TaskGraph(tasks, ctx, dispatcher=Dispatcher(make_registry()), max_attempts=1).run()

        dispatched = [p for (t, n, p, _) in events
                      if t == "task.state" and p.get("state") == "dispatched"]
        self.assertEqual(len(dispatched), len(tasks))
        for payload in dispatched:
            self.assertTrue(payload["assignee"])
            self.assertTrue(payload["selection_reason"])
            self.assertTrue(payload["candidates"])       # 可解释：给出候选与打分


class TestNodeOutputs(unittest.TestCase):
    def test_full_run_without_llm_is_honest(self):
        events: list = []
        runs = FakeRuns()
        ctx = make_ctx(events, runs=runs)
        tasks, _ = Supervisor(use_mock=True).decompose(
            {"goal": "钙钛矿太阳能电池稳定性"}, template="default")
        result = TaskGraph(tasks, ctx, dispatcher=Dispatcher(make_registry()),
                           max_attempts=1).run()

        self.assertEqual(result.status, "completed")
        # 统计必须来自真实命中，而不是编的
        self.assertEqual(ctx.results["n_evidence"], 2)
        self.assertEqual(ctx.results["n_traceable"], 1)
        self.assertAlmostEqual(ctx.results["traceable_ratio"], 0.5, places=3)
        self.assertEqual(ctx.results["by_source"], {"crossref": 2})
        # 没有模型 → 不许有论断
        self.assertEqual(ctx.claims, [])
        # 三个产物都登记了
        self.assertEqual(sorted(a["name"] for a in runs.registered),
                         ["analysis.json", "references.bib", "review.md"])
        # 检索失败源要如实上报
        issues = [p for (t, n, p, _) in events if t == "format.issue"]
        self.assertTrue(any("DNS" in str(p.get("message", "")) or "arxiv" in str(p.get("source", ""))
                            for p in issues))

    def test_write_uses_real_stats_even_without_compute_node(self):
        """综述类模板没有 compute 节点：正文数字仍须与证据池一致（曾出现「命中 0 条 + 20 条参考文献」）。"""
        import shutil

        from apps.api.orchestration.nodes import write
        from apps.api.services.llm import artifacts_dir

        rid = "run_write_stats_check"
        ctx = make_ctx([], run_id=rid)
        ctx.evidence = fake_search("x")["results"]
        try:
            result = write(None, ctx)
            self.assertFalse(result.skipped)
            target = artifacts_dir() / rid / "review.md"
            text = target.read_text(encoding="utf-8")
            self.assertIn("命中 2 条", text)
            self.assertNotIn("命中 0 条", text)
            self.assertIn("参考文献", text)
        finally:
            shutil.rmtree(artifacts_dir() / rid, ignore_errors=True)

    def test_review_flags_untraceable_citation(self):
        events: list = []
        ctx = make_ctx(events)
        tasks, _ = Supervisor(use_mock=True).decompose(
            {"goal": "钙钛矿太阳能电池稳定性"}, template="default")
        tasks = OrchestratorExecutor._prepare_tasks(tasks)
        kinds = [getattr(t.kind, "value", t.kind) for t in tasks]
        self.assertEqual(kinds[-2:], ["arbitrate", "review"])
        TaskGraph(tasks, ctx, dispatcher=Dispatcher(make_registry()), max_attempts=1).run()

        self.assertIn("review_report.json", ctx.artifacts, "必须生成 review_report.json")
        review = [p for (t, n, p, _) in events
                  if n == "a9.review" and t == "format.issue"]
        self.assertTrue(any("既无 DOI 也无 URL" in p["message"] for p in review))

    def test_prepare_tasks_adds_write_and_cite_when_planner_omits_them(self):
        """模型拆解常只拆出 read/review 而漏掉 write——「分析完没有报告」等于没做事。
        `_prepare_tasks` 必须补齐 write+cite，且 review 收尾、依赖合法（不成环）。"""
        root = "root1"
        r1 = Task(root_id=root, kind=TaskKind.READ, title="解析文档", description="读取上传文档")
        r2 = Task(root_id=root, kind=TaskKind.READ, title="提取指标",
                  description="补充提取运营指标", depends_on=[r1.task_id])
        rev = Task(root_id=root, kind=TaskKind.REVIEW, title="自纠正复核",
                   depends_on=[r2.task_id])
        prepared = OrchestratorExecutor._prepare_tasks([r1, r2, rev])

        kinds = [getattr(t.kind, "value", t.kind) for t in prepared]
        self.assertIn("write", kinds)
        self.assertIn("cite", kinds)
        self.assertEqual(kinds[-1], "review", "review 必须收尾（复核最终产物）")
        self.assertLess(kinds.index("write"), kinds.index("cite"))
        topo_order(prepared)                       # 依赖合法、无环（不抛错即为通过）
        write_task = next(t for t in prepared if getattr(t.kind, "value", t.kind) == "write")
        self.assertIn(r2.task_id, write_task.depends_on, "write 必须依赖上游读取任务")


class TestMemoryAndExtend(unittest.TestCase):
    """memory 真入库（可重跑去重）、extend 真做二次检索（新增 0 也如实上报）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "kb.db"))
        initialize_all(self.db)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _ctx(self, search_fn=fake_search, evidence=None):
        ctx = RunContext(run_id="run_kb", tenant_id="tenant-kb", goal="钙钛矿稳定性",
                         db=self.db, search_fn=search_fn,
                         emit=lambda *a: None)
        if evidence is not None:
            ctx.evidence = evidence
        else:
            ctx.evidence = fake_search("x")["results"]
        return ctx

    def test_memory_ingests_then_dedupes(self):
        ctx = self._ctx()
        first = memory(None, ctx)
        self.assertFalse(first.skipped, first.skip_reason)
        self.assertEqual(first.data["ingested"], 2)

        second = memory(None, ctx)
        self.assertEqual(second.data["ingested"], 0)
        self.assertEqual(second.data["duplicates"], 2)

        rows = self.db.query("SELECT COUNT(*) AS c FROM kb_items WHERE tenant_id=?", ("tenant-kb",))
        self.assertEqual(rows[0]["c"], 2)          # 重跑不会重复入库
        coll = self.db.query("SELECT name FROM kb_collections WHERE tenant_id=?", ("tenant-kb",))
        self.assertEqual(len(coll), 1)             # 也不会建一堆同名集合

    def test_extend_snowballs_and_reports_added(self):
        calls: list[str] = []

        def search(query, n=5):
            calls.append(query)
            return {"per_source": {"arxiv": 1}, "errors": {}, "results": [
                {"source": "arxiv", "id": "2401.1", "title": "Humidity induced degradation review",
                 "authors": ["C. Wu"], "year": "2024", "venue": "arXiv",
                 "abstract": "", "doi": "", "url": "https://arxiv.org/abs/2401.1",
                 "confidence": 0.75}]}

        ctx = self._ctx(search_fn=search)
        result = extend(None, ctx)

        self.assertEqual(result.data["added"], 1)
        self.assertEqual(len(ctx.evidence), 3)
        self.assertTrue(calls)
        self.assertIn("humidity", calls[0].lower())   # 检索式来自种子标题的高频词

    def test_extend_without_seed_is_honest(self):
        ctx = self._ctx(evidence=[])
        result = extend(None, ctx)
        self.assertEqual(result.data["added"], 0)
        self.assertIn("无种子", result.summary)


class _FakeLLM:
    """够用的模型桩：只实现 LLMSupervisor 用到的 chat()。"""

    def __init__(self, reply, model: str = "fake-model") -> None:
        self.reply = reply
        self.model = model

    def chat(self, messages, max_tokens: int = 900) -> str:
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


class TestLLMDecompose(unittest.TestCase):
    """模型拆解：真 JSON 就用模型结果，任何不可用都回落离线模板并且**如实标注**。"""

    def test_model_json_becomes_dag(self):
        reply = json.dumps({
            "tasks": [
                {"index": 0, "kind": "search", "title": "多源检索", "depends_on": [], "rq": "RQ-01"},
                {"index": 1, "kind": "read", "title": "精读", "depends_on": [0], "rq": "RQ-06"},
                {"index": 2, "kind": "write", "title": "撰写", "depends_on": [1], "rq": "RQ-09"},
            ],
            "estimated_total_tokens": 6000,
        }, ensure_ascii=False)
        supervisor = LLMSupervisor(_FakeLLM(reply))
        tasks, hint = supervisor.decompose({"goal": "钙钛矿稳定性"})

        self.assertEqual(supervisor.last_mode, "llm")
        self.assertEqual([t.kind.value for t in tasks], ["search", "read", "write"])
        self.assertEqual(tasks[1].depends_on, [tasks[0].task_id])
        self.assertEqual(hint.total_tasks, 3)

    def test_garbage_reply_falls_back_and_reports_reason(self):
        fallbacks: list[str] = []
        supervisor = LLMSupervisor(_FakeLLM("这个需求我理解不了，建议你换个问法。"),
                                   on_fallback=fallbacks.append)
        tasks, _ = supervisor.decompose({"goal": "x"}, template="default")

        self.assertEqual(supervisor.last_mode, "offline")
        self.assertEqual(len(tasks), 6)                 # default 离线模板
        self.assertTrue(fallbacks)
        self.assertTrue(supervisor.last_error)

    def test_unknown_kind_falls_back(self):
        reply = json.dumps({"tasks": [
            {"index": 0, "kind": "teleport", "title": "不存在的类型", "depends_on": []},
            {"index": 1, "kind": "write", "title": "写", "depends_on": [0]}]})
        supervisor = LLMSupervisor(_FakeLLM(reply))
        supervisor.decompose({"goal": "x"})
        self.assertEqual(supervisor.last_mode, "offline")

    def test_too_many_tasks_falls_back(self):
        reply = json.dumps({"tasks": [
            {"index": i, "kind": "search", "title": f"任务{i}", "depends_on": []}
            for i in range(20)]})
        supervisor = LLMSupervisor(_FakeLLM(reply))
        tasks, _ = supervisor.decompose({"goal": "x"})

        self.assertEqual(supervisor.last_mode, "offline")
        self.assertIn("超过", supervisor.last_error)
        self.assertLessEqual(len(tasks), 8)

    def test_llm_exception_falls_back(self):
        supervisor = LLMSupervisor(_FakeLLM(RuntimeError("模型 502")))
        tasks, _ = supervisor.decompose({"goal": "x"})
        self.assertEqual(supervisor.last_mode, "offline")
        self.assertIn("502", supervisor.last_error)
        self.assertTrue(tasks)


class TestArbitrate(unittest.TestCase):
    """同一 DOI 多源元数据打架：必须留痕裁决，不能静默择一。"""

    def _search_with(self, events, second_confidence: float):
        ctx = make_ctx(events)
        ctx.search_fn = lambda q, n=5: {
            "per_source": {"crossref": 1, "pubmed": 1}, "errors": {},
            "results": [
                {"source": "crossref", "id": "10.1/x", "title": "Stability of perovskites",
                 "authors": ["A. Lee"], "year": "2023", "venue": "Joule",
                 "abstract": "x" * 200, "doi": "10.1/x", "url": "", "confidence": 0.90},
                {"source": "pubmed", "id": "99887", "title": "Perovskite stability study",
                 "authors": ["B. Kim"], "year": "2022", "venue": "Nature",
                 "abstract": "y" * 200, "doi": "10.1/x", "url": "", "confidence": second_confidence},
            ]}
        search(None, ctx)
        return ctx

    def test_conflict_is_recorded_then_resolved(self):
        events: list = []
        ctx = self._search_with(events, 0.55)

        self.assertIsNotNone(ctx.blackboard, "冲突必须登记到 A9 Blackboard")
        unresolved = ctx.blackboard.get_unresolved_conflicts()
        self.assertEqual(len(unresolved), 1)
        self.assertEqual(unresolved[0].object_id, "10.1/x")

        result = arbitrate(None, ctx)

        self.assertEqual(result.data["conflicts"], 1)
        self.assertEqual(result.data["resolved"], 1)
        self.assertEqual(result.data["escalated"], 0)
        self.assertEqual(ctx.blackboard.get_unresolved_conflicts(), [])
        decision = result.data["decisions"][0]
        self.assertIn("stability of perovskites", decision["verdict"].lower())
        self.assertGreaterEqual(decision["confidence"], 0.7)
        self.assertFalse(decision["escalated_to_hitl"])
        # 留痕：仲裁产物进了 Blackboard
        self.assertTrue(ctx.blackboard.get_by_kind("arbitration"))

    def test_narrow_margin_escalates_to_hitl(self):
        events: list = []
        ctx = self._search_with(events, 0.885)

        result = arbitrate(None, ctx)

        self.assertEqual(result.data["escalated"], 1)
        self.assertTrue(result.data["decisions"][0]["escalated_to_hitl"])
        issues = [p for (t, n, p, _) in events if t == "format.issue" and n == "a9.arbitrate"]
        self.assertTrue(any("升级人工" in p.get("message", "") for p in issues))

    def test_no_conflict_reports_no_subject(self):
        events: list = []
        ctx = make_ctx(events)
        ctx.evidence = fake_search("x")["results"]     # 两个不同 DOI，不构成冲突
        result = arbitrate(None, ctx)
        self.assertEqual(result.data["conflicts"], 0)
        self.assertIn("无未决冲突", result.summary)


class TestDispatchAdapterWithRealTask(unittest.TestCase):
    """回归：适配器必须能吃真实的 A9 Task（枚举字段），而不是只吃字符串。"""

    def test_enum_fields_map_to_a3_columns(self):
        from apps.api.services.dispatch_adapter import from_a9, to_a9

        task = Task(kind=TaskKind.SEARCH, title="检索钙钛矿", rq="RQ-01")
        row = from_a9(task, tenant_id="t1", run_id="r1")
        self.assertEqual(row["state"], "pending")      # TaskStatus.PENDING
        self.assertEqual(row["type"], "search")        # TaskKind.SEARCH

        task.status = TaskStatus.READY
        self.assertEqual(from_a9(task, "t1")["state"], "ready")

        task.status = TaskStatus.COMPLETED
        self.assertEqual(from_a9(task, "t1")["state"], "done")
        self.assertEqual(to_a9(from_a9(task, "t1"))["status"], "completed")


class TestExecutorEndToEnd(unittest.TestCase):
    """真数据库：queued → A9 拆解落库 → 执行 → completed + 事件 + 产物。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "a9.db"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.runs = RunService(self.db, self.bus, self.audit)
        self.principal = Principal(tenant_id="tenant-a9", user_id="u1", roles=("user",))
        self.executor = OrchestratorExecutor(
            self.db, self.bus, self.runs, "ci",
            llm_factory=lambda: None, search_fn=fake_search, hitl_enabled=False)

    def tearDown(self):
        self.db.close()          # Windows 下不关连接会锁住 sqlite 文件
        self.tmp.cleanup()

    def _make_run(self, goal: str) -> str:
        run = self.runs.create(self.principal, goal=goal, brief={"constraints": {}},
                               idem_key=None)
        return run["run_id"]

    def _events(self, rid: str) -> list[dict]:
        rows = self.db.query("SELECT type, node, payload_json FROM run_events "
                             "WHERE run_id=? ORDER BY event_id", (rid,))
        return [{"type": r["type"], "node": r["node"],
                 "payload": json.loads(r["payload_json"])} for r in rows]

    def test_queued_run_reaches_completed(self):
        rid = self._make_run("钙钛矿太阳能电池的湿度稳定性")
        self.executor._execute(rid, "tenant-a9", "钙钛矿太阳能电池的湿度稳定性",
                               json.dumps({"constraints": {}}))

        row = self.db.query("SELECT status, stage FROM runs WHERE run_uid=?", (rid,))[0]
        self.assertEqual(row["status"], "completed")

        tasks = self.db.query("SELECT task_uid, type, state, assignee FROM tasks WHERE run_id=?",
                              (rid,))
        self.assertEqual(len(tasks), 8)       # default 模板 6 + 补的 arbitrate + review
        self.assertTrue(all(t["state"] == "done" for t in tasks), [dict(t) for t in tasks])
        self.assertTrue(all(t["assignee"] for t in tasks))   # 每个任务都有真实派发对象

        types = [e["type"] for e in self._events(rid)]
        self.assertIn("node.finished", types)
        self.assertIn("task.state", types)
        finished = [e for e in self._events(rid) if e["type"] == "run.finished"]
        self.assertEqual(len(finished), 1)
        self.assertEqual(finished[0]["payload"]["status"], "completed")
        self.assertEqual(finished[0]["payload"]["references"], 2)

        artifacts = self.db.query("SELECT name FROM artifacts WHERE run_id=? ORDER BY name", (rid,))
        names = [a["name"] for a in artifacts]
        # 四份业务产物必须在；run_manifest.json 是复现清单，也应有
        self.assertEqual(names[:4],
                         ["analysis.json", "references.bib", "review.md", "review_report.json"])
        self.assertIn("run_manifest.json", names, names)

    def test_hitl_reject_marks_run_rejected(self):
        rid = self._make_run("钙钛矿稳定性")

        class RejectGate:
            """把人工裁决直接写进 hitl_requests，模拟用户在界面上点驳回。"""

            def __init__(self, db):
                self.db = db
                self.seen = []

            def __call__(self, kind, task, ctx):
                self.seen.append(kind)
                rows = self.db.query(
                    "SELECT request_id FROM run_events WHERE run_id=? AND type='hitl.request' "
                    "ORDER BY event_id DESC LIMIT 1", (ctx.run_id,))
                request_id = json.loads(rows[0]["payload_json"])["request_id"] if rows else ""
                if request_id:
                    self.db.execute(
                        "INSERT INTO hitl_requests(tenant_id,run_id,request_id,node,reason,"
                        "status,decision,decided_by,decided_at,created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        ("tenant-a9", ctx.run_id, request_id, kind, "参数不合适", "decided",
                         "reject", "u1", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
                self.db.execute("UPDATE runs SET status='waiting_hitl' WHERE run_uid=?", (ctx.run_id,))
                return False

        self.executor.hitl_timeout = 5
        self.executor.hitl_enabled = True          # setUp 里整体关了闸门，这个用例要开
        gate = RejectGate(self.db)
        self.executor._make_hitl_gate = lambda rid_, tid, n: gate   # 直接注入驳回闸门
        self.executor._execute(rid, "tenant-a9", "钙钛矿稳定性", "{}")

        row = self.db.query("SELECT status FROM runs WHERE run_uid=?", (rid,))[0]
        self.assertEqual(row["status"], "rejected")
        finished = [e for e in self._events(rid) if e["type"] == "run.finished"]
        self.assertEqual(finished[0]["payload"]["status"], "rejected")

    def test_literature_review_template_ingests_into_kb(self):
        goal = "写一篇钙钛矿太阳能电池稳定性综述"
        rid = self._make_run(goal)
        self.executor._execute(rid, "tenant-a9", goal, "{}")

        rows = self.db.query("SELECT type, state FROM tasks WHERE run_id=?", (rid,))
        kinds = {r["type"] for r in rows}
        self.assertIn("memory", kinds)
        self.assertIn("extend", kinds)
        self.assertIn("arbitrate", kinds)
        self.assertTrue(all(r["state"] == "done" for r in rows), [dict(r) for r in rows])

        items = self.db.query("SELECT COUNT(*) AS c FROM kb_items WHERE tenant_id=?",
                              ("tenant-a9",))
        self.assertGreaterEqual(items[0]["c"], 1)

        finished = [e for e in self._events(rid) if e["type"] == "run.finished"][0]
        self.assertEqual(finished["payload"]["status"], "completed")

    def test_executor_really_uses_model_decomposition(self):
        """模型可用时，DAG 必须是模型拆的（而不是悄悄用离线模板），并在事件里标注来源。"""
        plan_json = json.dumps({
            "tasks": [
                {"index": 0, "kind": "search", "title": "模型给的检索", "depends_on": [], "rq": "RQ-01"},
                {"index": 1, "kind": "write", "title": "模型给的撰写", "depends_on": [0], "rq": "RQ-09"},
            ],
            "estimated_total_tokens": 5000,
        }, ensure_ascii=False)

        class FakeModel:
            available = True
            model = "fake-model"

            def chat(self, messages, max_tokens: int = 900) -> str:
                prompt = " ".join(m.get("content", "") for m in messages)
                return plan_json if "拆解" in prompt else "模型正文：证据有限，结论需谨慎。"

        executor = OrchestratorExecutor(
            self.db, self.bus, self.runs, "ci",
            llm_factory=lambda: FakeModel(), search_fn=fake_search, hitl_enabled=False)
        goal = "钙钛矿稳定性"
        rid = self._make_run(goal)
        executor._execute(rid, "tenant-a9", goal, "{}")

        kinds = [r["type"] for r in self.db.query(
            "SELECT type FROM tasks WHERE run_id=? ORDER BY created_at", (rid,))]
        self.assertEqual(kinds[:2], ["search", "write"])   # 模型给的顺序与类型
        self.assertIn("arbitrate", kinds)
        self.assertIn("review", kinds)

        plan = [e for e in self._events(rid)
                if e["type"] == "stage.changed" and e["node"] == "a9.supervisor"][0]
        self.assertEqual(plan["payload"]["decompose"], "llm")

        finished = [e for e in self._events(rid) if e["type"] == "run.finished"][0]
        self.assertEqual(finished["payload"]["status"], "completed")
        self.assertTrue(finished["payload"]["llm_used"])

    def test_template_picking(self):
        self.assertEqual(pick_template("写一篇钙钛矿文献综述"), "literature_review")
        self.assertEqual(pick_template("实验数据回归建模"), "experiment_analysis")
        self.assertEqual(pick_template("perovskite stability"), "default")


if __name__ == "__main__":
    unittest.main()
