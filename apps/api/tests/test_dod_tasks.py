"""A3 DoD 测试：任务不重复执行 / 租约失效回收 / DAG / 审计覆盖。

对应 A3 角色提示词 DoD：
  [ ] 同 task 并发领取，100 次只有 1 次成功
  [ ] worker 心跳中断后任务自动回到 ready
  [ ] 任务改派、角色提权等敏感操作落审计日志

验证命令：
    cd sciagent && SCILOOP_ENV=ci python -m pytest apps/api/tests/test_dod_tasks.py -q
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

os.environ.setdefault("SCILOOP_ENV", "ci")
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from apps.api.audit import REQUIRED_AUDIT_ACTIONS, AuditLog  # noqa: E402
from apps.api.db import SqliteDatabase  # noqa: E402
from apps.api.errors import ApiError  # noqa: E402
from apps.api.events import EventBus  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402
from apps.api.services.runs import RunService  # noqa: E402
from apps.api.services.tasks import TaskService  # noqa: E402

TENANT = "tenant-dod"


class TaskDodTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "dod.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.svc = TaskService(self.db, self.bus, self.audit)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_01_100_concurrent_claim_only_one_wins(self) -> None:
        task = self.svc.create(TENANT, "lit_search", {"q": "MoS2"}, idem_key="dod-1")
        tid = task["task_uid"]
        barrier = threading.Barrier(100)
        results: list[list] = []
        lock = threading.Lock()

        def worker(i: int) -> None:
            barrier.wait()  # 尽量同时开抢
            try:
                got = self.svc.claim(TENANT, f"w-{i}", max_tasks=1)
            except Exception:
                got = []
            with lock:
                results.append(got)

        with ThreadPoolExecutor(max_workers=100) as pool:
            list(pool.map(worker, range(100)))

        winners = [r for r in results if r]
        self.assertEqual(len(winners), 1, f"应当恰好 1 个 worker 领到，实际 {len(winners)}")

        row = self.db.query("SELECT * FROM tasks WHERE task_uid=?", (tid,))[0]
        self.assertEqual(row["state"], "running")
        self.assertEqual(int(row["attempt"]), 1, "只应消耗 1 次 attempt")
        self.assertEqual(int(row["version"]), 2, "CAS 只应成功一次")
        self.assertEqual(winners[0][0]["task_uid"], tid)

    def test_02_lease_expiry_reaps_back_to_ready(self) -> None:
        task = self.svc.create(TENANT, "extract", {"doc": "x"})
        tid = task["task_uid"]
        got = self.svc.claim(TENANT, "w-short", lease_ms=150)[0]
        self.assertEqual(got["task_uid"], tid)

        time.sleep(0.35)
        result = self.svc.reap_expired_leases(TENANT)
        self.assertGreaterEqual(int(result.get("count", 0)), 1, result)
        self.assertIn(tid, result.get("reclaimed", []))

        row = self.db.query("SELECT * FROM tasks WHERE task_uid=?", (tid,))[0]
        self.assertEqual(row["state"], "ready", "租约失效应回 ready 等待重领")
        self.assertIsNone(row["lease_token"], "旧 token 必须作废")
        self.assertEqual(int(row["attempt"]), 2, "reap 语义：attempt+1，防止无限重试")
        self.assertEqual(int(row["version"]), 3, "reap 也要 version+1")

        # 旧 token 已作废：拿它完成必须 409
        with self.assertRaises(ApiError) as ctx:
            self.svc.complete(TENANT, tid, got["lease_token"], {"ok": True})
        self.assertEqual(ctx.exception.code, "TASK_LEASE_LOST")

    def test_03_dag_blocks_until_dependency_done(self) -> None:
        batch = self.svc.create_batch(TENANT, [
            {"client_ref": "a", "type": "lit_search"},
            {"client_ref": "b", "type": "extract", "depends_on": ["a"]},
        ])
        a = batch["mapping"]["a"]
        b = batch["mapping"]["b"]
        self.assertEqual(batch["topological_order"], ["a", "b"])
        self.assertEqual(self.svc.get(TENANT, b)["state"], "pending")

        claimed = self.svc.claim(TENANT, "w-dag", max_tasks=1)[0]
        self.assertEqual(claimed["task_uid"], a, "依赖未完成时只能领到上游")
        self.svc.complete(TENANT, a, claimed["lease_token"], {"ok": True})

        self.assertEqual(self.svc.get(TENANT, b)["state"], "ready", "上游 done 后下游应转 ready")

    def test_04_audit_covers_reassign_elevate_approve(self) -> None:
        task = self.svc.create(TENANT, "export", {})
        tid = task["task_uid"]
        self.svc.claim(TENANT, "w-old")
        self.svc.reassign(TENANT, tid, "w-new", reason="原件损坏", actor="ops")
        self.svc.elevate_role(TENANT, "admin", "user-x", ["user"], ["user", "operator"],
                              reason="值班")

        runs = RunService(self.db, self.bus, self.audit)
        principal = type("P", (), {"tenant_id": TENANT, "user_id": "user-x", "roles": ("user",)})()
        run = runs.create(principal, "审计覆盖")
        runs.approve(principal, run["run_id"], "approve", "req-audit")

        coverage = self.audit.coverage(TENANT)
        for action in REQUIRED_AUDIT_ACTIONS:
            self.assertTrue(coverage.get(action, 0) >= 1, f"{action} 未落审计：{coverage}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
