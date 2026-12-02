"""拒绝闸测试：问题不合适、或模型拆不出来时，必须**明确拒绝并给改写建议**。

这是本轮的设计取向变更：以前拆解失败会静默套用「离线模板 8 个任务」，
用户拿到一份看似正常、实则与问题无关的综述；问题问得不好也一样硬跑一遍。
现在两条路都改成「不跑 + 说清为什么 + 告诉你怎么问」。
"""
from __future__ import annotations

import json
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
from apps.api.orchestration.executor import OrchestratorExecutor  # noqa: E402
from apps.api.orchestration.refusal import (check_decomposition,  # noqa: E402
                                            check_goal)
from apps.api.schema import initialize_all  # noqa: E402
from apps.api.security import Principal  # noqa: E402
from apps.api.services.runs import RunService  # noqa: E402

GOOD = "比较 CRISPR 脱靶检测中 GUIDE-seq 与 CIRCLE-seq 的灵敏度与假阳性率"


class GoalGateTest(unittest.TestCase):
    def test_good_research_goal_passes(self):
        self.assertIsNone(check_goal(GOOD))

    def test_action_goal_passes_preflight(self):
        """动作请求由 action 通道处理，不该被问题闸拦。"""
        self.assertIsNone(check_goal("在 D:\\lab 下新建一份本周进展周报"))

    def test_empty_goal_refused(self):
        verdict = check_goal("   ")
        self.assertIsNotNone(verdict)
        self.assertIn("空的", verdict.reason)

    def test_chitchat_refused_with_advice(self):
        for text in ("你好", "hi", "谢谢", "测试", "你能做什么"):
            verdict = check_goal(text)
            self.assertIsNotNone(verdict, text)
            self.assertIn("不是研究任务", verdict.reason)
            # 拒绝必须带可照抄的问法，不能只说不行
            self.assertTrue(verdict.suggestion.strip())

    def test_bare_verb_refused(self):
        verdict = check_goal("帮我查一下")
        self.assertIsNotNone(verdict)
        self.assertIn("没说对什么对象", verdict.reason)

    def test_too_short_refused(self):
        verdict = check_goal("脱靶检测")
        self.assertIsNotNone(verdict)
        self.assertIn("太短", verdict.reason)

    def test_too_long_refused(self):
        verdict = check_goal("研" * 2100)
        self.assertIsNotNone(verdict)
        self.assertIn("过长", verdict.reason)

    def test_message_contains_reason_and_suggestion(self):
        msg = check_goal("你好").message()
        self.assertIn("不是研究任务", msg)
        self.assertIn("研究对象", msg)      # 建议里说明了该怎么写


class DecomposeGateTest(unittest.TestCase):
    def test_offline_with_model_is_refused(self):
        """模型配了却拆不出来 → 拒绝，不套模板。"""
        verdict = check_decomposition("offline", "JSON 解析失败", True, False)
        self.assertIsNotNone(verdict)
        self.assertIn("不执行", verdict.reason)
        self.assertIn("JSON 解析失败", verdict.detail)

    def test_forced_offline_allowed(self):
        """显式 SCILOOP_DECOMPOSE=offline（回归/压测）不算故障。"""
        self.assertIsNone(check_decomposition("offline", "", True, True))

    def test_no_model_allowed(self):
        """压根没配模型：走离线模板，但事件里会标明（不属于「欺骗性兜底」）。"""
        self.assertIsNone(check_decomposition("offline", "", False, False))

    def test_llm_mode_passes(self):
        self.assertIsNone(check_decomposition("llm", "", True, False))


class _GarbageLLM:
    """模型在，但输出的东西拆不出任务（模拟结构化输出失败的模型）。"""

    available = True
    model = "garbage-model"

    def __init__(self, reply: str = "抱歉，我无法把这个任务拆分成 JSON。") -> None:
        self.reply = reply
        self.calls = 0

    def chat(self, messages, max_tokens=None, **kw):
        self.calls += 1
        return self.reply


class ExecutorRefusalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "refuse.db"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.runs = RunService(self.db, self.bus, self.audit)
        self.principal = Principal(tenant_id="t-rf", user_id="u1", roles=("owner",))

    def tearDown(self):
        try:
            self.db.close()
        finally:
            self.tmp.cleanup()

    def _run(self, goal: str, llm=None) -> str:
        created = self.runs.create(self.principal, goal, {}, None, None, 0, None)
        rid = created["run_id"]
        OrchestratorExecutor(self.db, self.bus, self.runs, env="ci",
                             llm_factory=lambda: llm, hitl_enabled=False
                             )._execute_safe(rid, "t-rf", goal, "{}")
        return rid

    def _events(self, rid: str, etype: str) -> list[dict]:
        rows = self.db.query(
            "SELECT payload_json FROM run_events WHERE run_id=? AND type=? ORDER BY event_id",
            (rid, etype))
        return [json.loads(r["payload_json"] or "{}") for r in rows]

    def test_short_goal_fails_with_explanation(self):
        rid = self._run("你好")
        row = self.db.query("SELECT status, stage FROM runs WHERE run_uid=?", (rid,))[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["stage"], "refused")

        # 没有任何任务被创建：拒绝就是真的没跑
        self.assertEqual(self.db.query("SELECT task_uid FROM tasks WHERE run_id=?", (rid,)), [])

        errs = self._events(rid, "run.error")
        self.assertTrue(errs, "必须留下 run.error 让用户看到原因")
        message = errs[-1]["message"]
        self.assertIn("不是研究任务", message)
        self.assertIn("研究对象", message)      # 附带改写建议

        issues = self._events(rid, "format.issue")
        self.assertTrue(any(i.get("suggestion") for i in issues),
                        "format.issue 里要带 suggestion 供前端展示")

    def test_decompose_failure_does_not_fall_back(self):
        """模型拆不出来 → 失败并给出诊断，而不是悄悄跑 8 个模板任务。"""
        llm = _GarbageLLM()
        rid = self._run(GOOD, llm=llm)
        self.assertGreaterEqual(llm.calls, 1, "应该真的调过模型")

        row = self.db.query("SELECT status, stage FROM runs WHERE run_uid=?", (rid,))[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["stage"], "refused")
        self.assertEqual(self.db.query("SELECT task_uid FROM tasks WHERE run_id=?", (rid,)), [],
                         "拆解失败不能套模板建任务")

        errs = self._events(rid, "run.error")
        self.assertTrue(errs)
        self.assertIn("不执行", errs[-1]["message"])
        self.assertIn("测试连接", errs[-1]["message"])   # 给排查方向

    def test_good_goal_without_model_still_runs(self):
        """CI/离线演示：没配模型时仍走内置模板（会在事件里标注），不当作故障。"""
        rid = self._run(GOOD, llm=None)
        row = self.db.query("SELECT status FROM runs WHERE run_uid=?", (rid,))[0]
        self.assertNotEqual(row["status"], "failed")


if __name__ == "__main__":
    unittest.main()
