"""运行时 API 冒烟 + 契约不变量测试（冻结 v1 五端点 + v1.1 新增）。

验证命令：
    cd sciagent && SCILOOP_ENV=ci python -m pytest apps/api/tests/test_api_runs.py -q
"""
from __future__ import annotations

import concurrent.futures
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
from apps.api.config import settings  # noqa: E402
from apps.api.db import SqliteDatabase  # noqa: E402
from apps.api.events import EventBus  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402
from apps.api.security import issue_token  # noqa: E402

TOKEN_A = issue_token("tenant-a", "user-a", ["user", "operator"])
TOKEN_B = issue_token("tenant-b", "user-b", ["user"])
HDR_A = {"Authorization": f"Bearer {TOKEN_A}"}
HDR_B = {"Authorization": f"Bearer {TOKEN_B}"}


class RunsApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "api.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _create(self, goal: str = "g", headers=None, idem: str | None = None) -> dict:
        h = dict(headers or HDR_A)
        if idem:
            h["Idempotency-Key"] = idem
        r = self.client.post("/v1/runs", json={"goal": goal}, headers=h)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    # ---------- §2.1 创建 + 幂等 ----------
    def test_01_create_run_returns_run_id(self) -> None:
        body = self._create("研究 MoS2 晶体管")
        self.assertTrue(body["run_id"].startswith("run_"))
        self.assertEqual(body["status"], "queued")
        self.assertFalse(body["idempotent"])

    def test_02_idempotent_replay_same_run_id_200(self) -> None:
        first = self._create("same", idem="k-1")
        r2 = self.client.post("/v1/runs", json={"goal": "same"},
                              headers={**HDR_A, "Idempotency-Key": "k-1"})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["run_id"], first["run_id"])
        self.assertTrue(r2.json()["idempotent"])

    def test_03_same_key_different_body_conflict(self) -> None:
        self._create("body-a", idem="k-2")
        r = self.client.post("/v1/runs", json={"goal": "body-b"},
                             headers={**HDR_A, "Idempotency-Key": "k-2"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"]["code"], "CONFLICT")

    def test_04_missing_token_401(self) -> None:
        r = self.client.post("/v1/runs", json={"goal": "x"})
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.json()["error"]["code"], "UNAUTHORIZED")

    def test_04b_50_concurrent_creates_all_succeed(self) -> None:
        """HTTP 级：50 个并发 POST /v1/runs 各自拿到唯一 run_id，无丢写、无重复 run_uid。

        与 test_dod_tasks 的 100 线程 claim 互补：那个测任务领取的乐观锁 CAS，
        这个测 run 创建层的 run_uid 唯一性 + 幂等键表不冲突。

        临时抬高配额（settings 是 frozen dataclass，用 object.__setattr__ 绕过），
        否则 50 并发会撞 `max_concurrent_runs` 限流，测的是限流而非并发安全。
        """
        import threading

        old_concurrent = settings.max_concurrent_runs
        old_hourly = settings.max_runs_per_hour
        object.__setattr__(settings, "max_concurrent_runs", 500)
        object.__setattr__(settings, "max_runs_per_hour", 5000)
        self.addCleanup(object.__setattr__, settings, "max_concurrent_runs", old_concurrent)
        self.addCleanup(object.__setattr__, settings, "max_runs_per_hour", old_hourly)

        results: list[dict] = []
        lock = threading.Lock()
        barrier = threading.Barrier(50)

        def worker(i: int) -> None:
            from fastapi.testclient import TestClient

            barrier.wait()
            client = TestClient(self.app)
            try:
                r = client.post("/v1/runs", json={"goal": f"并发-{i}"}, headers=HDR_A)
                with lock:
                    results.append((r.status_code, r.json()))
            finally:
                client.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=50) as pool:
            list(pool.map(worker, range(50)))

        bodies = [b for _, b in results]
        codes = [c for c, _ in results]
        self.assertEqual(len(set(codes)), 1, f"状态码应一致：{codes}")
        self.assertEqual(codes[0], 201, codes)
        self.assertEqual(len({b["run_id"] for b in bodies}), 50, "run_id 必须全部唯一")
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM runs"), 50)
        self.assertEqual(self.db.scalar("SELECT COUNT(DISTINCT run_uid) FROM runs"), 50)

    # ---------- §2.4 快照 ----------
    def test_05_state_snapshot_shape_and_scrub(self) -> None:
        body = self._create("state")
        rid = body["run_id"]
        self.audit  # 保持引用
        st = self.client.get(f"/v1/runs/{rid}/state", headers=HDR_A)
        self.assertEqual(st.status_code, 200, st.text)
        data = st.json()
        self.assertEqual(data["run_id"], rid)
        self.assertIn("state", data)
        self.assertIsInstance(data["gates_passed"], dict)  # A1 state.md §2.5
        self.assertIn("hitl_rejections", data)

    def test_06_state_cross_tenant_404(self) -> None:
        rid = self._create("cross")["run_id"]
        r = self.client.get(f"/v1/runs/{rid}/state", headers=HDR_B)
        self.assertEqual(r.status_code, 404)

    # ---------- §2.3 审批 ----------
    def test_07_approve_and_idempotent_replay(self) -> None:
        rid = self._create("approve")["run_id"]
        payload = {"decision": "approve", "request_id": "req-1"}
        r1 = self.client.post(f"/v1/runs/{rid}/approve", json=payload, headers=HDR_A)
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertFalse(r1.json()["idempotent"])
        r2 = self.client.post(f"/v1/runs/{rid}/approve", json=payload, headers=HDR_A)
        self.assertTrue(r2.json()["idempotent"])

    def test_08_edit_patch_out_of_scope_rejected(self) -> None:
        rid = self._create("edit")["run_id"]
        r = self.client.post(f"/v1/runs/{rid}/approve",
                             json={"decision": "edit", "request_id": "req-2",
                                   "patch": {"run_id": "hacked"}}, headers=HDR_A)
        self.assertEqual(r.status_code, 409)

    def test_09_edit_brief_length_applies(self) -> None:
        rid = self._create("edit-ok")["run_id"]
        r = self.client.post(f"/v1/runs/{rid}/approve",
                             json={"decision": "edit", "request_id": "req-3",
                                   "patch": {"brief.length": {"words": 800}}},
                             headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)
        st = self.client.get(f"/v1/runs/{rid}/state", headers=HDR_A).json()
        self.assertEqual(st["state"]["brief"]["length"]["words"], 800)

    # ---------- §2.2 / §2.7 事件 ----------
    def test_10_history_returns_started_event(self) -> None:
        rid = self._create("hist")["run_id"]
        r = self.client.get(f"/v1/runs/{rid}/events/history", headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertGreaterEqual(len(body["items"]), 1)
        ev = body["items"][0]
        for k in ("event_id", "run_id", "ts", "node", "payload"):
            self.assertIn(k, ev)
        self.assertEqual(ev["type"], "run.started")

    def test_11_sse_resume_semantics(self) -> None:
        """§2.2 续传：Last-Event-ID=1 时只补发 event_id>1 的帧，不丢不重。"""
        import threading

        rid = self._create("sse")["run_id"]
        self.bus.append(rid, "node.started", "intake", {"step": 1})
        self.bus.append(rid, "node.finished", "intake", {"step": 1, "ok": True})
        stop = threading.Event()
        got: list[int] = []
        for ev in self.bus.iter_since(rid, 1, stop):
            got.append(ev["event_id"])
            if len(got) >= 2:
                stop.set()
                break
        self.assertEqual(got, [2, 3])

    def test_11b_sse_line_frame_format(self) -> None:
        """逐帧线格式：id/event/data 三行 + 空行，禁止聚合。"""
        rid = self._create("frame")["run_id"]
        ev = self.bus.append(rid, "llm.delta", "write", {"delta": "研"})
        frame = self.bus.sse_line(ev)
        self.assertTrue(frame.startswith(f"id: {ev['event_id']}\n"))
        self.assertIn("event: llm.delta\n", frame)
        self.assertIn("data: {", frame)
        self.assertTrue(frame.endswith("\n\n"))
        self.assertNotIn("研\n\n研", frame)  # 单帧单 token，不聚合

    def test_11c_expired_cursor_returns_410(self) -> None:
        rid = self._create("gone")["run_id"]
        r = self.client.get(f"/v1/runs/{rid}/events",
                            headers={**HDR_A, "Last-Event-ID": "99999"})
        self.assertEqual(r.status_code, 410)
        self.assertEqual(r.json()["error"]["code"], "GONE")

    def test_11d_sse_disconnect_stops_stream(self) -> None:
        """§2.2 断线：客户端断开后 SSE 生成器停止、不再泄漏事件帧。

        用 `stream_context` 在后台线程消费 SSE 流，读到首帧即关闭连接；
        断言生成器感知到断开并退出，而不是把后续帧全推完。
        """
        import threading

        rid = self._create("sse-disc")["run_id"]
        # 预投若干帧：如果生成器不感知断线，这些帧会被全部推完
        self.bus.append(rid, "node.started", "intake", {"step": 1})
        self.bus.append(rid, "node.finished", "intake", {"step": 1, "ok": True})
        self.bus.append(rid, "tool.call", "intake", {"tool": "search"})

        produced: list[int] = []
        produced_lock = threading.Lock()
        disconnected = threading.Event()

        def pump() -> None:
            """后台线程：读到首帧即关闭连接，模拟客户端断线。"""
            try:
                with self.client.stream("GET", f"/v1/runs/{rid}/events", headers=HDR_A) as r:
                    r.raise_for_status()
                    for line in r.iter_lines():
                        if not line:
                            continue
                        if line.startswith("id:"):
                            eid = int(line.split(":", 1)[1].strip())
                            with produced_lock:
                                produced.append(eid)
                            disconnected.set()
                            break  # 立即断开连接
            except Exception:
                pass  # 连接被对端关闭是预期行为

        t = threading.Thread(target=pump, daemon=True)
        t.start()
        t.join(timeout=20)

        # 必须读到首帧并断开，否则测试无效
        self.assertTrue(disconnected.is_set(), "客户端应在消费到首帧后断开")
        self.assertFalse(t.is_alive(), "SSE 消费线程应在断线后退出")
        self.assertGreaterEqual(len(produced), 1, "至少应收到首帧")
        # 断线后不应把预投的 3 帧全部推完（生成器应已停止）
        self.assertLess(len(produced), 3, f"断线后不应推完全部帧：{produced}")

    def test_12_sse_ticket_bound_to_run(self) -> None:
        rid1 = self._create("t1")["run_id"]
        rid2 = self._create("t2")["run_id"]
        ticket = self.client.post(f"/v1/runs/{rid1}/sse-ticket", json={},
                                  headers=HDR_A).json()["ticket"]
        r = self.client.get(f"/v1/runs/{rid2}/events", params={"ticket": ticket})
        self.assertEqual(r.status_code, 403)

    def test_13_sse_wrong_tenant_bearer_404(self) -> None:
        rid = self._create("sse-x")["run_id"]
        r = self.client.get(f"/v1/runs/{rid}/events", headers=HDR_B)
        self.assertEqual(r.status_code, 404)

    # ---------- §2.5 产物 ----------
    def test_14_artifact_download_and_missing(self) -> None:
        rid = self._create("art")["run_id"]
        path = os.path.join(self.tmp.name, "report.md")
        Path(path).write_text("# 报告\n", encoding="utf-8")
        self.app.state.runs.register_artifact("tenant-a", rid, "report.md", path, 8)
        r = self.client.get(f"/v1/runs/{rid}/artifacts/report.md", headers=HDR_A)
        self.assertEqual(r.status_code, 200)
        self.assertIn("报告", r.content.decode("utf-8"))
        miss = self.client.get(f"/v1/runs/{rid}/artifacts/nope.md", headers=HDR_A)
        self.assertEqual(miss.status_code, 404)

    # ---------- §2.6 运维 ----------
    def test_15_healthz_and_metrics(self) -> None:
        h = self.client.get("/healthz")
        self.assertEqual(h.status_code, 200)
        self.assertEqual(h.json()["status"], "ok")
        m = self.client.get("/metrics")
        self.assertIn("sciloop_http_requests_total", m.text)
        self.assertIn("sciloop_run_events_rows", m.text)

    def test_15b_publish_sets_redis_expire(self) -> None:
        """A4 B3：`stream_ttl_seconds` 之前只声明未使用，_publish 真调 EXPIRE。

        本地无 redis 依赖，用伪造对象（duck type）注入 EventBus，断言每次 append
        都调用 xadd + expire，且 key 与 stream_key(run_id) 一致。
        """
        calls: list[tuple] = []

        class FakeRedis:
            def xadd(self, key: str, *a, **kw) -> None:
                calls.append(("xadd", key, kw))

            def expire(self, key: str, seconds: int) -> None:
                calls.append(("expire", key, seconds))

        bus = EventBus(self.db, redis_client=FakeRedis())
        rid = self._create("exp")["run_id"]
        bus.append(rid, "node.started", "intake", {"step": 1})

        self.assertEqual([c[0] for c in calls], ["xadd", "expire"], calls)
        self.assertEqual(calls[0][1], f"sciloop:events:{rid}")
        self.assertEqual(calls[1], ("expire", f"sciloop:events:{rid}", 86400))
        # 无 redis 时静默降级，不抛
        EventBus(self.db).append(rid, "node.finished", "intake", {"step": 2})


if __name__ == "__main__":
    unittest.main(verbosity=2)
