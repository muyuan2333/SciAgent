"""任务服务与作业队列的 HTTP 层回归测试（契约 §3 / §4）。

验证命令：
    cd sciagent && SCILOOP_ENV=ci python -m pytest apps/api/tests/test_api_tasks_jobs.py -q
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

os.environ.setdefault("SCILOOP_ENV", "ci")
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from apps.api.app import create_app  # noqa: E402
from apps.api.audit import AuditLog  # noqa: E402
from apps.api.db import SqliteDatabase  # noqa: E402
from apps.api.events import EventBus  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402
from apps.api.security import issue_token  # noqa: E402

TOKEN_A = issue_token("tenant-a", "user-a", ["user", "operator"])
TOKEN_B = issue_token("tenant-b", "user-b", ["user"])
TOKEN_OP = issue_token("tenant-a", "op-x", ["operator"])
HDR_A = {"Authorization": f"Bearer {TOKEN_A}"}
HDR_B = {"Authorization": f"Bearer {TOKEN_B}"}
HDR_OP = {"Authorization": f"Bearer {TOKEN_OP}"}


class TasksJobsApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "tj.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    # ---------- §3 任务创建 ----------
    def test_01_create_task_and_idempotent(self) -> None:
        r = self.client.post("/v1/tasks", json={"type": "lit_search", "payload": {"q": "MoS2"}},
                             headers=HDR_A)
        self.assertEqual(r.status_code, 201, r.text)
        self.assertTrue(r.json()["task_uid"].startswith("task_"))
        # 契约 §166：无依赖的任务创建即 `ready`，可被立即领取；`pending` 只用于 depends_on 非空时
        self.assertEqual(r.json()["state"], "ready")

        r2 = self.client.post("/v1/tasks", json={"type": "lit_search", "payload": {"q": "MoS2"}},
                              headers={**HDR_A, "Idempotency-Key": "k1"})
        self.assertEqual(r2.status_code, 201)
        r3 = self.client.post("/v1/tasks", json={"type": "lit_search", "payload": {"q": "MoS2"}},
                              headers={**HDR_A, "Idempotency-Key": "k1"})
        self.assertEqual(r3.status_code, 200)
        self.assertTrue(r3.json()["idempotent"])
        self.assertEqual(r3.json()["task_uid"], r2.json()["task_uid"])

    def test_02_batch_dag_blocks_downstream(self) -> None:
        r = self.client.post("/v1/tasks/batch", json={
            "tasks": [{"client_ref": "a", "type": "search"},
                      {"client_ref": "b", "type": "extract", "depends_on": ["a"]}]},
            headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)
        m = r.json()["mapping"]
        self.assertEqual(r.json()["topological_order"], ["a", "b"])
        a = self.client.get(f"/v1/tasks/{m['a']}", headers=HDR_A).json()
        b = self.client.get(f"/v1/tasks/{m['b']}", headers=HDR_A).json()
        self.assertEqual(a["state"], "ready")
        self.assertEqual(b["state"], "pending")

    # ---------- §3 claim 并发 ----------
    def test_03_20_concurrent_claim_only_one_wins(self) -> None:
        r = self.client.post("/v1/tasks", json={"type": "extract"}, headers=HDR_A)
        tid = r.json()["task_uid"]
        barrier = threading.Barrier(20)
        results: list[list] = []
        lock = threading.Lock()

        def worker(i: int) -> None:
            barrier.wait()
            got = self.client.post("/v1/tasks/claim", json={"worker_id": f"w-{i}"},
                                   headers=HDR_A).json()
            with lock:
                results.append(got.get("items", []))

        with ThreadPoolExecutor(max_workers=20) as pool:
            list(pool.map(worker, range(20)))

        winners = [g for g in results if g]
        self.assertEqual(len(winners), 1, f"应恰好 1 个 worker 领到，实际 {len(winners)}")
        self.assertEqual(winners[0][0]["task_uid"], tid)

    # ---------- §3 脱敏 ----------
    def test_04_task_detail_redacts_lease_token(self) -> None:
        tid = self.client.post("/v1/tasks", json={"type": "export"}, headers=HDR_A).json()["task_uid"]
        claim = self.client.post("/v1/tasks/claim", json={"worker_id": "w-redact"},
                                 headers=HDR_A).json()["items"][0]
        self.assertIn("lease_token", claim)  # claim 响应允许返回
        detail = self.client.get(f"/v1/tasks/{tid}", headers=HDR_A).json()
        self.assertNotIn("lease_token", detail, "任务详情必须脱敏 lease_token")
        self.assertIn("lease_until", detail)
        self.assertIn("state", detail)

    # ---------- §3 心跳 / 完成 / 租约失效 ----------
    def test_05_heartbeat_and_complete(self) -> None:
        tid = self.client.post("/v1/tasks", json={"type": "extract"}, headers=HDR_A).json()["task_uid"]
        token = self.client.post("/v1/tasks/claim", json={"worker_id": "w-hb"},
                                 headers=HDR_A).json()["items"][0]["lease_token"]
        hb = self.client.post(f"/v1/tasks/{tid}/heartbeat", json={"lease_token": token}, headers=HDR_A)
        self.assertEqual(hb.status_code, 200, hb.text)
        self.assertIn("lease_until", hb.json())
        c = self.client.post(f"/v1/tasks/{tid}/complete",
                             json={"lease_token": token, "result": {"ok": True}}, headers=HDR_A)
        self.assertEqual(c.status_code, 200, c.text)
        self.assertEqual(c.json()["state"], "done")

    def test_06_wrong_lease_token_409(self) -> None:
        tid = self.client.post("/v1/tasks", json={"type": "export"}, headers=HDR_A).json()["task_uid"]
        self.client.post("/v1/tasks/claim", json={"worker_id": "w-bad"}, headers=HDR_A)
        r = self.client.post(f"/v1/tasks/{tid}/complete",
                             json={"lease_token": "totally-wrong", "result": {}}, headers=HDR_A)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"]["code"], "TASK_LEASE_LOST")

    def test_07_lease_reap_back_to_ready(self) -> None:
        tid = self.client.post("/v1/tasks", json={"type": "extract"}, headers=HDR_A).json()["task_uid"]
        token = self.client.post("/v1/tasks/claim", json={"worker_id": "w-reap", "lease_ms": 150},
                                 headers=HDR_A).json()["items"][0]["lease_token"]
        import time
        time.sleep(0.35)
        r = self.client.post("/v1/tasks/reap", headers=HDR_OP)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertGreaterEqual(r.json()["count"], 1)
        detail = self.client.get(f"/v1/tasks/{tid}", headers=HDR_A).json()
        self.assertEqual(detail["state"], "ready")
        self.assertNotIn("lease_token", detail)
        # 旧 token 作废
        bad = self.client.post(f"/v1/tasks/{tid}/complete", json={"lease_token": token, "result": {}},
                               headers=HDR_A)
        self.assertEqual(bad.status_code, 409)

    # ---------- §3 改派 / 审计 ----------
    def test_08_reassign_writes_audit(self) -> None:
        tid = self.client.post("/v1/tasks", json={"type": "export"}, headers=HDR_A).json()["task_uid"]
        self.client.post("/v1/tasks/claim", json={"worker_id": "w-old"}, headers=HDR_A)
        r = self.client.post(f"/v1/tasks/{tid}/reassign",
                             json={"new_worker_id": "w-new", "reason": "原件损坏"}, headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["state"], "ready")
        self.assertEqual(r.json()["worker_id"], "w-new")
        # 审计表直查
        rows = self.db.query("SELECT * FROM audit_logs WHERE action=?", ("task.reassign",))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["actor"], "user-a")

    # ---------- §4 作业 ----------
    def test_09_submit_returns_job_id_queued_not_blocked(self) -> None:
        r = self.client.post("/v1/jobs", json={"kind": "simulation", "params": {"mol": "MoS2"}},
                             headers=HDR_A)
        self.assertEqual(r.status_code, 202, r.text)
        self.assertIn("job_id", r.json())
        self.assertEqual(r.json()["state"], "queued")

    def test_10_cancel_idempotent_and_resources_released(self) -> None:
        jid = self.client.post("/v1/jobs", json={"kind": "export"}, headers=HDR_A).json()["job_id"]
        c1 = self.client.post(f"/v1/jobs/{jid}/cancel", headers=HDR_A)
        self.assertEqual(c1.status_code, 200, c1.text)
        self.assertEqual(c1.json()["state"], "cancelled")
        c2 = self.client.post(f"/v1/jobs/{jid}/cancel", headers=HDR_A)
        self.assertTrue(c2.json()["idempotent"])
        self.assertTrue(c2.json()["resources_released"])

    def test_11_resume_requires_input_hash(self) -> None:
        jid = self.client.post("/v1/jobs", json={"kind": "translation", "params": {"a": 1}},
                               headers=HDR_A).json()["job_id"]
        self.client.post(f"/v1/jobs/{jid}/cancel", headers=HDR_A)
        r = self.client.post(f"/v1/jobs/{jid}/resume", json={}, headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["state"], "queued")

        # 参数变了 → 拒绝续跑
        jid2 = self.client.post("/v1/jobs", json={"kind": "translation", "params": {"a": 2}},
                                headers=HDR_A).json()["job_id"]
        self.client.post(f"/v1/jobs/{jid2}/cancel", headers=HDR_A)
        self.app.state.db.execute("UPDATE jobs SET input_hash='tampered-hash' WHERE job_uid=?",
                                  (jid2,))
        bad = self.client.post(f"/v1/jobs/{jid2}/resume", json={}, headers=HDR_A)
        self.assertEqual(bad.status_code, 409)

    def test_12_dead_letter_replay_requires_operator(self) -> None:
        jid = self.client.post("/v1/jobs", json={"kind": "simulation", "params": {"x": 1}},
                               headers=HDR_A).json()["job_id"]
        # 把该作业推进失败并超过 max_attempts → 死信
        self.db.execute("UPDATE jobs SET state='failed', attempt=3, max_attempts=3 WHERE job_uid=?",
                        (jid,))
        self.db.execute("INSERT INTO dead_letters(tenant_id,ref_type,ref_id,payload_json,error,attempts,created_at,replayed_at) "
                        "VALUES(?,?,?,?,?,?,?,?)", ("tenant-a", "job", jid, "{}", "boom", 3,
                                                     "2026-11-06T11:00:00.000Z", None))
        dl = self.client.get("/v1/jobs/dead-letters", headers=HDR_A).json()
        self.assertGreaterEqual(dl["count"], 1)
        dlq_id = dl["items"][0]["id"]

        # 普通用户无权重放（HDR_A 含 operator，改用纯 user 的 HDR_B）
        r = self.client.post(f"/v1/jobs/dead-letters/{dlq_id}/replay", json={}, headers=HDR_B)
        self.assertEqual(r.status_code, 403)

        r = self.client.post(f"/v1/jobs/dead-letters/{dlq_id}/replay", json={}, headers=HDR_OP)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("new_job_id", r.json())
        # 重放写审计 job.replay
        rows = self.db.query("SELECT * FROM audit_logs WHERE action=?", ("job.replay",))
        self.assertGreaterEqual(len(rows), 1)

    def test_13_job_progress_monotonic_and_sse_endpoint(self) -> None:
        jid = self.client.post("/v1/jobs", json={"kind": "export", "run_id": "run-x"},
                               headers=HDR_A).json()["job_id"]
        p = self.client.get(f"/v1/jobs/{jid}/progress", headers=HDR_A).json()
        self.assertEqual(p["progress"], 0.0)
        self.assertIn("updated_at", p)
        # 作业级 SSE 复用 run 通道
        sse = self.client.get(f"/v1/jobs/{jid}/events", headers=HDR_A)
        self.assertEqual(sse.status_code, 404)  # run-x 不存在 → 404 防探测

    def test_14_cross_tenant_isolation(self) -> None:
        jid = self.client.post("/v1/jobs", json={"kind": "export"}, headers=HDR_A).json()["job_id"]
        # 契约 §0.1：不区分「不存在」与「无权」，统一 404 防探测
        cases = [(f"/v1/jobs/{jid}", "GET"), (f"/v1/jobs/{jid}/cancel", "POST"),
                 (f"/v1/jobs/{jid}/resume", "POST"), (f"/v1/jobs/{jid}/progress", "GET")]
        for path, method in cases:
            r = self.client.request(method, path, headers=HDR_B, json={})
            self.assertEqual(r.status_code, 404, f"{path} 对 B 租户应 404")


if __name__ == "__main__":
    unittest.main(verbosity=2)
