"""r3 batch-row compression 验证测试（核心）

验证事件总线对 llm.delta 帧的批压缩是否符合所有契约不变量。
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("SCILOOP_ENV", "ci")
ROOT = Path(__file__).resolve().parents[3]

from apps.api.db import SqliteDatabase
from apps.api.events import EventBus


class R3BatchRowsTest(unittest.TestCase):
    """测试 r3 batch-row compression 的完整行为。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "test.sqlite3"))
        self.bus = EventBus(self.db)
        self.bus.db.initialize(["CREATE TABLE IF NOT EXISTS event_seq (run_id TEXT PRIMARY KEY, last_event_id INTEGER NOT NULL DEFAULT 0)"])

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    @classmethod
    def _make_bus_with_batch_size(cls, db, size: int) -> EventBus:
        """创建一个 batch_size 为指定的 EventBus 子实例。"""
        class MockBus(EventBus):
            @property
            def _batch_size(self):
                return size
        return MockBus(db)

    def test_01_single_delta_not_batched(self) -> None:
        """单个 llm.delta 不压缩，event_id_end=NULL。"""
        rid = "run_x"
        ev = self.bus.append(rid, "llm.delta", "n", {"delta": "a"})
        self.bus.flush(rid)
        rows = self.db.query("SELECT * FROM run_events WHERE run_id=?", (rid,))
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["event_id"], ev["event_id"])
        self.assertIsNone(row["event_id_end"])
        self.assertEqual(row["type"], "llm.delta")
        events = self.bus.read_after(rid, 0, 100)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_id"], ev["event_id"])

    def test_02_batch_by_size(self) -> None:
        """攒够 batch_size 时自动落批行，event_id_end 为最大 event_id。"""
        size = 5
        rid = "run_y"
        bus = self._make_bus_with_batch_size(self.db, size)
        ids = []
        for i in range(size):
            ev = bus.append(rid, "llm.delta", "n", {"delta": f"x{i}"})
            ids.append(ev["event_id"])
        bus.flush(rid)
        rows = self.db.query("SELECT * FROM run_events WHERE run_id=? ORDER BY event_id", (rid,))
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["event_id"], ids[0])
        self.assertEqual(row["event_id_end"], ids[-1])
        import json
        payload = json.loads(row["payload_json"])
        self.assertIn("deltas", payload)
        self.assertEqual(len(payload["deltas"]), size)
        for idx, d in enumerate(payload["deltas"]):
            self.assertEqual(d["event_id"], ids[idx])
            self.assertIn("delta", d)
        events = bus.read_after(rid, 0, 100)
        self.assertEqual(len(events), size)
        for i, ev in enumerate(events):
            self.assertEqual(ev["event_id"], ids[i])

    def test_03_multi_run_isolation(self) -> None:
        """不同 run 的批行互不干扰。"""
        size = 3
        rid1 = "run_1"
        rid2 = "run_2"
        bus1 = self._make_bus_with_batch_size(self.db, size)
        bus2 = self._make_bus_with_batch_size(self.db, size)
        for i in range(size):
            bus1.append(rid1, "llm.delta", "n", {"delta": f"1{i}"})
            bus2.append(rid2, "llm.delta", "n", {"delta": f"2{i}"})
        bus1.flush()
        bus2.flush()
        r1 = self.db.query("SELECT COUNT(*) as c FROM run_events WHERE run_id=?", (rid1,))
        r2 = self.db.query("SELECT COUNT(*) as c FROM run_events WHERE run_id=?", (rid2,))
        self.assertEqual(int(r1[0]["c"]), 1)
        self.assertEqual(int(r2[0]["c"]), 1)
        ev1 = bus1.read_after(rid1, 0, 100)
        ev2 = bus2.read_after(rid2, 0, 100)
        self.assertEqual(len(ev1), size)
        self.assertEqual(len(ev2), size)

    def test_04_non_llm_delta_flushes_current(self) -> None:
        """非 llm.delta 事件到来时，先落盘当前批，再插入单行。"""
        size = 5
        rid = "run_z"
        bus = self._make_bus_with_batch_size(self.db, size)
        for i in range(3):
            bus.append(rid, "llm.delta", "n", {"delta": f"d{i}"})
        bus.append(rid, "node.started", "init", {"step": 1})
        bus.flush(rid)
        rows = self.db.query("SELECT * FROM run_events WHERE run_id=? ORDER BY event_id", (rid,))
        self.assertEqual(len(rows), 2)
        self.assertIsNotNone(rows[0]["event_id_end"])
        self.assertEqual(rows[0]["type"], "llm.delta")
        self.assertIsNone(rows[1]["event_id_end"])
        self.assertEqual(rows[1]["type"], "node.started")

    def test_05_reading_after_cursor_across_batch(self) -> None:
        """从批中间游标读取时，能精确只返回 event_id > n 的帧。"""
        size = 5
        rid = "run_b"
        bus = self._make_bus_with_batch_size(self.db, size)
        ids = []
        for i in range(10):
            ev = bus.append(rid, "llm.delta", "n", {"delta": f"x{i}"})
            ids.append(ev["event_id"])
        bus.flush(rid)
        events = bus.read_after(rid, after_event_id=2, limit=100)
        event_ids = [ev["event_id"] for ev in events]
        self.assertGreaterEqual(len(event_ids), 7)
        if len(event_ids) > 0:
            self.assertGreater(event_ids[0], 2)
        self.assertEqual(event_ids[-1], ids[-1])

    def test_06_is_cursor_alive_in_batch(self) -> None:
        """游标落在批行中间也是合法的（`event_id <= cursor <= event_id_end`）。"""
        size = 5
        rid = "run_c"
        bus = self._make_bus_with_batch_size(self.db, size)
        ids = []
        for i in range(10):
            ev = bus.append(rid, "llm.delta", "n", {"delta": f"x{i}"})
            ids.append(ev["event_id"])
        bus.flush(rid)
        self.assertTrue(bus.is_cursor_alive(rid, 2))
        self.assertTrue(bus.is_cursor_alive(rid, 5))
        self.assertTrue(bus.is_cursor_alive(rid, 0))
        self.assertFalse(bus.is_cursor_alive(rid, 999))

    def test_07_non_compressed_events_one_row(self) -> None:
        """非 llm.delta 事件始终一帧一行。"""
        rid = "run_d"
        types = ["node.started", "node.finished", "tool.call", "run.finished"]
        for t in types:
            self.bus.append(rid, t, "n", {"key": "val"})
        self.bus.flush(rid)
        rows = self.db.query("SELECT * FROM run_events WHERE run_id=? ORDER BY event_id", (rid,))
        for r in rows:
            self.assertIsNone(r["event_id_end"])
            self.assertIn(r["type"], types)

    def test_08_flush_cleans_memory(self) -> None:
        """flush() 后，内存批被清空，下次 append 不会重复写同一行。"""
        size = 5
        rid = "run_e"
        bus = self._make_bus_with_batch_size(self.db, size)
        for i in range(3):
            bus.append(rid, "llm.delta", "n", {"delta": f"x{i}"})
        self.assertIsNotNone(bus._batches.get(rid))
        bus.flush(rid)
        self.assertIsNone(bus._batches.get(rid))
        rows = self.db.query("SELECT COUNT(*) as c FROM run_events WHERE run_id=?", (rid,))
        self.assertEqual(int(rows[0]["c"]), 1)

    def test_09_read_history_collapse_llm_delta(self) -> None:
        """history 回放时，可开启 collapse_llm_delta。"""
        size = 5
        rid = "run_f"
        bus = self._make_bus_with_batch_size(self.db, size)
        ids = []
        for i in range(10):
            ev = bus.append(rid, "llm.delta", "n", {"delta": f"x{i}"})
            ids.append(ev["event_id"])
        bus.flush(rid)
        hist = bus.read_history(rid, after_event_id=0, limit=100, collapse_llm_delta=False)
        self.assertEqual(len(hist["items"]), 10)
        # 收敛后所有连续 llm.delta 合并为 1 项
        hist_c = bus.read_history(rid, after_event_id=0, limit=100, collapse_llm_delta=True)
        self.assertEqual(len(hist_c["items"]), 1)
        self.assertIn("frame_count", hist_c["items"][0]["payload"])

    def test_10_replay_event_from_batch(self) -> None:
        """幂等生产：从批行中重放指定 event_id 的帧，能正确返回。"""
        size = 5
        rid = "run_g"
        bus = self._make_bus_with_batch_size(self.db, size)
        ids = []
        for i in range(10):
            ev = bus.append(rid, "llm.delta", "n", {"delta": f"x{i}"})
            ids.append(ev["event_id"])
        bus.flush(rid)
        ev3 = bus._replay_event(rid, ids[3])
        self.assertEqual(ev3["event_id"], ids[3])
        self.assertEqual(ev3["type"], "llm.delta")
        self.assertIsInstance(ev3["payload"], dict)
        ev99 = bus._replay_event(rid, 999)
        self.assertEqual(ev99, {})

    def test_11_batch_row_coverage_over_200_events(self) -> None:
        """大量事件下，read_after 能正确获取所有帧。"""
        size = 16
        rid = "run_h"
        bus = self._make_bus_with_batch_size(self.db, size)
        for i in range(100):
            bus.append(rid, "llm.delta", "n", {"delta": f"x{i}"})
        bus.flush(rid)
        rows = self.db.query("SELECT COUNT(*) as c FROM run_events WHERE run_id=?", (rid,))
        expected_rows = (100 + size - 1) // size
        self.assertEqual(int(rows[0]["c"]), expected_rows)
        all_ev = bus.read_after(rid, 0, 200)
        self.assertEqual(len(all_ev), 100)

    def test_12_latest_id_is_max_of_batch_end(self) -> None:
        """latest_id 返回批行的 event_id_end 而非 event_id。"""
        size = 5
        rid = "run_i"
        bus = self._make_bus_with_batch_size(self.db, size)
        for i in range(10):
            bus.append(rid, "llm.delta", "n", {"delta": f"x{i}"})
        bus.flush(rid)
        latest = bus.latest_id(rid)
        self.assertEqual(latest, 10)

    def test_13_cursor_alive_boundary(self) -> None:
        """游标恰好在批行结束时的行为。"""
        size = 3
        rid = "run_j"
        bus = self._make_bus_with_batch_size(self.db, size)
        for i in range(6):
            bus.append(rid, "llm.delta", "n", {"delta": f"x{i}"})
        bus.flush(rid)
        self.assertTrue(bus.is_cursor_alive(rid, 3))
        self.assertTrue(bus.is_cursor_alive(rid, 6))
        self.assertTrue(bus.is_cursor_alive(rid, 4))
        self.assertTrue(bus.is_cursor_alive(rid, 5))

    def test_14_read_after_with_limit(self) -> None:
        """read_after 的 limit 限制总帧数，而不是行数。"""
        size = 5
        rid = "run_l"
        bus = self._make_bus_with_batch_size(self.db, size)
        for i in range(20):
            bus.append(rid, "llm.delta", "n", {"delta": f"x{i}"})
        bus.flush(rid)
        evs = bus.read_after(rid, 0, limit=10)
        self.assertEqual(len(evs), 10)

    def test_15_iter_since_yields_correct_frames(self) -> None:
        """iter_since 迭代器能正确返回所有帧，且 break 时状态正确。"""
        import threading
        rid = "run_m"
        for i in range(5):
            self.bus.append(rid, "llm.delta", "n", {"delta": f"x{i}"})
        stop = threading.Event()
        found = []
        for ev in self.bus.iter_since(rid, 0, stop, poll_seconds=0.01, batch=100):
            found.append(ev["event_id"])
            if len(found) >= 4:
                stop.set()
                break
        self.assertEqual(len(found), 4)
        self.assertEqual(found, list(range(1, 5)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
