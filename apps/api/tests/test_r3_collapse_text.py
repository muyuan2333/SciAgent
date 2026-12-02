"""r3 回归：collapse_llm_delta=true 时聚合出的 text 必须是纯正文，而非 dict repr。

真实生产者（orchestration/nodes.py:77、services/demo_executor.py:173）发的是
{"text": chunk, "seq": i, "stage": stage}；经 _buffer_frame / _expand 后帧 payload 变成
{"delta": <原始 payload>}。旧 _collapse 用 str(delta_val) 会把整个 dict 的 repr 当正文，
导致 GET /events/history?collapse_llm_delta=true 返回 "{'text': '...'}" 脏文本。
"""
from __future__ import annotations

import os
import tempfile
import unittest

os.environ.setdefault("SCILOOP_ENV", "ci")

from apps.api.db import SqliteDatabase
from apps.api.events import EventBus


class R3CollapseTextTest(unittest.TestCase):
    """覆盖批行 / 单行 / 字符串 delta 三种形态下的聚合文本正确性。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "test.sqlite3"))
        self.bus = EventBus(self.db)
        self.bus.db.initialize([
            "CREATE TABLE IF NOT EXISTS event_seq "
            "(run_id TEXT PRIMARY KEY, last_event_id INTEGER NOT NULL DEFAULT 0)"
        ])

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    @staticmethod
    def _producer_payload(chunk: str, i: int) -> dict:
        """与 orchestration/nodes.py:77 一致的真实生产者形态。"""
        return {"text": chunk, "seq": i, "stage": "a9.plan"}

    def _assert_batch_rows(self, run_id: str) -> None:
        rows = self.db.query(
            "SELECT event_id_end FROM run_events WHERE run_id=? AND type='llm.delta'",
            (run_id,))
        self.assertTrue(rows)
        self.assertTrue(any(r["event_id_end"] is not None for r in rows),
                        "用例必须覆盖 r3 批行（event_id_end 非 NULL）")

    def test_01_collapse_batch_row_text_is_plain(self) -> None:
        """r3 批行聚合后 text == 所有 chunk 拼接，且无 dict repr 痕迹。"""
        rid = "run_collapse_batch"
        chunks = ["研究目标", "与约束", "、检索式", "生成"]
        for i, c in enumerate(chunks):
            self.bus.append(rid, "llm.delta", "a9.plan", self._producer_payload(c, i))
        self.bus.flush(rid)
        self._assert_batch_rows(rid)

        hist = self.bus.read_history(rid, collapse_llm_delta=True)
        self.assertEqual(len(hist["items"]), 1)
        p = hist["items"][0]["payload"]
        self.assertEqual(p["text"], "".join(chunks))
        self.assertEqual(p["frame_count"], len(chunks))
        self.assertTrue(p["collapsed"])
        self.assertNotIn("{'", p["text"])
        self.assertNotIn("'", p["text"])
        self.assertNotIn("}", p["text"])

    def test_02_collapse_single_row_text_is_plain(self) -> None:
        """单帧未压缩行（event_id_end=NULL）同样取纯文本。"""
        rid = "run_collapse_single"
        self.bus.append(rid, "llm.delta", "a9.plan", self._producer_payload("只有一帧", 0))
        self.bus.flush(rid)
        rows = self.db.query("SELECT event_id_end FROM run_events WHERE run_id=?", (rid,))
        self.assertIsNone(rows[0]["event_id_end"])
        hist = self.bus.read_history(rid, collapse_llm_delta=True)
        self.assertEqual(hist["items"][0]["payload"]["text"], "只有一帧")
        self.assertEqual(hist["items"][0]["payload"]["frame_count"], 1)

    def test_03_collapse_splits_at_non_delta_event(self) -> None:
        """中间插入非 llm.delta 事件时分成两段，各自文本与 frame_count 正确。"""
        rid = "run_collapse_split"
        for i, c in enumerate(["A", "B"]):
            self.bus.append(rid, "llm.delta", "a9.plan", self._producer_payload(c, i))
        self.bus.append(rid, "tool.call", "n", {"name": "search"})
        for i, c in enumerate(["C", "D"]):
            self.bus.append(rid, "llm.delta", "a9.plan", self._producer_payload(c, i))
        self.bus.flush(rid)
        hist = self.bus.read_history(rid, collapse_llm_delta=True)
        collapsed = [e for e in hist["items"] if e["type"] == "llm.delta"]
        self.assertEqual([e["payload"]["text"] for e in collapsed], ["AB", "CD"])
        self.assertEqual([e["payload"]["frame_count"] for e in collapsed], [2, 2])
        self.assertIn("tool.call", [e["type"] for e in hist["items"]])

    def test_04_collapse_legacy_string_delta(self) -> None:
        """兼容旧测试数据 {"delta": "x"} 形态，聚合文本仍为纯字符串。"""
        rid = "run_collapse_legacy"
        for s in ["x", "y", "z"]:
            self.bus.append(rid, "llm.delta", "n", {"delta": s})
        self.bus.flush(rid)
        hist = self.bus.read_history(rid, collapse_llm_delta=True)
        self.assertEqual(hist["items"][0]["payload"]["text"], "xyz")

    def test_05_delta_text_helper_shapes(self) -> None:
        """_delta_text 兼容 dict.text / dict.delta.text / 字符串 / None / 嵌套 delta。"""
        self.assertEqual(EventBus._delta_text({"text": "正文"}), "正文")
        self.assertEqual(EventBus._delta_text({"delta": {"text": "嵌套"}}), "嵌套")
        self.assertEqual(EventBus._delta_text({"delta": "纯串"}), "纯串")
        self.assertEqual(EventBus._delta_text("直接串"), "直接串")
        self.assertEqual(EventBus._delta_text(None), "")
        self.assertEqual(EventBus._delta_text({"delta": {"delta": "旧形态"}}), "旧形态")
        self.assertEqual(EventBus._delta_text({"text": None}), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
