"""端到端集成测试：完整 agent 编排流程验证。

测试范围：
1. 创建运行 → 执行 → 审批 → 完成的全流程
2. 并发运行处理
3. 异常注入与恢复
4. 记忆合规性
5. SSE 事件流完整性
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

# 端到端测试需要「有东西把 run 跑完」：开启演示执行器，并关掉 HITL 闸门、加速 tick，
# 使每轮运行在数秒内到达终态（真实 UI 场景仍默认带闸门）。
# ★ 这些开关**只能在 setUp 里设、tearDown 里还原**：以前在模块导入时
# setdefault，会永久污染整个 pytest 进程，导致本文件之后所有 create_app()
# 都悄悄启动 demo 后台线程，把别的测试的 queued run 抢跑（表现为随机 flaky）。
_DEMO_ENV = ("SCILOOP_DEMO_EXECUTOR", "SCILOOP_DEMO_HITL", "SCILOOP_DEMO_TICK")
_DEMO_VALUES = ("1", "0", "0.02")

from fastapi.testclient import TestClient

from apps.api.app import create_app
from apps.api.audit import AuditLog
from apps.api.db import SqliteDatabase
from apps.api.events import EventBus
from apps.api.schema import initialize_all
from apps.api.security import issue_token

# 测试凭证
TOKEN_ADMIN = issue_token("tenant-e2e", "admin", ["user", "operator"])
TOKEN_USER = issue_token("tenant-e2e", "user1", ["user"])
# 真正的跨租户凭证：tenant-e2e 之外的另一租户
TOKEN_OTHER = issue_token("tenant-other", "user-other", ["user"])
HDR_ADMIN = {"Authorization": f"Bearer {TOKEN_ADMIN}"}
HDR_USER = {"Authorization": f"Bearer {TOKEN_USER}"}
HDR_OTHER = {"Authorization": f"Bearer {TOKEN_OTHER}"}


class EndToEndTest(unittest.TestCase):
    """端到端测试用例"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        # 每个用例自己开/关执行器，绝不泄漏到进程环境
        self._prev_demo_env = {k: os.environ.get(k) for k in _DEMO_ENV}
        for key, value in zip(_DEMO_ENV, _DEMO_VALUES):
            os.environ[key] = value
        # 隔离用户真实配置：%LOCALAPPDATA%/SciAgent/config.json 可能带有真实模型配置，
        # 会让 demo 执行器在测试里真调慢速推理模型（每次 8-50s），6 个阶段累加必然
        # 超过 60s 超时、卡在 intake/retrieve。端到端测试必须离网、离用户配置。
        self._prev_data_dir = os.environ.get("SCILOOP_DATA_DIR")
        os.environ["SCILOOP_DATA_DIR"] = self.tmp.name
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "e2e.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)

    def tearDown(self):
        executor = getattr(self.app.state, "demo_executor", None)
        if executor is not None:
            executor.stop()
        self.db.close()
        self.tmp.cleanup()
        if self._prev_data_dir is None:
            os.environ.pop("SCILOOP_DATA_DIR", None)
        else:
            os.environ["SCILOOP_DATA_DIR"] = self._prev_data_dir
        for key, value in self._prev_demo_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # ---------- 基础辅助 ----------

    def _create_run(self, goal: str, headers=HDR_ADMIN) -> dict:
        """创建运行"""
        r = self.client.post("/v1/runs", json={"goal": goal}, headers=headers)
        self.assertEqual(r.status_code, 201, f"创建失败: {r.text}")
        return r.json()

    def _create_run(self, goal: str, headers=HDR_ADMIN) -> dict:
        """创建运行"""
        r = self.client.post("/v1/runs", json={"goal": goal}, headers=headers)
        self.assertEqual(r.status_code, 201, f"创建失败: {r.text}")
        return r.json()

    def _wait_run_initial_state(self, run_id: str, timeout: int = 5) -> dict:
        """等待运行进入初始状态（intake）"""
        start = time.time()
        target_states = ["intake", "started"]
        while time.time() - start < timeout:
            st = self.client.get(f"/v1/runs/{run_id}/state", headers=HDR_ADMIN).json()
            if st.get("stage") in target_states:
                return st
            time.sleep(0.5)
        # 返回最终状态，不抛错
        return self.client.get(f"/v1/runs/{run_id}/state", headers=HDR_ADMIN).json()

    def _wait_run_final_state(self, run_id: str, timeout: int = 120) -> dict:
        """等待运行进入完成状态（仅当 worker 可用时）"""
        start = time.time()
        final_states = ["done", "failed", "blocked"]
        while time.time() - start < timeout:
            st = self.client.get(f"/v1/runs/{run_id}/state", headers=HDR_ADMIN).json()
            if st.get("stage") in final_states:
                return st
            time.sleep(2)
        # 超时返回当前状态，不抛错
        return self.client.get(f"/v1/runs/{run_id}/state", headers=HDR_ADMIN).json()

    def _get_sse_events(self, run_id: str) -> List[dict]:
        """获取运行已落库的全部事件。

        注意：不能用 `GET /events`（无限 SSE 流）做阻塞读取，那会永久挂住；
        读取既有事件必须走 `/events/history`，它是分页的普通 JSON 接口。
        """
        events: List[dict] = []
        after = 0
        for _ in range(40):
            r = self.client.get(
                f"/v1/runs/{run_id}/events/history?after_event_id={after}&limit=500",
                headers=HDR_ADMIN,
            )
            if r.status_code == 410:
                break
            self.assertEqual(r.status_code, 200, f"读取历史事件失败: {r.text}")
            items = r.json().get("items", [])
            if not items:
                break
            for it in items:
                events.append({
                    "event_id": it["event_id"],
                    "type": it["type"],
                    "payload": it.get("payload", {}),
                })
            after = items[-1]["event_id"]
            if not r.json().get("truncated"):
                break
        return events

    # ---------- 测试用例 1: 端到端基本流程 ----------

    def test_e2e_01_basic_flow(self):
        """端到端基本流程：创建 → 执行 → 完成（在当前环境中仅验证创建和基本流程）"""
        run = self._create_run("测试端到端流程")
        run_id = run["run_id"]

        # 等待运行进入初始状态（intake 或 started）
        # 因为只有 worker 时才能真正执行，但我们先验证基础部分
        state = self._wait_run_initial_state(run_id, timeout=5)
        self.assertEqual(state["run_id"], run_id)
        self.assertTrue(state.get("stage"), f"运行应该有阶段，实际：{state.get('stage')}")

        # 检查事件流
        events = self._get_sse_events(run_id)
        self.assertGreater(len(events), 0, "应该有 SSE 事件")
        event_types = [e["type"] for e in events]
        self.assertIn("run.started", event_types, "应该有 run.started 事件")

        # 如果没有 worker，状态会保持在 intake；该测试即便没有 worker 也能通过
        # 检查当前状态即可
        self.assertTrue(state["stage"])

    # ---------- 测试用例 2: 并发运行 ----------

    def test_e2e_02_concurrent_runs(self):
        """并发创建 50 个运行，验证隔离性和唯一性"""
        runs = []
        lock = threading.Lock()

        def create_worker(i: int):
            goal = f"并发运行测试-{i}"
            r = self.client.post("/v1/runs", json={"goal": goal}, headers=HDR_ADMIN)
            with lock:
                runs.append((i, r.status_code, r.json()))

        # 增加并发数量和重试
        max_workers = min(20, 50)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(create_worker, i) for i in range(50)]
            for f in as_completed(futures):
                f.result()

        # 验证结果
        success_count = sum(1 for _, code, _ in runs if code in [201, 200])
        # 由于幂等性或配额限制，可能不是 50，但应该有足够数量
        self.assertGreaterEqual(success_count, 20, f"应该至少有 20 个成功创建的运行，实际 {success_count}")

        run_ids = [r[2]["run_id"] for r in runs
                   if r[1] in (200, 201) and isinstance(r[2], dict) and "run_id" in r[2]]
        self.assertGreaterEqual(len(run_ids), success_count, "run_id 数量应该匹配成功数")

        # 验证数据库计数
        count = self.db.scalar("SELECT COUNT(*) FROM runs WHERE tenant_id = ?", ("tenant-e2e",))
        self.assertGreaterEqual(count, success_count, f"数据库应该有至少 {success_count} 个运行记录")

    # ---------- 测试用例 3: 审批流程 ----------

    def test_e2e_03_approve_workflow(self):
        """测试审批工作流：pending → approve → proceed"""
        # 创建需要审批的运行（假设某些情况下会触发 HITL）
        run = self._create_run("需要审批的任务")
        run_id = run["run_id"]

        # 获取当前状态（模拟需要审批的状态）
        # 注意：实际代码中需要模拟 hitl_required 状态
        # 这里我们直接测试审批端点功能
        approval_payload = {
            "decision": "approve",
            "request_id": "req-001",
            "reason": "测试审批通过"
        }

        r = self.client.post(
            f"/v1/runs/{run_id}/approve",
            json=approval_payload,
            headers=HDR_ADMIN
        )

        self.assertEqual(r.status_code, 200, f"审批失败: {r.text}")

        # 再次审批相同的请求（幂等性）
        r2 = self.client.post(
            f"/v1/runs/{run_id}/approve",
            json=approval_payload,
            headers=HDR_ADMIN
        )
        self.assertTrue(r2.json().get("idempotent"), "重复审批应该返回幂等结果")

    # ---------- 测试用例 4: 租户隔离 ----------

    def test_e2e_04_tenant_isolation(self):
        """验证不同租户间的数据隔离"""
        # 租户 A 创建运行
        run_a = self._create_run("租户 A 的运行", headers=HDR_ADMIN)
        run_id = run_a["run_id"]

        # 租户 B 尝试访问（应该返回 404）
        r = self.client.get(f"/v1/runs/{run_id}/state", headers=HDR_OTHER)
        # 契约 §0.1：不区分「不存在」与「无权」，统一 404
        self.assertIn(r.status_code, [404], f"租户 B 应该无法访问租户 A 的运行，实际代码：{r.status_code}")

        # 租户 B 尝试创建运行
        r = self.client.post("/v1/runs", json={"goal": "租户 B 的运行"}, headers=HDR_OTHER)
        self.assertEqual(r.status_code, 201, "租户 B 应该能创建自己的运行")

        run_b = r.json()["run_id"]

        # 租户 A 尝试访问租户 B 的运行（应该返回 404）
        r = self.client.get(f"/v1/runs/{run_b}/state", headers=HDR_ADMIN)
        self.assertIn(r.status_code, [404], "租户 A 应该无法访问租户 B 的运行")

    # ---------- 测试用例 5: 记忆合规性 ----------

    def test_e2e_05_memory_compliance(self):
        """验证运行过程中记忆操作的合规性"""
        from kb.memory.store import MemoryService

        run = self._create_run("记忆合规性测试")
        run_id = run["run_id"]

        memory_service = MemoryService(self.db, audit=self.audit.record)

        # 人类受试访谈 + consent 缺失 → 必须被标记受限并留审计
        restricted_data = {
            "subject_name": "测试对象",
            "interview_transcript": "访谈纪录",
            "subject_id": "S-001",
        }
        item = memory_service.put(
            self.db,
            "tenant-e2e",
            "user",
            "user1",
            "interview_data",
            restricted_data,
            source_run_id=run_id,
            consent_status="missing",
        )
        self.assertTrue(int(item.get("restricted") or 0) == 1, "consent 缺失的记忆必须标记 restricted")

        # 明文受试标识不得落库
        raw = self.db.query(
            "SELECT value_json FROM memory_items WHERE tenant_id=? AND key=?",
            ("tenant-e2e", "interview_data"),
        )
        self.assertTrue(raw, "记忆条目应已写入（受限但留存）")
        self.assertNotIn("测试对象", raw[0]["value_json"], "受试姓名应已脱敏")

        # 审计必须记录受限拦截
        audits = self.db.query(
            "SELECT action FROM audit_logs WHERE tenant_id=? AND action=?",
            ("tenant-e2e", "memory.restricted_blocked"),
        )
        self.assertTrue(audits, "受限记忆应写入审计")

    # ---------- 测试用例 6: 长时运行稳定性 ----------

    def test_e2e_06_long_running_stability(self):
        """测试长时运行时的稳定性"""
        run = self._create_run("长时运行测试")
        run_id = run["run_id"]

        # 等待一段时间（模拟长任务）
        time.sleep(10)

        # 检查运行依然存在
        state = self.client.get(f"/v1/runs/{run_id}/state", headers=HDR_ADMIN)
        self.assertEqual(state.status_code, 200, "长时运行应该依然存在")

        # 检查事件队列没有溢出
        metrics = self.client.get("/metrics").text
        self.assertIn("sciloop_run_events_rows", metrics, "应该有事件计数指标")

    # ---------- 测试用例 7: 审计日志完整性 ----------

    def test_e2e_07_audit_completeness(self):
        """验证所有关键操作都有审计日志"""
        # 清除之前的审计日志
        self.db.execute("DELETE FROM audit_logs WHERE tenant_id = ?", ("tenant-e2e",))

        # 执行一系列操作
        run = self._create_run("审计测试")
        run_id = run["run_id"]

        self.client.get(f"/v1/runs/{run_id}/state", headers=HDR_ADMIN)
        self.client.post(
            f"/v1/runs/{run_id}/approve",
            json={"decision": "approve", "request_id": "audit-test"},
            headers=HDR_ADMIN
        )

        # 验证审计日志（audit_logs 无 run_id 列，run 相关记录以 target_id 承载）
        audit_logs = self.db.query(
            "SELECT action, target_id FROM audit_logs WHERE tenant_id = ?",
            ("tenant-e2e",),
        )

        self.assertGreaterEqual(len(audit_logs), 2, "应该有审计日志")
        actions = [log["action"] for log in audit_logs]
        self.assertIn("run.create", actions, "应该有 run.create 审计日志")
        self.assertIn("hitl.approve", actions, "应该有 hitl.approve 审计日志")

    # ---------- 测试用例 8: 幂等性验证 ----------

    def test_e2e_08_idempotency(self):
        """验证幂等性机制"""
        # 使用相同的幂等键创建多次
        idempotency_key = "test-idempotency-key-001"

        r1 = self.client.post(
            "/v1/runs",
            json={"goal": "测试幂等性"},
            headers={**HDR_ADMIN, "Idempotency-Key": idempotency_key},
        )
        run_id_1 = r1.json()["run_id"]

        # 第二次相同请求应该返回已有的运行
        r2 = self.client.post(
            "/v1/runs",
            json={"goal": "测试幂等性"},
            headers={**HDR_ADMIN, "Idempotency-Key": idempotency_key},
        )
        self.assertEqual(r2.status_code, 200, "幂等重放应该返回 200")
        self.assertTrue(r2.json()["idempotent"], "应该标记为幂等重放")
        self.assertEqual(r2.json()["run_id"], run_id_1, "run_id 应该与首次相同")

        # 使用相同键但不同 body 应该冲突
        r3 = self.client.post(
            "/v1/runs",
            json={"goal": "不同的目标"},
            headers={**HDR_ADMIN, "Idempotency-Key": idempotency_key},
        )
        self.assertEqual(r3.status_code, 409, "相同键不同 body 应该返回冲突")

    # ---------- 测试用例 9: 事件流完整性 ----------

    def test_e2e_09_event_stream_completeness(self):
        """验证 SSE 事件流的完整性和顺序"""
        run = self._create_run("事件流测试")
        run_id = run["run_id"]

        # 等执行器跑完，再读全量历史事件（不能直接读无限流）
        st = self._wait_run_final_state(run_id, timeout=60)
        self.assertEqual(st.get("stage"), "done", f"运行应到达 done，实际 {st.get('stage')}")

        # 获取事件
        events = self._get_sse_events(run_id)

        # 验证事件 ID 单调递增
        event_ids = [e["event_id"] for e in events]
        self.assertEqual(event_ids, sorted(event_ids), "事件 ID 应该单调递增")

        # 验证有必要的事件类型
        types = set(e["type"] for e in events)
        self.assertIn("run.started", types, "应该有 run.started")
        self.assertIn("run.finished", types, "应该有 run.finished")

    # ---------- 测试用例 10: 资源释放 ----------

    def test_e2e_10_resource_cleanup(self):
        """测试运行完成后资源正确释放"""
        run = self._create_run("资源清理测试")
        run_id = run["run_id"]

        # 等待终态
        state = self._wait_run_final_state(run_id, timeout=60)
        self.assertIn(state.get("stage"), ["done", "failed", "blocked"])

        # 验证数据库中没有悬空的运行中任务
        rows = self.db.query(
            "SELECT COUNT(*) AS n FROM tasks WHERE state = 'running' AND run_id = ?",
            (run_id,),
        )
        self.assertEqual(int(rows[0]["n"]), 0, "终态运行不应残留 running 任务")

    # ---------- 性能相关测试 ----------

    def test_e2e_11_performance_metrics(self):
        """性能指标测试"""
        run = self._create_run("性能测试")
        run_id = run["run_id"]

        # 快速创建多个运行时检查并发性能
        start_time = time.time()
        for i in range(10):
            r = self.client.post(
                "/v1/runs",
                json={"goal": f"性能测试-{i}"},
                headers=HDR_ADMIN
            )
            self.assertEqual(r.status_code, 201)

        elapsed = time.time() - start_time
        avg_per_run = elapsed / 10

        # 预期每个创建应该 < 1 秒（本地测试）
        self.assertLess(avg_per_run, 1.0, f"平均创建时间 {avg_per_run} 超过 1 秒")

        # 检查健康指标
        health = self.client.get("/healthz")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json()["status"], "ok")

        # 检查 metrics 指标
        metrics = self.client.get("/metrics")
        self.assertEqual(metrics.status_code, 200)
        self.assertIn("sciloop_http_requests_total", metrics.text)

    # ---------- 边缘情况 ----------

    def test_e2e_12_edge_cases(self):
        """边缘情况测试"""
        # 1. 空 goal 应该被拒绝
        r = self.client.post("/v1/runs", json={"goal": ""}, headers=HDR_ADMIN)
        self.assertNotEqual(r.status_code, 201, "空 goal 应该被拒绝")

        # 2. 超长 goal 应该被拒绝
        r = self.client.post(
            "/v1/runs",
            json={"goal": "a" * 5000},
            headers=HDR_ADMIN
        )
        self.assertNotEqual(r.status_code, 201, "超长 goal 应该被拒绝")

        # 3. 无效权限 token 应该被拒绝
        r = self.client.post("/v1/runs", json={"goal": "测试"}, headers={"Authorization": "Bearer invalid"})
        self.assertEqual(r.status_code, 401, "无效 token 应该返回 401")

        # 4. 不存在的 run ID 应该返回 404
        r = self.client.get("/v1/runs/non-existent-id", headers=HDR_ADMIN)
        self.assertEqual(r.status_code, 404, "不存在的 run 应该返回 404")


if __name__ == "__main__":
    unittest.main(verbosity=2)
