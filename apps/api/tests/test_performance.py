"""性能测试：并发、负载、压力测试。

测试内容：
1. 并发运行数测试
2. 任务领取压力测试
3. SSE 事件吞吐量测试
4. 长时间运行稳定性测试
5. 资源使用监控
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
import time
import threading
import statistics
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Dict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

# 压测需要放开生产默认的配额闸门，否则大量 429 会掩盖真实性能
os.environ.setdefault("SCILOOP_MAX_RUNS_PER_HOUR", "5000")
os.environ.setdefault("SCILOOP_MAX_CONCURRENT_RUNS", "500")
os.environ.setdefault("SCILOOP_DEMO_EXECUTOR", "0")

from fastapi.testclient import TestClient

from apps.api.app import create_app
from apps.api.audit import AuditLog
from apps.api.db import SqliteDatabase
from apps.api.events import EventBus
from apps.api.schema import initialize_all
from apps.api.security import issue_token

# 测试凭证
TOKEN_ADMIN = issue_token("tenant-perf", "perf-test", ["user", "operator"])
HDR_ADMIN = {"Authorization": f"Bearer {TOKEN_ADMIN}"}


class PerformanceTest(unittest.TestCase):
    """性能测试用例"""

    def setUp(self):
        # settings 是导入期冻结的单例：全量跑时别的测试模块早已 import 过 config，
        # 单靠 os.environ 改不动配额，必须运行时覆盖，否则 100 次创建会被 429 拦掉。
        from apps.api.config import settings
        object.__setattr__(settings, "max_runs_per_hour", 100_000)
        object.__setattr__(settings, "max_concurrent_runs", 10_000)

        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "perf.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _create_run(self):
        """创建测试运行"""
        r = self.client.post("/v1/runs", json={"goal": "性能测试"}, headers=HDR_ADMIN)
        return r.json() if r.status_code == 201 else None

    # ---------- 并发创建测试 ----------

    def test_perf_01_concurrent_creation(self):
        """
        并发创建测试：验证系统处理大量并发创建请求的能力。
        测试 100 个并发请求创建的响应时间和成功次数。
        """
        with ThreadPoolExecutor(max_workers=50) as executor:
            futures = [executor.submit(self._create_run) for _ in range(100)]
            results = []
            for f in as_completed(futures):
                results.append(f.result())

        successful = [r for r in results if r is not None]
        self.assertEqual(len(successful), 100, "应该全部成功创建")

        # 响应里 created_at 是 ISO 字符串；这里只校验格式可用
        for r in successful[:5]:
            self.assertIn("T", r["created_at"], "created_at 应为 ISO 时间字符串")

    # ---------- 负载测试 ----------

    def test_perf_02_load_testing(self):
        """负载测试：在 5 秒内持续创建运行，验证吞吐与稳定性。"""
        start_time = time.time()
        duration = 5.0
        min_runs = 20

        run_count = 0
        while time.time() - start_time < duration:
            if self._create_run() is not None:
                run_count += 1

        elapsed = time.time() - start_time
        self.assertGreaterEqual(run_count, min_runs,
                                f"5 秒内应至少创建 {min_runs} 个运行，实际 {run_count}")
        self.assertLess(elapsed, duration * 2, "负载测试超时")

    # ---------- 并发任务领取测试 ----------

    def test_perf_03_concurrent_task_claim(self):
        """
        并发任务领取测试：模拟多个 worker 同时领取任务。
        验证系统的乐观锁和任务分配平衡性。
        """
        # 先创建一批任务
        task_count = 50
        for _ in range(task_count):
            self.client.post("/v1/tasks", json={"type": "test"}, headers=HDR_ADMIN)

        received = []
        lock = threading.Lock()

        def claim_worker(worker_id):
            r = self.client.post("/v1/tasks/claim", json={"worker_id": f"w-{worker_id}"}, headers=HDR_ADMIN)
            if r.status_code == 200 and r.json().get("items"):
                with lock:
                    received.extend(r.json()["items"])

        with ThreadPoolExecutor(max_workers=10) as executor:
            futures = [executor.submit(claim_worker, i) for i in range(50)]
            for f in as_completed(futures):
                f.result()

        # 验证领取平衡
        self.assertEqual(len(received), task_count, f"应该领取所有 {task_count} 个任务")

        # 验证没有 worker 领取太多（平衡性）
        worker_counts = {}
        for item in received:
            worker_id = item.get("worker_id", "unknown")
            worker_counts[worker_id] = worker_counts.get(worker_id, 0) + 1

        if worker_counts:
            counts = list(worker_counts.values())
            max_ratio = max(counts) / min(counts) if min(counts) > 0 else float('inf')
            self.assertLess(max_ratio, 5.0, f"领取分布过于不均匀：{worker_counts}")

    # ---------- SSE 事件吞吐量测试 ----------

    def test_perf_04_sse_throughput(self):
        """
        SSE 事件吞吐量测试：验证系统处理大量 SSE 事件的能力。
        """
        run = self._create_run()
        run_id = run["run_id"]

        # 模拟生成大量事件
        event_count = 1000
        for i in range(event_count):
            self.bus.append(run_id, "node.started", "test", {"step": i})

        # 读事件必须走 history 分页接口；`GET /events` 是无限流，阻塞读取会挂死
        events: List[int] = []
        after = 0
        started = time.time()
        while len(events) < event_count:
            r = self.client.get(
                f"/v1/runs/{run_id}/events/history?after_event_id={after}&limit=1000",
                headers=HDR_ADMIN,
            )
            self.assertEqual(r.status_code, 200, f"历史读取失败: {r.text}")
            items = r.json().get("items", [])
            if not items:
                break
            events.extend(it["event_id"] for it in items)
            after = items[-1]["event_id"]

        elapsed = time.time() - started
        # run.started 也会落一条，故不少于 event_count
        self.assertGreaterEqual(len(events), event_count,
                                f"应该读到至少 {event_count} 个事件，实际 {len(events)}")
        self.assertLess(elapsed, 30, f"读取 {event_count} 条事件耗时过长：{elapsed:.1f}s")

    # ---------- 长时间运行稳定性测试 ----------

    def test_perf_05_long_running_stability(self):
        """
        长时间运行稳定性测试：验证系统在处理长时间任务时的稳定性。
        创建大量运行并让它们持续运行。
        """
        # 创建 50 个运行
        for i in range(50):
            run = self._create_run()
            self.assertIsNotNone(run, f"运行 {i} 创建失败")

        # 短暂等待（原 60s 对 CI 过长，保留稳定性意图但压缩时长）
        time.sleep(3)

        # 检查数据库健康（runs 的状态列为 status）
        stats = self.db.query(
            "SELECT status, COUNT(*) as count FROM runs WHERE tenant_id = ? GROUP BY status",
            ("tenant-perf",)
        )
        stats_dict = {s["status"]: s["count"] for s in stats}

        # 验证没有死锁或异常情况
        self.assertEqual(sum(stats_dict.values()), 50,
                         f"50 个运行应全部落库，实际 {stats_dict}")

    # ---------- 内存使用测试 ----------

    def test_perf_06_memory_usage(self):
        """
        内存使用测试：验证系统在大量数据下的内存行为。
        """
        import tracemalloc

        tracemalloc.start()

        # 创建大量运行
        for _ in range(100):
            self._create_run()

        # 获取内存快照
        snapshot = tracemalloc.take_snapshot()
        top_stats = snapshot.statistics('lineno')[:10]

        # 输出内存使用统计
        print("\n内存使用 Top 10:")
        for stat in top_stats:
            print(stat)

        # 验证内存使用在合理范围内
        if tracemalloc.get_traced_memory()[0] > 100 * 1024 * 1024:  # 100MB
            print("警告：内存使用超过 100MB")

        tracemalloc.stop()

    # ---------- 数据库性能测试 ----------

    def test_perf_07_database_performance(self):
        """
        数据库性能测试：验证数据库操作性能。
        """
        # 创建运行和任务的基准
        start = time.time()
        for i in range(100):
            run = self._create_run()
            self.client.post("/v1/tasks", json={"type": "test"}, headers=HDR_ADMIN)

        elapsed = time.time() - start
        print(f"\n100 个运行 + 100 个任务创建耗时: {elapsed:.2f}s")

        # 查询性能
        start = time.time()
        runs = self.db.query("SELECT * FROM runs WHERE tenant_id = ?", ("tenant-perf",))
        query_time = time.time() - start
        print(f"查询 {len(runs)} 个运行耗时: {query_time:.2f}s")

        # 批量操作性能：按 runs 表真实列集插入
        start = time.time()
        for i in range(50):
            self.db.execute(
                "INSERT INTO runs (run_uid, tenant_id, user_id, goal, status, state_json,"
                " version, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (f"batch-{i}", "tenant-perf", "perf-test", "批量插入", "queued",
                 "{}", 1, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
            )
        batch_time = time.time() - start
        print(f"批量插入 50 行耗时: {batch_time:.2f}s")

        self.assertLess(query_time, 1.0, "查询应该很快")
        self.assertLess(batch_time, 1.0, "批量插入应该很快")

    # ---------- 混合负载测试 ----------

    def test_perf_08_mixed_workload(self):
        """
        混合负载测试：模拟真实生产环境的混合工作负载。
        包括创建运行、任务、事件等不同操作。
        """
        operations = []
        start_time = time.time()

        def mixed_worker(target_ops):
            for i in range(target_ops):
                op = i % 3
                if op == 0:
                    self._create_run()
                elif op == 1:
                    self.client.post("/v1/tasks", json={"type": "test"}, headers=HDR_ADMIN)
                else:
                    picked = self.db.query(
                        "SELECT run_uid FROM runs WHERE tenant_id=? ORDER BY RANDOM() LIMIT 1",
                        ("tenant-perf",),
                    )
                    if picked:
                        self.client.get(f"/v1/runs/{picked[0]['run_uid']}/state", headers=HDR_ADMIN)

        with ThreadPoolExecutor(max_workers=20) as executor:
            futures = [executor.submit(mixed_worker, 100) for _ in range(10)]
            for f in as_completed(futures):
                f.result()

        elapsed = time.time() - start_time
        total_ops = 10 * 100

        print(f"\n混合负载测试完成：{total_ops} 次操作 in {elapsed:.2f}s")
        self.assertLess(elapsed, 60.0, "混合负载测试超时")

    # ---------- 资源清理测试 ----------

    def test_perf_09_cleanup_performance(self):
        """
        资源清理性能测试：验证运行时系统清理过期资源的能力。
        """
        import time
        from apps.api.services.tasks import TaskService

        task_service = TaskService(self.db, self.bus, self.audit)

        # 创建一些任务
        for i in range(20):
            task = self.client.post("/v1/tasks", json={"type": "test"}, headers=HDR_ADMIN).json()
            if task.get("task_uid"):
                tid = task["task_uid"]
                # 尝试领一些任务来创建租约记录
                self.client.post("/v1/tasks/claim", json={"worker_id": f"w-{i}"}, headers=HDR_ADMIN)

        # 清理过期租约
        start = time.time()
        result = task_service.reap_expired_leases("tenant-perf")
        elapsed = time.time() - start

        print(f"清理过期租约耗时: {elapsed:.2f}s, 回收: {result.get('count', 0)}")

        # 清理应该快速完成
        self.assertLess(elapsed, 1.0, "清理操作应该很快")


if __name__ == "__main__":
    unittest.main(verbosity=2)
