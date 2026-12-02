"""Agent 间消息测试。

三条要锁住：
1. **只追加、带租户隔离**：读不到别人的会话，seq 在 run 内单调；
2. **协商真发生**：review 节点会把被反驳的论断抛给对方角色，收到回复后落库；
3. **没模型就不编**：没有模型时 `reply=None` + 明确原因，不用固定话术冒充对方立场。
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

from fastapi.testclient import TestClient  # noqa: E402

from apps.api.app import create_app  # noqa: E402
from apps.api.audit import AuditLog  # noqa: E402
from apps.api.db import SqliteDatabase  # noqa: E402
from apps.api.events import EventBus  # noqa: E402
from apps.api.orchestration.context import RunContext  # noqa: E402
from apps.api.orchestration.mailbox import AgentMailbox  # noqa: E402
from apps.api.orchestration.nodes import review  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402
from apps.api.security import issue_token  # noqa: E402

HDR = {"Authorization": f"Bearer {issue_token('t-msg', 'u', ['user'])}"}
OTHER = {"Authorization": f"Bearer {issue_token('t-other', 'u9', ['user'])}"}


class FakeLLM:
    available = True

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []

    def chat(self, messages, max_tokens: int = 700) -> str:
        self.prompts.append(messages[-1]["content"])
        return self.replies.pop(0) if self.replies else ""


class MailboxTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "msg.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_seq_monotonic_and_reply_linked(self):
        mb = AgentMailbox(self.db)
        a = mb.send("run_1", "t1", "author", "reviewer", "这条结论我有异议")
        b = mb.reply("run_1", "t1", "reviewer", "author", "请给出原文引文",
                     reply_to=int(a["seq"]))
        self.assertEqual(a["seq"], 1)
        self.assertEqual(b["seq"], 2)
        thread = mb.thread("run_1", "t1")
        self.assertEqual([m["seq"] for m in thread], [1, 2])
        self.assertEqual(thread[1]["reply_to"], 1)
        self.assertEqual(thread[1]["kind"], "reply")

    def test_tenant_isolation(self):
        mb = AgentMailbox(self.db)
        mb.send("run_1", "t1", "author", "reviewer", "只在 t1 里")
        self.assertEqual(mb.thread("run_1", "t2"), [])
        self.assertEqual(mb.count("run_1", "t2"), 0)
        self.assertEqual(mb.count("run_1", "t1"), 1)

    def test_runs_are_isolated(self):
        mb = AgentMailbox(self.db)
        mb.send("run_a", "t1", "author", "reviewer", "A")
        mb.send("run_b", "t1", "author", "reviewer", "B")
        self.assertEqual(len(mb.thread("run_a", "t1")), 1)
        self.assertEqual(mb.thread("run_b", "t1")[0]["content"], "B")

    def test_empty_content_rejected(self):
        mb = AgentMailbox(self.db)
        with self.assertRaises(ValueError):
            mb.send("run_1", "t1", "author", "reviewer", "   ")


class ReviewNegotiationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "neg.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.ctx = RunContext(run_id="run_neg", tenant_id="t-neg", goal="评估证据",
                              db=self.db, bus=self.bus)
        self.ctx.emit = lambda et, node, payload, key=None: self.bus.append(
            "run_neg", et, node, payload, tenant_id="t-neg", event_key=key)
        self.ctx.evidence = [{"title": "Paper A", "doi": "10.1/a", "confidence": 0.8,
                              "abstract": "摘要"}]
        self.ctx.citations = [{"title": "Paper A", "doi": "10.1/a"}]
        self.ctx.claims = [{"claim_id": "c1", "claim": "甲结论成立",
                            "ref_doi": "10.1/a", "ref_title": "Paper A"}]
        self.ctx.claim_verdicts = {"c1": {
            "claim_id": "c1", "verdict": "contradicted",
            "reason": "原文与此相反", "basis": "abstract", "quote_verified": False}}

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_negotiation_records_two_messages(self):
        self.ctx.llm = FakeLLM(["我维持结论，但会补上限定条件"])
        result = review(None, self.ctx)

        thread = AgentMailbox(self.db).thread("run_neg", "t-neg")
        self.assertEqual(len(thread), 2, thread)
        self.assertEqual(thread[0]["kind"], "question")
        self.assertEqual(thread[0]["from_role"], thread[1]["to_role"])
        self.assertEqual(thread[1]["reply_to"], thread[0]["seq"])
        self.assertIn("维持结论", thread[1]["content"])

        self.assertEqual(len(result.data["negotiations"]), 1)
        self.assertIn("角色间协商 1 轮", result.summary)

    def test_no_model_does_not_fake_position(self):
        self.ctx.llm = None
        result = review(None, self.ctx)

        # 没有模型：一条消息都不该产生，更不能编一句「同意」
        self.assertEqual(AgentMailbox(self.db).thread("run_neg", "t-neg"), [])
        self.assertEqual(result.data["negotiations"], [])
        self.assertTrue(any("未配置模型" in n for n in self.ctx.notes), self.ctx.notes)

    def test_no_contested_claim_means_no_negotiation(self):
        self.ctx.claim_verdicts = {"c1": {"claim_id": "c1", "verdict": "supported",
                                          "basis": "abstract", "quote_verified": True}}
        self.ctx.llm = FakeLLM(["不会用到"])
        result = review(None, self.ctx)
        self.assertEqual(result.data["negotiations"], [])
        self.assertEqual(AgentMailbox(self.db).thread("run_neg", "t-neg"), [])


class MessageRouteTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "route.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)
        r = self.client.post("/v1/runs", json={"goal": "测试协商"}, headers=HDR)
        self.assertEqual(r.status_code, 201, r.text)
        self.run_id = r.json().get("id") or r.json().get("run_id")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_roles_from_roster(self):
        r = self.client.get("/v1/agents/roles", headers=HDR)
        self.assertEqual(r.status_code, 200, r.text)
        roles = r.json()["roles"]
        self.assertTrue(roles, "roster 没加载出任何角色")
        self.assertTrue(all(x.get("worker_id") for x in roles))

    def test_send_and_list(self):
        r = self.client.post("/v1/agents/messages", headers=HDR, json={
            "run_id": self.run_id, "from_role": "author", "to_role": "reviewer",
            "content": "这条结论我保留意见"})
        self.assertEqual(r.status_code, 201, r.text)
        self.assertFalse(r.json()["replied"])

        got = self.client.get("/v1/agents/messages",
                              params={"run_id": self.run_id}, headers=HDR)
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual(len(got.json()["messages"]), 1)

    def test_unknown_run_404(self):
        r = self.client.post("/v1/agents/messages", headers=HDR, json={
            "run_id": "run_nope", "from_role": "a", "to_role": "b", "content": "x"})
        self.assertEqual(r.status_code, 404, r.text)

    def test_other_tenant_cannot_read(self):
        self.client.post("/v1/agents/messages", headers=HDR, json={
            "run_id": self.run_id, "from_role": "author", "to_role": "reviewer",
            "content": "私密协商"})
        r = self.client.get("/v1/agents/messages",
                            params={"run_id": self.run_id}, headers=OTHER)
        self.assertEqual(r.status_code, 404, r.text)


if __name__ == "__main__":
    unittest.main()
