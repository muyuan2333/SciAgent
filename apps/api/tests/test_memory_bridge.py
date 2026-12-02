"""记忆复利上游测试：run 收尾自动写 MemoryService（finding / constraint）。

验证闭环的两端：
- 写入端：只写通过校验的结论 + 用户显式约束，幂等、带 source_run_id、不绕过隐私；
- 读取端：``_load_memories`` 下一轮真的能读到刚写进去的东西。

验证命令：
    cd sciagent && SCILOOP_ENV=ci python -m pytest apps/api/tests/test_memory_bridge.py -q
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
from apps.api.orchestration.context import RunContext  # noqa: E402
from apps.api.orchestration.executor import OrchestratorExecutor  # noqa: E402
from apps.api.orchestration.nodes import _load_memories  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402
from apps.api.services.memory_bridge import persist_run_memories  # noqa: E402
from apps.api.services.runs import RunService  # noqa: E402
from kb.memory.store import MemoryService  # noqa: E402

TENANT = "tenant-memo"


class _Result:
    def __init__(self, status: str = "completed") -> None:
        self.status = status
        self.executed = []
        self.failed = {}
        self.blocked = {}
        self.skipped = []
        self.artifacts = []
        self.note = ""


class _FakeMemory:
    """记录调用并可强制抛错，用于验证 bridge 的失败纪律。"""

    def __init__(self, raise_exc: Exception | None = None) -> None:
        self.raise_exc = raise_exc
        self.calls: list[dict] = []

    def put(self, db, tenant_id, namespace, ns_id, key, value, **kw):
        self.calls.append({"tenant_id": tenant_id, "namespace": namespace,
                           "key": key, "value": value, **kw})
        if self.raise_exc:
            raise self.raise_exc
        return {"key": key}


def _ctx(claims=None, verdicts=None, brief=None, **kw) -> RunContext:
    ctx = RunContext(run_id=kw.pop("run_id", "run_memo_1"), tenant_id=TENANT,
                     goal=kw.pop("goal", "钙钛矿太阳能电池稳定性"),
                     db=kw.pop("db", None), memory=kw.pop("memory", None))
    ctx.claims = list(claims or [])
    ctx.claim_verdicts = dict(verdicts or {})
    ctx.brief = dict(brief or {})
    for k, v in kw.items():
        setattr(ctx, k, v)
    return ctx


class MemoryBridgeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "memo.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.memory = MemoryService(self.db, audit=self.audit.record)
        self.runs = RunService(self.db, self.bus, self.audit)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _rows(self) -> list[dict]:
        return [dict(r) for r in self.db.query(
            "SELECT * FROM memory_items WHERE tenant_id=? ORDER BY id", (TENANT,))]

    # ---------- 写入端 ----------
    def test_01_writes_only_supported_claims(self) -> None:
        ctx = _ctx(
            claims=[{"claim_id": "c1", "claim": "湿度会加速降解", "ref_title": "A"},
                    {"claim_id": "c2", "claim": "效率超过 50%", "ref_title": "B"},
                    {"claim_id": "c3", "claim": "未经校验的猜想"}],
            verdicts={"c1": {"verdict": "supported", "mode": "semantic"},
                      "c2": {"verdict": "contradicted", "mode": "semantic"}},
            db=self.db, memory=self.memory)
        out = persist_run_memories(self.memory, self.db, TENANT,
                                   "run_memo_1", ctx.goal, ctx)
        self.assertTrue(out["ok"])
        self.assertEqual(out["findings"], 1)
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["memory_type"], "finding")
        self.assertEqual(row["status"], "verified")
        self.assertEqual(row["source_run_id"], "run_memo_1")
        self.assertEqual(row["sensitivity"], "internal")
        self.assertEqual(int(row["restricted"]), 0)
        value = json.loads(row["value_json"])
        self.assertIn("湿度会加速降解", value["text"])
        self.assertEqual(value["verdict"], "supported")
        self.assertNotIn("50%", json.dumps(rows, ensure_ascii=False))
        self.assertNotIn("未经校验", json.dumps(rows, ensure_ascii=False))

    def test_02_nothing_to_write_is_reported_honestly(self) -> None:
        ctx = _ctx(claims=[{"claim_id": "c1", "claim": "没通过"}],
                   verdicts={"c1": {"verdict": "unsupported"}})
        out = persist_run_memories(self.memory, self.db, TENANT, "run_x", "g", ctx)
        self.assertFalse(out["ok"])
        self.assertIn("没有可复用", out["reason"])
        self.assertEqual(self._rows(), [])

    def test_02b_traceable_partial_is_candidate_and_marked(self) -> None:
        """无模型时 verify 只产出 partial；这类结论也要能复利，但必须降级标注。"""
        ctx = _ctx(claims=[{"claim_id": "c1", "claim": "元数据可溯源的论断"}],
                   verdicts={"c1": {"verdict": "partial", "mode": "metadata_only",
                                    "traceable": True}},
                   db=self.db, memory=self.memory)
        out = persist_run_memories(self.memory, self.db, TENANT, "run_p", "g", ctx)
        self.assertEqual(out["findings"], 1)
        row = self._rows()[0]
        self.assertEqual(row["status"], "candidate")
        self.assertIn("未做语义校验", json.loads(row["value_json"])["text"])

    def test_02c_untraceable_partial_is_not_written(self) -> None:
        ctx = _ctx(claims=[{"claim_id": "c1", "claim": "无 DOI 无 URL"}],
                   verdicts={"c1": {"verdict": "partial", "traceable": False}},
                   db=self.db, memory=self.memory)
        out = persist_run_memories(self.memory, self.db, TENANT, "run_u", "g", ctx)
        self.assertFalse(out["ok"])
        self.assertEqual(self._rows(), [])

    def test_03_service_not_wired_does_not_raise(self) -> None:
        out = persist_run_memories(None, self.db, TENANT, "run_x", "g", _ctx())
        self.assertFalse(out["ok"])
        self.assertIn("未装配", out["reason"])

    def test_04_explicit_constraints_are_written(self) -> None:
        ctx = _ctx(brief={"constraints": {"language": "中文", "max_words": 500}})
        out = persist_run_memories(self.memory, self.db, TENANT, "run_c",
                                   "写综述", ctx, brief=ctx.brief)
        self.assertEqual(out["constraints"], 2)
        self.assertEqual(out["written"], 2)
        self.assertEqual({r["memory_type"] for r in self._rows()}, {"constraint"})

    def test_05_same_content_is_idempotent_across_runs(self) -> None:
        claims = [{"claim_id": "c1", "claim": "同一条结论"}]
        verdicts = {"c1": {"verdict": "supported"}}
        for rid in ("run_a", "run_b"):
            ctx = _ctx(claims=claims, verdicts=verdicts, run_id=rid,
                       brief={"constraints": {"language": "中文"}})
            persist_run_memories(self.memory, self.db, TENANT, rid,
                                 "同一目标", ctx, brief=ctx.brief)
        # 1 条 finding + 1 条 constraint，跨 run 不重复堆积
        self.assertEqual(len(self._rows()), 2)

    def test_06_content_conflict_is_skipped_not_raised(self) -> None:
        fake = _FakeMemory(raise_exc=ValueError("content conflict"))
        ctx = _ctx(claims=[{"claim_id": "c1", "claim": "结论"}],
                   verdicts={"c1": {"verdict": "supported"}})
        out = persist_run_memories(fake, self.db, TENANT, "run_x", "g", ctx)
        self.assertFalse(out["ok"])
        self.assertEqual(out["skipped"], 1)
        self.assertIn("content conflict", out["errors"][0])

    def test_07_privacy_contract_is_not_bypassed(self) -> None:
        """bridge 必须走 MemoryService.put 的正式参数（scrub / 合规在那里执行），
        不能自己拼 SQL，也不能试图覆盖 restricted。"""
        fake = _FakeMemory()
        ctx = _ctx(claims=[{"claim_id": "c1", "claim": "结论"}],
                   verdicts={"c1": {"verdict": "supported"}})
        persist_run_memories(fake, self.db, TENANT, "run_x", "g", ctx)
        self.assertEqual(len(fake.calls), 1)
        call = fake.calls[0]
        self.assertEqual(call["source_run_id"], "run_x")
        self.assertEqual(call["sensitivity"], "internal")
        self.assertEqual(call["status"], "verified")
        self.assertNotIn("restricted", call)

    def test_08_scrubbed_value_never_contains_sensitive_field(self) -> None:
        """含敏感键名的约束值会被 MemoryService 的 scrub 脱敏。"""
        ctx = _ctx(brief={"constraints": {"email": "alice@example.com"}})
        persist_run_memories(self.memory, self.db, TENANT, "run_s", "g", ctx,
                             brief=ctx.brief)
        blob = json.dumps(self._rows(), ensure_ascii=False)
        self.assertNotIn("alice@example.com", blob)
        self.assertIn("REDACTED", blob)

    # ---------- 读取端（闭环） ----------
    def test_09_next_run_can_load_what_this_run_wrote(self) -> None:
        ctx = _ctx(
            claims=[{"claim_id": "c1", "claim": "钙钛矿在湿度下降解加快"}],
            verdicts={"c1": {"verdict": "supported"}},
            brief={"constraints": {"language": "中文"}},
            db=self.db, memory=self.memory)
        persist_run_memories(self.memory, self.db, TENANT, "run_1",
                             "钙钛矿湿度稳定性", ctx, brief=ctx.brief)

        # 下一轮同主题：plan 节点读记忆的入口就是 _load_memories
        nxt = _ctx(db=self.db, memory=self.memory, run_id="run_2",
                   goal="钙钛矿湿度稳定性研究")
        loaded = _load_memories(nxt)
        self.assertEqual(len(loaded), 2)
        self.assertEqual({m["memory_type"] for m in loaded},
                         {"finding", "constraint"})
        self.assertTrue(all(m.get("source_run_id") == "run_1" for m in loaded))
        self.assertIn("降解", " ".join(m["text"] for m in loaded))

    # ---------- 与执行器收尾联动 ----------
    def _insert_run(self, status: str = "running") -> str:
        rid = "run_finalize_1"
        self.db.execute(
            "INSERT INTO runs(run_uid,tenant_id,user_id,goal,status,state_json,version,"
            "brief_json,kb_ids_json,stage,gates_passed_json,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, TENANT, "u", "钙钛矿稳定性", status, "{}", 1, "{}", "[]",
             "plan", "{}", "2026-01-01T00:00:00.000Z", "2026-01-01T00:00:00.000Z"))
        return rid

    def _executor(self) -> OrchestratorExecutor:
        return OrchestratorExecutor(self.db, self.bus, self.runs, "ci",
                                    memory=self.memory)

    def test_10_finalize_completed_writes_memories_and_event(self) -> None:
        rid = self._insert_run()
        ctx = RunContext(run_id=rid, tenant_id=TENANT, goal="钙钛矿稳定性",
                         db=self.db, memory=self.memory)
        ctx.claims = [{"claim_id": "c1", "claim": "通过校验的结论"}]
        ctx.claim_verdicts = {"c1": {"verdict": "supported"}}
        ctx.brief = {"constraints": {"language": "中文"}}
        self._executor()._finalize(rid, TENANT, ctx.goal, ctx, _Result())
        self.assertEqual(len(self._rows()), 2)
        events = self.db.query(
            "SELECT type,node,payload_json FROM run_events WHERE run_id=?", (rid,))
        memo = [e for e in events if e["node"] == "a9.memory.write"]
        self.assertEqual(len(memo), 1)
        payload = json.loads(memo[0]["payload_json"])
        self.assertEqual(payload["status"], "written")
        self.assertEqual(payload["written"], 2)

    def test_11_finalize_cancelled_writes_no_memories(self) -> None:
        rid = self._insert_run("cancelled")
        ctx = RunContext(run_id=rid, tenant_id=TENANT, goal="钙钛矿稳定性",
                         db=self.db, memory=self.memory)
        ctx.claims = [{"claim_id": "c1", "claim": "不该被记住"}]
        ctx.claim_verdicts = {"c1": {"verdict": "supported"}}
        self._executor()._finalize(rid, TENANT, ctx.goal, ctx, _Result("cancelled"))
        self.assertEqual(self._rows(), [])

    def test_12_finalize_failed_writes_no_memories(self) -> None:
        rid = self._insert_run()
        ctx = RunContext(run_id=rid, tenant_id=TENANT, goal="g",
                         db=self.db, memory=self.memory)
        ctx.claims = [{"claim_id": "c1", "claim": "不该被记住"}]
        ctx.claim_verdicts = {"c1": {"verdict": "supported"}}
        self._executor()._finalize(rid, TENANT, ctx.goal, ctx, _Result("failed"))
        self.assertEqual(self._rows(), [])


if __name__ == "__main__":
    unittest.main()
