"""A3 与共享根真实契约的对齐回归测试（可直接 python 运行，也可 pytest 收集）。

验证命令：
    cd sciagent && SCILOOP_ENV=ci python apps/api/tests/test_shared_contract_alignment.py
    cd sciagent && SCILOOP_ENV=ci python -m pytest apps/api/tests/test_shared_contract_alignment.py -q

覆盖面（对应 docs/contracts/api.md §11）：
  1. A1 state.md：gates_passed 默认 {}（dict[stage, GateResult]），不是 []
  2. A1 state.md：checkpoint 保全 A1 新增 4 通道，不裁剪未知通道
  3. A1 state.md：GET state 脱敏时跳过 merge_map 的 __overwritten__ 留痕键
  4. A1 WORKLOG 00:38：tool_ledger 主键 (run_id, key) + calls_legacy_v1 归档表
  5. A9 dispatch.md：tasks 表具备编排域列（root_id/rq/budget/...）
  6. A9 dispatch.md：状态映射全集、blocked_reason 强制、负向分支
  7. A7：A3 不再拥有 data/ 与 docs/contracts/retrieval.md（避免覆盖真实 A7）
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

from apps.api.db import SqliteDatabase, now_iso  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402
from apps.api.services import dispatch_adapter as da  # noqa: E402
from apps.api.services.runs import (  # noqa: E402
    A1_NEW_CHANNELS, SCISTATE_CHANNELS, _scrub, make_checkpoint_blob,
)


class AlignmentTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "align.sqlite3"))
        initialize_all(self.db)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_01_gates_passed_is_dict_not_list(self) -> None:
        """真实 A1 state.md §2.5：gates_passed = dict[stage, GateResult]。"""
        cols = {r["name"]: r for r in self.db.query("PRAGMA table_info(runs)")}
        self.assertIn("gates_passed_json", cols)
        self.assertIn("'{}'", cols["gates_passed_json"]["dflt_value"] or "")
        from apps.api.services.runs import _jload
        self.assertEqual(_jload(None, {}), {})
        self.assertIsInstance(_jload(None, {}), dict)

    def test_02_checkpoint_keeps_a1_new_channels(self) -> None:
        """checkpoint 必须原样保全 A1 新增 4 通道 + 任意未知通道。"""
        state = {
            "run_id": "run_1", "stage": "intake",
            "hitl_required": {"trigger": "high_risk_plugin", "detail": "x"},
            "pending_collab": "literature",
            "insufficient_evidence": True,
            "format_report": {"ok": False, "issues": []},
            "some_future_channel": {"keep": "me"},
        }
        blob = make_checkpoint_blob(state, "run_1")
        cv = blob["channel_values"]
        for ch in A1_NEW_CHANNELS:
            self.assertIn(ch, cv, ch)
        self.assertIn("some_future_channel", cv)   # 不按白名单裁剪
        self.assertIn("hitl_required", SCISTATE_CHANNELS)
        self.assertEqual(cv["format_report"]["ok"], False)

    def test_03_scrub_skips_overwritten_marker(self) -> None:
        """merge_map 留痕键不得出现在 GET state 投影里；密钥类字段脱敏。"""
        obj = {
            "artifacts": {"__overwritten__": {"from": 1, "to": 2}, "intake": [{"a": 1}]},
            "api_key": "sk-secret", "errors": [{"raw_stack": "trace", "error": "boom"}],
        }
        out = _scrub(obj)
        self.assertNotIn("__overwritten__", out["artifacts"])
        self.assertEqual(out["api_key"], "***REDACTED***")
        self.assertEqual(out["errors"][0]["raw_stack"], "***REDACTED***")
        self.assertEqual(out["errors"][0]["error"], "boom")

    def test_04_tool_ledger_primary_key(self) -> None:
        """A1：ToolLedger 主键由 key 改为 (run_id, key)；旧库归档表存在。"""
        cols = self.db.query("PRAGMA table_info(tool_ledger)")
        names = {c["name"] for c in cols}
        self.assertEqual({"run_id", "key", "tenant_id", "payload_json", "created_at"}, names)
        pk = [c["name"] for c in cols if c["pk"]]
        self.assertEqual(pk, ["run_id", "key"], pk)
        self.assertTrue(self.db.query("SELECT name FROM sqlite_master WHERE name='calls_legacy_v1'"))
        ts = now_iso()
        self.db.execute("INSERT INTO tool_ledger(run_id,key,tenant_id,payload_json,created_at) "
                        "VALUES(?,?,?,?,?)", ("r1", "k1", "t1", "{}", ts))
        # 同一 key 在不同 run 允许共存（旧单列主键会冲突）
        self.db.execute("INSERT INTO tool_ledger(run_id,key,tenant_id,payload_json,created_at) "
                        "VALUES(?,?,?,?,?)", ("r2", "k1", "t1", "{}", ts))
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM tool_ledger"), 2)

    def test_05_tasks_have_a9_columns(self) -> None:
        """A9 dispatch.md：tasks 表具备编排域列。"""
        names = {c["name"] for c in self.db.query("PRAGMA table_info(tasks)")}
        required = {"root_id", "parent_id", "rq", "title", "description", "assignee",
                    "budget_json", "artifacts_json", "trace_json", "blocked_reason"}
        self.assertTrue(required <= names, required - names)

    def test_06_a9_state_mapping_and_blocked_reason(self) -> None:
        """A9 10 态 → A3 7 态全集映射；blocked_reason 强制具体原因。"""
        self.assertEqual(len(da.A9_TO_A3_STATE), 9)
        self.assertEqual(da.A9_TO_A3_STATE["dispatched"], "ready")
        self.assertEqual(da.A9_TO_A3_STATE["arbitration"], "blocked")
        self.assertEqual(da.A9_TO_A3_STATE["completed"], "done")
        row = da.from_a9({
            "task_id": "a1b2c3d4e5f6", "kind": "search", "status": "dispatched",
            "rq": "RQ-06", "inputs": {"query": "perovskite"}, "priority": 7,
            "depends_on": [], "blocked_reason": "",
        }, tenant_id="t1", run_id="run_1")
        self.assertEqual(row["state"], "ready")
        self.assertEqual(row["task_uid"], "a1b2c3d4e5f6")
        self.assertEqual(row["rq"], "RQ-06")
        self.assertEqual(da.to_a9(row)["status"], "dispatched")
        with self.assertRaises(da.DispatchAdapterError):
            da.validate_blocked_reason("无法分配")
        with self.assertRaises(da.DispatchAdapterError):
            da.from_a9({"task_id": "x", "kind": "search", "status": "blocked"}, "t1")
        with self.assertRaises(da.DispatchAdapterError):
            da.from_a9({"task_id": "x", "kind": "mystery", "status": "ready"}, "t1")
        with self.assertRaises(da.DispatchAdapterError):
            da.from_a9({"task_id": "x", "kind": "search", "status": "mystery"}, "t1")

    def test_07_respects_a7_owned_paths(self) -> None:
        """A3 不得越权向 data/ 写自有文件，也不得把 retrieval.md 换成记忆契约。

        共享根里 data/ 与 docs/contracts/retrieval.md 本就存在且归真实 A7；
        A3 工作区里则不应存在。两种环境都要通过，故按内容/文件名判定而非目录存在性。
        """
        a7_data = ROOT / "data"
        for name in ("memory_adapter.py", "_selftest_memory.py"):
            self.assertFalse((a7_data / name).exists(),
                             f"A3 不得在 A7 的 data/ 下写 {name}")
        ret = ROOT / "docs/contracts/retrieval.md"
        if ret.exists():
            first = ret.read_text(encoding="utf-8").splitlines()[0]
            self.assertIn("检索契约", first, "retrieval.md 必须仍是 A7 的检索契约")
            self.assertNotIn("记忆契约", first, "A3 的记忆契约不得占用该文件名")
        self.assertTrue((ROOT / "docs/contracts/memory.md").exists())
        self.assertTrue((ROOT / "kb/memory/context_filter.py").exists())
        mem = (ROOT / "docs/contracts/memory.md").read_text(encoding="utf-8")
        self.assertNotIn("状态**：A7 已签字、冻结", mem, "冒名签字必须已撤回")


if __name__ == "__main__":
    unittest.main(verbosity=2)
