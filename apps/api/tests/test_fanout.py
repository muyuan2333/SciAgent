"""多 Agent 并行委派测试。

核心要证明的是**真并行**：4 路各耗时 T，总耗时应接近 T 而不是 4T。
用注入的 FakeRuntime（内部 sleep 释放 GIL）做确定性验证，再用 a2a_fixture
做一次真 HTTP 的回环，确认插件链路本身也能扛住并发。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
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
from apps.api.fanout import (FanoutError, MAX_CONCURRENCY, normalize_targets,  # noqa: E402
                             run_fanout)
from apps.api.schema import initialize_all  # noqa: E402
from apps.api.security import issue_token  # noqa: E402
from apps.api.tests import a2a_fixture  # noqa: E402

HDR_A = {"Authorization": f"Bearer {issue_token('tenant-fo-a', 'u-a', ['user', 'admin'])}"}
HDR_B = {"Authorization": f"Bearer {issue_token('tenant-fo-b', 'u-b', ['user'])}"}
TENANT = "tenant-fo-a"


class FakeRuntime:
    """按需 sleep 的 runtime 替身；invoke 的签名与 PluginRuntime 一致。"""

    def __init__(self, delay: float = 0.0, behavior=None) -> None:
        self.delay = delay
        self.behavior = behavior
        self.calls: list[dict] = []
        self._lock = threading.Lock()
        self.active = 0
        self.peak = 0

    def invoke(self, tenant_id, plugin_id, tool, params=None, actor="system",
               hitl_approved=False) -> dict:
        with self._lock:
            self.calls.append({"plugin_id": plugin_id, "tool": tool, "params": params})
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            if self.delay:
                time.sleep(self.delay)
            if self.behavior is not None:
                return self.behavior(plugin_id, params or {})
            return {"text": f"{plugin_id}:{(params or {}).get('goal', '')}"}
        finally:
            with self._lock:
                self.active -= 1


def _targets(n: int, **kwargs) -> list[dict]:
    return [{"plugin_id": f"agent{i}", "tool": "send",
             "params": {"goal": f"任务{i}"}, "label": f"路{i}", **kwargs}
            for i in range(n)]


# ============================================================ 真并行
class ParallelismTest(unittest.TestCase):
    def test_four_ways_run_concurrently(self):
        delay = 0.25
        rt = FakeRuntime(delay=delay)
        t0 = time.perf_counter()
        out = run_fanout(rt, TENANT, _targets(4), max_concurrency=4)
        elapsed = time.perf_counter() - t0

        self.assertTrue(out["ok"], out)
        self.assertEqual(out["summary"]["succeeded"], 4)
        # 串行需要 4×0.25=1.0s；并发应接近 0.25s
        self.assertLess(elapsed, delay * 4 * 0.75,
                        f"耗时 {elapsed:.2f}s 接近串行，没并行起来")
        self.assertGreaterEqual(rt.peak, 2, "同一时刻只有 1 路在跑")
        self.assertLess(out["summary"]["elapsed_ms"],
                        out["summary"]["serial_baseline_ms"],
                        "并发耗时应小于各路耗时之和")

    def test_concurrency_one_is_serial(self):
        delay = 0.2
        rt = FakeRuntime(delay=delay)
        out = run_fanout(rt, TENANT, _targets(3), max_concurrency=1)
        self.assertEqual(out["summary"]["concurrency"], 1)
        self.assertGreaterEqual(out["summary"]["elapsed_ms"], delay * 3 * 1000 * 0.9)
        self.assertEqual(rt.peak, 1, "并发度=1 时不应有重叠执行")

    def test_concurrency_is_clamped(self):
        rt = FakeRuntime()
        out = run_fanout(rt, TENANT, _targets(2), max_concurrency=99)
        self.assertEqual(out["summary"]["concurrency"], 2)     # 不超过路数
        out2 = run_fanout(rt, TENANT, _targets(MAX_CONCURRENCY + 2), max_concurrency=99)
        self.assertEqual(out2["summary"]["concurrency"], MAX_CONCURRENCY)

    def test_all_targets_invoked_exactly_once(self):
        rt = FakeRuntime()
        out = run_fanout(rt, TENANT, _targets(5), max_concurrency=5)
        self.assertEqual(len(rt.calls), 5)
        self.assertEqual(len({c["plugin_id"] for c in rt.calls}), 5)
        self.assertEqual([r["label"] for r in out["results"]], [f"路{i}" for i in range(5)])


# ============================================================ 失败隔离
class FailureIsolationTest(unittest.TestCase):
    def test_one_failure_does_not_kill_others(self):
        def behavior(plugin_id, params):
            if plugin_id == "agent1":
                return {"error": "A2A_FAILED", "message": "远端超时"}
            return {"text": f"ok-{plugin_id}"}
        out = run_fanout(FakeRuntime(behavior=behavior), TENANT, _targets(3))
        self.assertFalse(out["ok"])                            # 整体不算成功
        self.assertEqual(out["summary"]["succeeded"], 2)
        self.assertEqual(out["summary"]["failed"], 1)
        bad = [r for r in out["results"] if not r["ok"]][0]
        self.assertEqual(bad["error"], "A2A_FAILED")           # 业务错误码原样透出
        self.assertEqual(bad["message"], "远端超时")
        good = [r for r in out["results"] if r["ok"]]
        self.assertTrue(all(r["text"].startswith("ok-") for r in good))

    def test_unknown_error_code_is_normalised(self):
        out = run_fanout(FakeRuntime(behavior=lambda *_: {"error": "WEIRD_INTERNAL"}),
                         TENANT, _targets(1))
        self.assertEqual(out["results"][0]["error"], "INVOKE_FAILED")

    def test_degraded_plugin_reported(self):
        out = run_fanout(FakeRuntime(behavior=lambda *_: {"degraded": True,
                                                          "reason": "circuit_open"}),
                         TENANT, _targets(1))
        self.assertEqual(out["results"][0]["error"], "DEGRADED")

    def test_runtime_exception_isolated(self):
        def boom(*_):
            raise RuntimeError("注入的爆炸")
        out = run_fanout(FakeRuntime(behavior=boom), TENANT, _targets(2),
                         max_concurrency=2)
        self.assertEqual(out["summary"]["failed"], 2)
        self.assertEqual(out["results"][0]["error"], "INVOKE_FAILED")

    def test_slow_branch_times_out_without_blocking_others(self):
        def behavior(plugin_id, params):
            if plugin_id == "agent0":
                time.sleep(1.5)
            return {"text": f"ok-{plugin_id}"}
        t0 = time.perf_counter()
        out = run_fanout(FakeRuntime(behavior=behavior), TENANT, _targets(2),
                         max_concurrency=2, timeout_seconds=0.4)
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 1.2, "批次超时后不应继续等慢路")
        states = {r["plugin_id"]: r for r in out["results"]}
        self.assertEqual(states["agent0"]["error"], "TIMEOUT")
        self.assertTrue(states["agent1"]["ok"])

    def test_joined_text_marks_sources(self):
        out = run_fanout(FakeRuntime(), TENANT, _targets(2))
        self.assertIn("## 路0", out["joined_text"])
        self.assertIn("## 路1", out["joined_text"])


# ============================================================ 参数校验
class ValidationTest(unittest.TestCase):
    def test_empty_targets(self):
        with self.assertRaises(FanoutError):
            normalize_targets([])
        with self.assertRaises(FanoutError):
            normalize_targets("nope")

    def test_missing_plugin_id(self):
        with self.assertRaises(FanoutError):
            normalize_targets([{"tool": "send"}])

    def test_duplicate_labels_rejected(self):
        with self.assertRaises(FanoutError) as ctx:
            normalize_targets([{"plugin_id": "a", "tool": "send"},
                               {"plugin_id": "a", "tool": "send"}])
        self.assertIn("重复", str(ctx.exception))

    def test_too_many_targets(self):
        with self.assertRaises(FanoutError):
            normalize_targets([{"plugin_id": f"p{i}", "label": f"l{i}"} for i in range(20)])

    def test_default_tool_and_label(self):
        targets = normalize_targets([{"plugin_id": "a2a.x"}])
        self.assertEqual(targets[0].tool, "send")
        self.assertEqual(targets[0].display_label(), "a2a.x:send")


# ============================================================ 路由 + 事件
class ApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "fanout.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.fake = FakeRuntime()
        self.app.state.plugins = self.fake        # 顶部替身，绕开真实插件表
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _make_run(self, run_uid: str, tenant: str = TENANT) -> None:
        ts = "2026-11-09T00:00:00.000Z"
        self.db.execute(
            "INSERT INTO runs(run_uid,tenant_id,user_id,goal,status,state_json,version,"
            "brief_json,kb_ids_json,stage,gates_passed_json,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_uid, tenant, "u-a", "g", "running", "{}", 1, "{}", "[]",
             "intake", "{}", ts, ts))

    def test_fanout_endpoint(self):
        resp = self.client.post("/v1/agents/fanout",
                                json={"targets": _targets(3), "max_concurrency": 3},
                                headers=HDR_A)
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["summary"]["total"], 3)
        self.assertEqual(len(body["results"]), 3)

    def test_fanout_rejects_empty(self):
        resp = self.client.post("/v1/agents/fanout", json={"targets": []}, headers=HDR_A)
        self.assertEqual(resp.status_code, 400)

    def test_run_id_must_belong_to_tenant(self):
        self._make_run("run_other", tenant="tenant-fo-b")
        resp = self.client.post("/v1/agents/fanout",
                                json={"targets": _targets(1), "run_id": "run_other"},
                                headers=HDR_A)
        self.assertEqual(resp.status_code, 404)

    def test_events_projected_to_run_stream(self):
        self._make_run("run_fo_1")
        resp = self.client.post("/v1/agents/fanout",
                                json={"targets": _targets(2), "run_id": "run_fo_1"},
                                headers=HDR_A)
        self.assertEqual(resp.status_code, 200, resp.text)
        events = self.bus.read_history("run_fo_1", 0, 200)["items"]
        types = [e["type"] for e in events]
        self.assertIn("stage.changed", types)
        self.assertEqual(types.count("tool.call"), 2)
        self.assertEqual(types.count("tool.result"), 2)
        stages = [e["payload"].get("status") for e in events
                  if e["type"] == "stage.changed"]
        self.assertEqual(stages, ["started", "joined"])
        self.assertTrue(all(e["node"].startswith("a3.fanout") for e in events))

    def test_no_run_id_means_no_events(self):
        before = int(self.db.scalar("SELECT COUNT(*) FROM run_events") or 0)
        self.client.post("/v1/agents/fanout", json={"targets": _targets(1)},
                         headers=HDR_A)
        after = int(self.db.scalar("SELECT COUNT(*) FROM run_events") or 0)
        self.assertEqual(after, before)


# ============================================================ 真 HTTP 回环
class A2AEndToEndTest(unittest.TestCase):
    """用仓库内的 a2a_fixture 起真远端，验证插件链路能扛并发与部分失败。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.srv = a2a_fixture.serve(0)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "fanout_a2a.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _register(self, plugin_id: str, skills: list[str], timeout: float = 15) -> None:
        manifest = {
            "plugin_id": plugin_id, "name": f"远端 {plugin_id}", "version": "1.0.0",
            "author": "test",
            "entry": {"type": "a2a", "url": self.base, "tools": skills,
                      "bearer": a2a_fixture.TOKEN, "task_timeout": timeout},
            "permissions": [], "data_policy": {"outbound": "metadata", "regions": ["cn"]},
            "risk_level": "low", "rate_limit": {"rps": 50, "daily": 1000},
        }
        resp = self.client.post("/v1/plugins/manifests", json=manifest, headers=HDR_A)
        self.assertEqual(resp.status_code, 201, resp.text)

    def test_two_agents_delegated_in_parallel(self):
        self._register("a2a.p1", ["echo"])
        self._register("a2a.p2", ["echo"])
        resp = self.client.post("/v1/agents/fanout", json={
            "targets": [
                {"plugin_id": "a2a.p1", "tool": "echo", "params": {"text": "甲"},
                 "label": "甲"},
                {"plugin_id": "a2a.p2", "tool": "echo", "params": {"text": "乙"},
                 "label": "乙"},
            ],
            "max_concurrency": 2, "timeout_seconds": 40,
        }, headers=HDR_A)
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["summary"]["succeeded"], 2)
        self.assertIn("甲", body["joined_text"])
        self.assertIn("乙", body["joined_text"])

    def test_failed_agent_does_not_block_successful_one(self):
        self._register("a2a.good", ["echo"])
        # slow 永不完成，客户端 2s 超时 → 这一路失败，另一路照常成功
        self._register("a2a.stuck", ["slow"], timeout=2)
        resp = self.client.post("/v1/agents/fanout", json={
            "targets": [
                {"plugin_id": "a2a.good", "tool": "echo", "params": {"text": "好"},
                 "label": "好的"},
                {"plugin_id": "a2a.stuck", "tool": "slow", "params": {"text": "卡住"},
                 "label": "卡住的"},
            ],
            "max_concurrency": 2, "timeout_seconds": 30,
        }, headers=HDR_A)
        body = resp.json()
        self.assertFalse(body["ok"])
        by_label = {r["label"]: r for r in body["results"]}
        self.assertTrue(by_label["好的"]["ok"])
        self.assertEqual(by_label["卡住的"]["error"], "A2A_FAILED")


if __name__ == "__main__":
    unittest.main()
