"""DAG 回边（「验不过就重写」）测试。

只测裁决与重置这两块真逻辑，以及「达到上限就停」——重跑本身走的是既有 graph 执行，
那部分已有 test_orchestration 覆盖。测试刻意不依赖真实模型与外部检索。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("SCILOOP_ENV", "ci")
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from apps.api.audit import AuditLog  # noqa: E402
from apps.api.db import SqliteDatabase  # noqa: E402
from apps.api.events import EventBus  # noqa: E402
from apps.api.orchestration.context import GraphResult, RunContext  # noqa: E402
from apps.api.orchestration.executor import OrchestratorExecutor  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402


class _Result:
    def __init__(self, status: str = "completed") -> None:
        self.status = status
        self.executed = []
        self.failed = {}
        self.blocked = {}
        self.skipped = []
        self.artifacts = []
        self.note = ""


def _ctx(claims=None, verdicts=None, evidences=None) -> RunContext:
    ctx = RunContext(run_id="run_rp", tenant_id="t-rp", goal="评估证据强度")
    ctx.claims = list(claims or [])
    ctx.claim_verdicts = dict(verdicts or {})
    ctx.evidence = list(evidences or [])
    return ctx


class NeedsReplanTest(unittest.TestCase):
    def setUp(self) -> None:
        self.ex = OrchestratorExecutor.__new__(OrchestratorExecutor)

    def test_high_rejection_triggers(self):
        ctx = _ctx(
            claims=[{"claim_id": "c1"}, {"claim_id": "c2"}, {"claim_id": "c3"}],
            verdicts={"c1": {"verdict": "contradicted"},
                      "c2": {"verdict": "unsupported"},
                      "c3": {"verdict": "supported"}})
        need, why = self.ex._needs_replan(ctx, _Result())
        self.assertTrue(need)
        self.assertIn("67%", why)

    def test_low_rejection_does_not_trigger(self):
        ctx = _ctx(claims=[{"claim_id": "c1"}, {"claim_id": "c2"}],
                   verdicts={"c1": {"verdict": "supported"},
                             "c2": {"verdict": "partial"}})
        need, why = self.ex._needs_replan(ctx, _Result())
        self.assertFalse(need)
        self.assertIn("阈值", why)

    def test_too_few_claims_not_worth_replan(self):
        ctx = _ctx(claims=[{"claim_id": "c1"}],
                   verdicts={"c1": {"verdict": "contradicted"}})
        need, why = self.ex._needs_replan(ctx, _Result())
        self.assertFalse(need)
        self.assertIn("太少", why)

    def test_failed_run_is_not_replanned(self):
        ctx = _ctx(claims=[{"claim_id": "c1"}, {"claim_id": "c2"}],
                   verdicts={"c1": {"verdict": "contradicted"},
                             "c2": {"verdict": "contradicted"}})
        need, _ = self.ex._needs_replan(ctx, _Result("failed"))
        self.assertFalse(need)

    def test_threshold_overridable(self):
        ctx = _ctx(claims=[{"claim_id": "c1"}, {"claim_id": "c2"}],
                   verdicts={"c1": {"verdict": "contradicted"},
                             "c2": {"verdict": "supported"}})
        os.environ["SCILOOP_REPLAN_RATIO"] = "0.9"
        try:
            need, _ = self.ex._needs_replan(ctx, _Result())
        finally:
            os.environ.pop("SCILOOP_REPLAN_RATIO", None)
        self.assertFalse(need)


class ResetTest(unittest.TestCase):
    def setUp(self) -> None:
        self.ex = OrchestratorExecutor.__new__(OrchestratorExecutor)

    def test_keeps_evidence_drops_derived(self):
        ctx = _ctx(claims=[{"claim_id": "c1"}],
                   verdicts={"c1": {"verdict": "unsupported"}},
                   evidences=[{"id": "e1"}, {"id": "e2"}])
        ctx.citations = [{"title": "A"}]
        ctx.artifacts = {"review.md": {}, "analysis.json": {}, "references.bib": {}}
        self.ex._reset_for_replan(ctx)
        self.assertEqual(ctx.evidence, [{"id": "e1"}, {"id": "e2"}])
        self.assertEqual(ctx.citations, [{"title": "A"}])
        self.assertEqual(ctx.claims, [{"claim_id": "c1"}])
        self.assertEqual(ctx.claim_verdicts, {})
        self.assertNotIn("review.md", ctx.artifacts)
        self.assertIn("references.bib", ctx.artifacts)   # 参考文献不用重做


class LoopTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "rp.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.ex = OrchestratorExecutor.__new__(OrchestratorExecutor)
        self.ex.db = self.db
        self.ex.bus = self.bus
        self.ex.hitl_enabled = False
        self.ex.events = []
        self.ex._emit = lambda *a, **k: self.ex.events.append(a)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_stops_at_iteration_limit(self):
        ctx = _ctx(claims=[{"claim_id": "c1"}, {"claim_id": "c2"}],
                   verdicts={"c1": {"verdict": "contradicted"},
                             "c2": {"verdict": "contradicted"}})
        os.environ["SCILOOP_MAX_ITERATIONS"] = "2"
        try:
            self.ex._maybe_replan("run_rp", "t-rp", ctx, _Result(), [], None)
        finally:
            os.environ.pop("SCILOOP_MAX_ITERATIONS", None)
        # 上限 2 → 重做 1 轮，不会无限循环
        self.assertEqual(ctx.iteration, 1)
        statuses = [a[3].get("status") for a in self.ex.events if len(a) > 3]
        self.assertIn("retry", statuses)

    def test_no_replan_when_quality_ok(self):
        ctx = _ctx(claims=[{"claim_id": "c1"}, {"claim_id": "c2"}],
                   verdicts={"c1": {"verdict": "supported"},
                             "c2": {"verdict": "supported"}})
        self.ex._maybe_replan("run_rp", "t-rp", ctx, _Result(), [], None)
        self.assertEqual(ctx.iteration, 1)
        statuses = [a[3].get("status") for a in self.ex.events if len(a) > 3]
        self.assertEqual(statuses, ["settled"])

    def test_max_iterations_clamped(self):
        os.environ["SCILOOP_MAX_ITERATIONS"] = "99"
        try:
            self.assertEqual(self.ex._max_iterations(), 3)
        finally:
            os.environ.pop("SCILOOP_MAX_ITERATIONS", None)
        os.environ["SCILOOP_MAX_ITERATIONS"] = "bad"
        try:
            self.assertEqual(self.ex._max_iterations(), 2)
        finally:
            os.environ.pop("SCILOOP_MAX_ITERATIONS", None)


if __name__ == "__main__":
    unittest.main()
