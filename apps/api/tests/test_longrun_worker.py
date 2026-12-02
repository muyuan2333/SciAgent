"""长运⾏ worker 测试。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("SCILOOP_ENV", "ci")
ROOT = Path(__file__).resolve().parents[3]

from apps.api.db import SqliteDatabase
from apps.api.events import EventBus
from apps.api.longrun.worker import LongRunWorker
from apps.api.audit import AuditLog


class LongRunWorkerTest(unittest.TestCase):
    """测试 LongRunWorker 的基本功能。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "test.sqlite3"))
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, self.bus)
        self.worker = LongRunWorker(self.db, self.bus, self.audit)
        # 初始化 jobs, workers 表
        self.db.initialize([
            """CREATE TABLE IF NOT EXISTS jobs (
                job_uid TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                run_id TEXT,
                kind TEXT NOT NULL,
                state TEXT NOT NULL,
                params_json TEXT,
                progress REAL NOT NULL DEFAULT 0.0,
                input_hash TEXT,
                priority INTEGER DEFAULT 0,
                max_attempts INTEGER DEFAULT 3,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                cancel_requested INTEGER DEFAULT 0,
                worker_id TEXT,
                attempt INTEGER DEFAULT 0,
                finished_at TEXT,
                stage TEXT,
                message TEXT,
                result_json TEXT,
                error_json TEXT,
                job_cursor_json TEXT
            )""",
            """CREATE TABLE IF NOT EXISTS workers (
                worker_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                last_seen TEXT NOT NULL,
                active INTEGER DEFAULT 1,
                active_ref TEXT
            )""",
        ])

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_01_submit_job(self) -> None:
        """提交作业，返回 job_id 和状态。"""
        result = self.worker.submit("tenant-1", "test", {"param": "value"})
        self.assertIn("job_id", result)
        self.assertEqual(result["state"], "queued")
        self.assertIsNotNone(result["job_id"])

    def test_02_start_job(self) -> None:
        """启动作业，状态变为 running。"""
        result = self.worker.submit("tenant-1", "test", {"param": "value"})
        job_uid = result["job_id"]
        start_result = self.worker.start("tenant-1", job_uid, "worker-1")
        self.assertEqual(start_result["state"], "running")

    def test_03_feedback_progress(self) -> None:
        """作业运行后报告进度。"""
        result = self.worker.submit("tenant-1", "test", {"param": "value"})
        job_uid = result["job_id"]
        start_result = self.worker.start("tenant-1", job_uid, "worker-1")
        job = self.worker.get("tenant-1", job_uid)
        self.assertIsNotNone(job)
        self.assertEqual(job["progress"], 0.0)

    def test_04_cancel_job(self) -> None:
        """取消作业，状态变为 cancelled。"""
        result = self.worker.submit("tenant-1", "test", {"param": "value"})
        job_uid = result["job_id"]
        start_result = self.worker.start("tenant-1", job_uid, "worker-1")
        cancel_result = self.worker.cancel("tenant-1", job_uid, reason="user cancelled")
        self.assertEqual(cancel_result["state"], "cancelled")
        self.assertIsNotNone(cancel_result["job_id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
