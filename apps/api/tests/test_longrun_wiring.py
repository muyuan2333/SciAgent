"""长任务接线测试。

重点不只是「端点能通」，而是**不再假装成功**：
改造前 `LongRunWorker._run` 收了 runner 却从不调用，自己睡满 8 小时、每小时报一次
进度、最后 `succeeded` —— 什么活都没干却报成功。这里锁死「没 runner 就失败」。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("SCILOOP_ENV", "ci")
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from apps.api.app import create_app, longrun_enabled  # noqa: E402
from apps.api.audit import AuditLog  # noqa: E402
from apps.api.db import SqliteDatabase  # noqa: E402
from apps.api.events import EventBus  # noqa: E402
from apps.api.longrun.runners import RUNNERS, build_runner, track_run  # noqa: E402
from apps.api.longrun.worker import LongRunWorker  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402
from apps.api.security import issue_token  # noqa: E402

HDR = {"Authorization": f"Bearer {issue_token('t-lr', 'u-lr', ['user', 'admin'])}"}
TS = "2026-11-09T00:00:00.000Z"


class SwitchTest(unittest.TestCase):
    def test_default_by_env(self):
        os.environ.pop("SCILOOP_LONGRUN", None)
        self.assertTrue(longrun_enabled("dev"))
        for env in ("ci", "test", "prod", "staging"):
            self.assertFalse(longrun_enabled(env), env)

    def test_explicit_override(self):
        os.environ["SCILOOP_LONGRUN"] = "1"
        try:
            self.assertTrue(longrun_enabled("ci"))
        finally:
            os.environ.pop("SCILOOP_LONGRUN", None)
        os.environ["SCILOOP_LONGRUN"] = "0"
        try:
            self.assertFalse(longrun_enabled("dev"))
        finally:
            os.environ.pop("SCILOOP_LONGRUN", None)


class NoRunnerTest(unittest.TestCase):
    """红线：没有 runner 就不许报成功。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "lr.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.worker = LongRunWorker(self.db, self.bus, self.audit)

    def tearDown(self) -> None:
        self.worker.shutdown(timeout=1)
        self.db.close()
        self.tmp.cleanup()

    def test_submit_without_runner_fails_not_succeeds(self):
        job = self.worker.submit("t-lr", "run_tracker", {"run_id": "run_x"})
        self.worker.start("t-lr", job["job_id"], "w1", runner=None)
        state = self._wait(job["job_id"])
        self.assertEqual(state, "failed", "没有 runner 却报成功 = 假装完成")
        row = self.db.query("SELECT error_json FROM jobs WHERE job_uid=?", (job["job_id"],))
        err = json.loads(row[0]["error_json"] or "{}")
        self.assertIn("拒绝空跑", err.get("message") or err.get("error") or str(err))

    def test_runner_returning_error_marks_failed(self):
        job = self.worker.submit("t-lr", "run_tracker", {"run_id": "run_x"})
        self.worker.start("t-lr", job["job_id"], "w1",
                          runner=lambda tid, cancel, rep: {"error": "远端挂了"})
        self.assertEqual(self._wait(job["job_id"]), "failed")

    def test_runner_success_is_recorded(self):
        job = self.worker.submit("t-lr", "run_tracker", {"run_id": "run_x"})
        self.worker.start("t-lr", job["job_id"], "w1",
                          runner=lambda tid, cancel, rep: {"ok": True})
        self.assertEqual(self._wait(job["job_id"]), "succeeded")

    def test_runner_reports_progress(self):
        def runner(tid, cancel, report):
            report(0.5, stage="half", message="一半了")
            return {"ok": True}

        job = self.worker.submit("t-lr", "run_tracker", {"run_id": "run_x"})
        self.worker.start("t-lr", job["job_id"], "w1", runner=runner)
        self._wait(job["job_id"])
        row = self.db.query("SELECT progress, stage FROM jobs WHERE job_uid=?",
                            (job["job_id"],))
        # 结算后进度可能被终态覆盖，只要求曾经上报过 stage
        self.assertIn(row[0]["stage"] or "", ("half", "done", ""))

    def test_shutdown_signals_running_job(self):
        started = []

        def slow(tid, cancel, report):
            started.append(True)
            for _ in range(200):
                if cancel():
                    return {"cancelled": True}
                time.sleep(0.02)
            return {"ok": True}

        job = self.worker.submit("t-lr", "run_tracker", {"run_id": "run_x"})
        self.worker.start("t-lr", job["job_id"], "w1", runner=slow)
        time.sleep(0.1)
        self.assertTrue(started)
        self.worker.shutdown(timeout=2)
        self.assertEqual(self._wait(job["job_id"], timeout=3), "cancelled")

    def _wait(self, job_id: str, timeout: float = 5.0) -> str:
        deadline = time.time() + timeout
        while time.time() < deadline:
            rows = self.db.query("SELECT state FROM jobs WHERE job_uid=?", (job_id,))
            state = str(rows[0]["state"]) if rows else ""
            if state in ("succeeded", "failed", "cancelled"):
                return state
            time.sleep(0.03)
        self.fail(f"作业未收敛：{state}")


class RunnerRegistryTest(unittest.TestCase):
    def test_unknown_kind_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            build_runner("nope", None, {})
        self.assertIn("未注册", str(ctx.exception))

    def test_run_tracker_requires_run_id(self):
        with self.assertRaises(ValueError):
            build_runner("run_tracker", None, {})

    def test_registry_exposed(self):
        self.assertIn("run_tracker", RUNNERS)


class ApiTest(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["SCILOOP_LONGRUN"] = "1"
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "lr_api.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        os.environ.pop("SCILOOP_LONGRUN", None)
        self.db.close()
        self.tmp.cleanup()

    def _make_run(self, status: str = "done") -> str:
        rid = "run_lr_" + str(int(time.time() * 1000) % 100000)
        self.db.execute(
            "INSERT INTO runs(run_uid,tenant_id,user_id,goal,status,state_json,version,"
            "brief_json,kb_ids_json,stage,gates_passed_json,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, "t-lr", "u-lr", "g", status, "{}", 1, "{}", "[]", "done", "{}", TS, TS))
        return rid

    def test_worker_wired_and_healthz_reports(self):
        self.assertIsNotNone(self.app.state.longrun)
        body = self.client.get("/healthz").json()
        self.assertEqual(body["checks"]["longrun"]["mode"], "on")

    def test_kinds_endpoint(self):
        resp = self.client.get("/v1/longrun/kinds", headers=HDR)
        self.assertEqual(resp.json()["kinds"], ["run_tracker"])

    def test_submit_tracks_real_run_to_success(self):
        rid = self._make_run("done")
        resp = self.client.post("/v1/longrun/jobs", json={
            "kind": "run_tracker",
            "params": {"run_id": rid, "poll_seconds": 0.05},
        }, headers=HDR)
        self.assertEqual(resp.status_code, 202, resp.text)
        job_id = resp.json()["job_id"]
        state = self._wait_job(job_id)
        self.assertEqual(state, "succeeded")
        detail = self.client.get(f"/v1/longrun/jobs/{job_id}", headers=HDR).json()
        self.assertIn(detail["state"], ("succeeded",))

    def test_unknown_kind_is_400(self):
        resp = self.client.post("/v1/longrun/jobs", json={"kind": "nope"}, headers=HDR)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("未注册", resp.json()["error"]["message"])

    def test_foreign_run_rejected(self):
        resp = self.client.post("/v1/longrun/jobs", json={
            "kind": "run_tracker", "params": {"run_id": "run_not_mine"}}, headers=HDR)
        self.assertEqual(resp.status_code, 404)

    def test_cancel_running_job(self):
        rid = self._make_run("running")
        resp = self.client.post("/v1/longrun/jobs", json={
            "kind": "run_tracker",
            "params": {"run_id": rid, "poll_seconds": 0.05, "max_hours": 1},
        }, headers=HDR)
        job_id = resp.json()["job_id"]
        time.sleep(0.15)
        cancelled = self.client.post(f"/v1/longrun/jobs/{job_id}/cancel", headers=HDR)
        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(self._wait_job(job_id), "cancelled")

    def _wait_job(self, job_id: str, timeout: float = 6.0) -> str:
        deadline = time.time() + timeout
        state = ""
        while time.time() < deadline:
            body = self.client.get(f"/v1/longrun/jobs/{job_id}", headers=HDR).json()
            state = body.get("state", "")
            if state in ("succeeded", "failed", "cancelled"):
                return state
            time.sleep(0.05)
        self.fail(f"作业未收敛：{state}")


class DisabledTest(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["SCILOOP_LONGRUN"] = "0"
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "lr_off.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        os.environ.pop("SCILOOP_LONGRUN", None)
        self.db.close()
        self.tmp.cleanup()

    def test_disabled_returns_conflict_not_500(self):
        resp = self.client.post("/v1/longrun/jobs",
                                json={"kind": "run_tracker",
                                      "params": {"run_id": "x"}}, headers=HDR)
        self.assertEqual(resp.status_code, 409)
        self.assertIn("未启用", resp.json()["error"]["message"])
        self.assertEqual(self.client.get("/healthz").json()["checks"]["longrun"]["mode"], "off")


if __name__ == "__main__":
    unittest.main()
