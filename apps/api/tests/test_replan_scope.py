"""节点级回边（「验不过只重做推导链」）测试。

以前的回边是整趟 DAG 重跑：连 search / read 都会再打一遍外部源。
本轮改为按 TaskKind 复用证据类节点、只重做推导类节点，并沿依赖闭包传播。

覆盖：scope 计算、闭包传播、退化保护、topo_order 的 external 语义、
子集 TaskGraph 真执行、Dispatcher 能看到复用节点、_maybe_replan 接线。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("SCILOOP_ENV", "ci")
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from apps.api.db import SqliteDatabase  # noqa: E402
from apps.api.orchestration.context import GraphResult, NodeResult, RunContext  # noqa: E402
from apps.api.orchestration.executor import OrchestratorExecutor  # noqa: E402
from apps.api.orchestration.graph import GraphError, TaskGraph, topo_order  # noqa: E402
from apps.api.orchestration.vendor import Task, TaskKind  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402

KINDS = ("plan", "search", "read", "verify", "compute", "write", "cite",
         "extend", "arbitrate", "memory", "review")


def _task(kind: str, tid: str, deps=()) -> Task:
    return Task(task_id=tid, kind=TaskKind(kind), depends_on=list(deps), title=tid)


def _typical() -> list[Task]:
    return [
        _task("search", "t0"),
        _task("read", "t1", ["t0"]),
        _task("verify", "t2", ["t1"]),
        _task("compute", "t3", ["t1"]),
        _task("write", "t4", ["t2", "t3"]),
        _task("cite", "t5", ["t4"]),
        _task("arbitrate", "t6", ["t5"]),
        _task("review", "t7", ["t6"]),
    ]


def _nodes(executed: list[str]) -> dict:
    def make(kind):
        def fn(task, ctx):
            executed.append(task.task_id)
            return NodeResult(summary=f"{kind} ok", data={"kind": kind})
        return fn
    return {k: make(k) for k in KINDS}


# ============================================================ scope 计算
class ScopeTest(unittest.TestCase):
    def test_reuses_evidence_nodes_and_reruns_derived(self):
        rerun, kept, meta = OrchestratorExecutor._replan_scope(_typical())
        self.assertEqual(meta["mode"], "node_scoped")
        self.assertEqual(set(kept), {"t0", "t1"})
        self.assertEqual({t.task_id for t in rerun},
                         {"t2", "t3", "t4", "t5", "t6", "t7"})
        self.assertEqual(meta["kept_kinds"], ["read", "search"])
        self.assertEqual(meta["rerun_count"], 6)
        self.assertEqual(meta["kept_count"], 2)

    def test_reusable_node_depending_on_rerun_is_pulled_in(self):
        # extend 本是复用类，但它依赖 verify（重做节点）：必须一起重做，
        # 否则它拿的是上一轮旧推导，却挂在新结果后面。
        tasks = [
            _task("search", "s0"),
            _task("read", "r1", ["s0"]),
            _task("verify", "v2", ["r1"]),
            _task("extend", "e3", ["v2"]),
            _task("write", "w4", ["v2", "e3"]),
        ]
        rerun, kept, _ = OrchestratorExecutor._replan_scope(tasks)
        self.assertIn("e3", {t.task_id for t in rerun})
        self.assertEqual(set(kept), {"s0", "r1"})

    def test_transitive_closure_propagates(self):
        tasks = [
            _task("search", "s0"),
            _task("read", "r1", ["s0"]),
            _task("verify", "v2", ["r1"]),
            _task("memory", "m3", ["v2"]),
            _task("memory", "m4", ["m3"]),
        ]
        rerun, kept, _ = OrchestratorExecutor._replan_scope(tasks)
        self.assertEqual({t.task_id for t in rerun}, {"v2", "m3", "m4"})
        self.assertEqual(set(kept), {"s0", "r1"})

    def test_all_reusable_falls_back_to_full_run(self):
        tasks = [_task("search", "s0"), _task("read", "r1", ["s0"])]
        rerun, kept, meta = OrchestratorExecutor._replan_scope(tasks)
        self.assertEqual(meta["mode"], "full")
        self.assertEqual([t.task_id for t in rerun], ["s0", "r1"])
        self.assertEqual(kept, frozenset())

    def test_empty_graph_falls_back_to_full_run(self):
        rerun, kept, meta = OrchestratorExecutor._replan_scope([])
        self.assertEqual(meta["mode"], "full")
        self.assertEqual(rerun, [])
        self.assertEqual(kept, frozenset())


# ============================================================ 拓扑排序
class TopoTest(unittest.TestCase):
    def test_external_dependency_is_allowed(self):
        tasks = [_task("write", "w", ["v", "c"])]
        self.assertEqual([t.task_id for t in
                          topo_order(tasks, external={"v", "c"})], ["w"])

    def test_missing_dependency_still_rejected_without_external(self):
        tasks = [_task("write", "w", ["v", "c"])]
        with self.assertRaises(GraphError):
            topo_order(tasks)

    def test_cycle_is_still_detected(self):
        tasks = [_task("write", "a", ["b"]), _task("write", "b", ["a"])]
        with self.assertRaises(GraphError):
            topo_order(tasks)


# ============================================================ 子集真执行
class SubsetRunTest(unittest.TestCase):
    def test_only_subset_nodes_execute(self):
        tasks = _typical()
        rerun, kept, _ = OrchestratorExecutor._replan_scope(tasks)
        executed: list[str] = []
        graph = TaskGraph(rerun, RunContext(run_id="r", tenant_id="t", goal="g"),
                          nodes=_nodes(executed), external_done=kept)
        result = graph.run()
        self.assertEqual(result.status, "completed")
        self.assertEqual(set(executed), {t.task_id for t in rerun})
        self.assertNotIn("t0", executed, "search 不该在回边里重打外部源")
        self.assertNotIn("t1", executed, "read 不该在回边里重读全文")

    def test_full_run_without_external_is_unchanged(self):
        tasks = _typical()
        executed: list[str] = []
        graph = TaskGraph(tasks, RunContext(run_id="r", tenant_id="t", goal="g"),
                          nodes=_nodes(executed))
        result = graph.run()
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(executed), len(tasks))

    def test_external_done_is_visible_to_dispatcher(self):
        class Disp:
            def __init__(self) -> None:
                self.seen: list[set] = []

            def dispatch(self, task, completed):
                self.seen.append(set(completed or ()))
                return SimpleNamespace(selected="w1", selection_reason="",
                                       candidates=[], blocked_reason="")

        tasks = _typical()
        rerun, kept, _ = OrchestratorExecutor._replan_scope(tasks)
        disp = Disp()
        graph = TaskGraph(rerun, RunContext(run_id="r", tenant_id="t", goal="g"),
                          dispatcher=disp, nodes=_nodes([]), external_done=kept)
        result = graph.run()
        self.assertEqual(result.status, "completed", result.blocked)
        self.assertEqual(result.blocked, {})
        self.assertTrue(disp.seen)
        self.assertTrue(kept <= disp.seen[0],
                        "复用节点必须被 Dispatcher 视为已完成依赖")


# ============================================================ _maybe_replan 接线
class MaybeReplanWiringTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "scope.sqlite3"))
        initialize_all(self.db)
        self.ex = OrchestratorExecutor.__new__(OrchestratorExecutor)
        self.ex.db = self.db
        self.ex.bus = None
        self.ex.hitl_enabled = False
        self.ex.events: list = []
        self.ex._emit = lambda *a, **k: self.ex.events.append(a)
        self._prev = os.environ.get("SCILOOP_MAX_ITERATIONS")
        os.environ["SCILOOP_MAX_ITERATIONS"] = "2"

    def tearDown(self) -> None:
        if self._prev is None:
            os.environ.pop("SCILOOP_MAX_ITERATIONS", None)
        else:
            os.environ["SCILOOP_MAX_ITERATIONS"] = self._prev
        self.db.close()
        self.tmp.cleanup()

    def _ctx(self) -> RunContext:
        ctx = RunContext(run_id="run_scope", tenant_id="t", goal="g")
        ctx.claims = [{"claim_id": "c1"}, {"claim_id": "c2"}]
        ctx.claim_verdicts = {
            "c1": {"verdict": "contradicted", "mode": "semantic"},
            "c2": {"verdict": "unsupported", "mode": "semantic"},
        }
        return ctx

    def test_replan_runs_only_derived_subset(self):
        calls: list = []

        class FakeGraph:
            def __init__(self, tasks, ctx, **kwargs):
                calls.append(([t.task_id for t in tasks],
                              frozenset(kwargs.get("external_done") or ())))
                self.ctx = ctx

            def run(self):
                return GraphResult()

        tasks = _typical()
        with mock.patch("apps.api.orchestration.executor.TaskGraph", FakeGraph):
            self.ex._maybe_replan("run_scope", "t", self._ctx(),
                                  GraphResult(status="completed"), tasks, None)
        self.assertEqual(len(calls), 1, "上限 2 → 只重做 1 轮")
        rerun_ids, kept = calls[0]
        self.assertEqual(set(rerun_ids), {f"t{i}" for i in range(2, 8)})
        self.assertEqual(kept, frozenset({"t0", "t1"}))

    def test_replan_event_reports_node_scoped_scope(self):
        class FakeGraph:
            def __init__(self, *a, **k):
                pass

            def run(self):
                return GraphResult()

        with mock.patch("apps.api.orchestration.executor.TaskGraph", FakeGraph):
            self.ex._maybe_replan("run_scope", "t", self._ctx(),
                                  GraphResult(status="completed"), _typical(), None)
        replan_frames = [a[3] for a in self.ex.events
                         if len(a) > 3 and a[1] == "stage.changed"]
        self.assertEqual(len(replan_frames), 1)
        scope = replan_frames[0]["scope"]
        self.assertEqual(scope["mode"], "node_scoped")
        self.assertEqual(scope["rerun_count"], 6)
        self.assertEqual(scope["kept_count"], 2)
        self.assertEqual(replan_frames[0]["status"], "retry")

    def test_no_replan_when_quality_ok(self):
        class FakeGraph:
            def __init__(self, *a, **k):
                raise AssertionError("质量达标时不应构造任何 TaskGraph")

        ctx = self._ctx()
        ctx.claim_verdicts = {
            "c1": {"verdict": "supported", "mode": "semantic"},
            "c2": {"verdict": "supported", "mode": "semantic"},
        }
        with mock.patch("apps.api.orchestration.executor.TaskGraph", FakeGraph):
            self.ex._maybe_replan("run_scope", "t", ctx,
                                  GraphResult(status="completed"), _typical(), None)
        frames = [a[3] for a in self.ex.events
                  if len(a) > 3 and a[1] == "stage.changed"]
        self.assertEqual([f["status"] for f in frames], ["settled"])


if __name__ == "__main__":
    unittest.main()
