"""长期记忆进入 run 的测试。

改造前：`MemoryService` 有 `iter_for_context` 这类读方法，但 `orchestration/` 里
零引用——记忆只写不读，跨轮次从不复利。现在 plan 注入、write 消费。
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
from apps.api.orchestration.nodes import _load_memories, plan, write  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402
from kb.memory.store import MemoryService  # noqa: E402

TENANT = "t-mem"


class FakeLLM:
    available = True
    model = "fake"
    __test__ = False

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []

    def chat(self, messages, max_tokens: int = 700) -> str:
        self.prompts.append(messages[-1]["content"])
        return self.replies.pop(0) if self.replies else ""


class MemoryInRunTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "mem.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.memory = MemoryService(self.db, audit=self.audit.record)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def ctx(self, goal: str = "评估 CRISPR 脱靶检测", llm=None) -> RunContext:
        c = RunContext(run_id="run_mem", tenant_id=TENANT, goal=goal,
                       db=self.db, bus=self.bus, memory=self.memory, llm=llm)
        c.emit = lambda et, node, payload, key=None: self.bus.append(
            "run_mem", et, node, payload, tenant_id=TENANT, event_key=key)
        return c

    def put(self, key: str, text: str, mtype: str = "finding") -> None:
        self.memory.put(self.db, TENANT, "user", "u1", key, {"text": text},
                        memory_type=mtype, status="verified",
                        source_run_id="run_prev")

    # ---- 读取与相关性
    def test_relevant_memory_injected(self):
        self.put("m1", "CRISPR 脱靶检测应优先使用 GUIDE-seq 验证")
        ctx = self.ctx()
        ctx.memories = _load_memories(ctx)
        self.assertEqual(len(ctx.memories), 1)
        self.assertIn("GUIDE-seq", ctx.memories[0]["text"])
        self.assertGreater(ctx.memories[0]["relevance"], 0)

    def test_irrelevant_finding_not_injected(self):
        self.put("m1", "完全不相关的主题：海洋酸化对珊瑚的影响")
        ctx = self.ctx()
        self.assertEqual(_load_memories(ctx), [])

    def test_preference_always_injected_regardless_of_overlap(self):
        self.put("m1", "输出一律用中文，且不要超过 800 字", mtype="preference")
        ctx = self.ctx(goal="mRNA vaccine durability")
        picked = _load_memories(ctx)
        self.assertEqual(len(picked), 1)
        self.assertEqual(picked[0]["memory_type"], "preference")

    def test_no_memory_service_is_safe(self):
        ctx = self.ctx()
        ctx.memory = None
        self.assertEqual(_load_memories(ctx), [])

    # ---- plan 里注入并留痕
    def test_plan_loads_memory_and_emits_event(self):
        self.put("m1", "CRISPR 脱靶分析要用 GUIDE-seq")
        ctx = self.ctx(llm=FakeLLM(["QUERY: crispr off target\nQ: 子问题一"]))
        plan(None, ctx)
        self.assertEqual(len(ctx.memories), 1)
        self.bus.flush("run_mem")
        rows = self.db.query(
            "SELECT payload_json FROM run_events WHERE run_id=? AND type='stage.changed' "
            "AND node='a9.plan'", ("run_mem",))
        payloads = [json.loads(r["payload_json"]) for r in rows]
        mem_events = [p for p in payloads if p.get("status") == "memory_loaded"]
        self.assertTrue(mem_events, payloads)
        self.assertEqual(mem_events[0]["count"], 1)

    # ---- write 消费
    def test_write_prompt_contains_memory(self):
        self.put("m1", "输出一律用中文，且不超过 800 字", mtype="preference")
        ctx = self.ctx(llm=FakeLLM(["QUERY: x\nQ: y", "正文"]))
        plan(None, ctx)
        write(None, ctx)
        prompt = ctx.llm.prompts[-1]          # type: ignore[union-attr]
        self.assertIn("已知的用户偏好与约束", prompt)
        self.assertIn("不超过 800 字", prompt)

    def test_write_prompt_without_memory_has_no_block(self):
        ctx = self.ctx(llm=FakeLLM(["QUERY: x\nQ: y", "正文"]))
        plan(None, ctx)
        write(None, ctx)
        prompt = ctx.llm.prompts[-1]          # type: ignore[union-attr]
        self.assertNotIn("已知的用户偏好与约束", prompt)

    def test_restricted_memory_never_injected(self):
        # 人体相关 + 缺少伦理批件 → restricted，iter_for_context 会挡掉
        self.memory.put(self.db, TENANT, "user", "u1", "human",
                        {"text": "CRISPR 脱靶检测涉及受试者随访"},
                        memory_type="finding", status="verified",
                        sensitivity="sensitive", source_run_id="run_prev",
                        consent_status="missing")
        ctx = self.ctx()
        texts = " ".join(m["text"] for m in _load_memories(ctx))
        self.assertNotIn("受试者随访", texts)


if __name__ == "__main__":
    unittest.main()
