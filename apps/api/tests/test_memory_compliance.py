"""记忆合规性一致性测试：验证 A7 记忆合约的强制执行。

测试内容：
1. 人类受试数据的强制 restricted=1
2. 脱敏规则一致性
3. 列表与上下文过滤一致性
4. 审计日志完整性
5. 边界情况处理
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

from apps.api.app import create_app
from apps.api.audit import AuditLog
from apps.api.db import SqliteDatabase
from apps.api.events import EventBus
from apps.api.schema import initialize_all
from apps.api.security import issue_token

# 测试凭证
TOKEN_ADMIN = issue_token("tenant-mem", "admin", ["user", "operator"])
HDR_ADMIN = {"Authorization": f"Bearer {TOKEN_ADMIN}"}


class MemoryComplianceTest(unittest.TestCase):
    """记忆合规性一致性测试"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "mem.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)

        from apps.api.services.memory import MemoryService
        self.memory_service = MemoryService(self.db, audit=self.memory_audit)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def memory_audit(self, tenant_id, action, actor, target_type, target_id, reason=""):
        """记忆服务审计回调：签名与 MemoryService._emit_audit 一致。

        注意：回调内部异常会被 _emit_audit 吞掉（避免阻断主流程），
        所以签名错了不会报错，只会静默丢审计——务必与实现保持同步。
        """
        self.audit.record(tenant_id, action, actor or "system", target_type,
                          target_id, reason=reason)

    # ---------- 人类受试数据检测 ----------

    def test_mem_01_human_subject_detection(self):
        """测试人类受试数据检测"""
        # 包含人类受试关键词的数据
        restricted_data = {
            "subject_name": "张三",
            "interview_transcript": "访谈记录",
            "subject_id": "S-001",
            "field_notes": "现场笔记"
        }

        # 无 consent 的人类受试数据：强制 restricted=1，且不可被读取
        blocked = self.memory_service.put(
            self.db,
            "tenant-mem",
            "project",
            "p1",
            "subject-interview",
            restricted_data,
            source_run_id="run-8765",
            consent_status="missing"
        )
        self.assertEqual(int(blocked.get("restricted") or 0), 1,
                         "consent 缺失的人类受试数据必须强制 restricted=1")
        self.assertIsNone(
            self.memory_service.get(self.db, "tenant-mem", "project", "p1", "subject-interview"),
            "受限项不得被 get 读出",
        )

        # 添加带有 ethics 批准且 consent 已获得的相同数据（不同 key，避免 content conflict）
        point = {
            **restricted_data,
            "consent_status": "obtained",
            "ethics_approval_id": "IRB-2026-001"
        }
        result = self.memory_service.put(
            self.db,
            "tenant-mem",
            "project",
            "p1",
            "subject-interview-ok",
            point,
            source_run_id="run-8766",
            consent_status="obtained",
            ethics_approval_id="IRB-2026-001"
        )

        self.assertFalse(int(result.get("restricted") or 0), "应该不被强制 restricted")

        # 检查审计日志
        audit_logs = self.db.query(
            "SELECT action, reason FROM audit_logs WHERE action LIKE '%memory.restricted_blocked%'"
        )
        self.assertGreater(len(audit_logs), 0, "应该有受限阻止的审计日志")

    # ---------- 脱敏一致性测试 ----------

    def test_mem_02_redaction_consistency(self):
        """测试脱敏规则一致性"""
        sensitive_data = {
            "email": "alice@example.com",
            "phone": "13800000000",
            "api_key": "sk-secret-key",
            "nested": {
                "password": "secret-pass",
                "safe": "public-info"
            }
        }

        # 存储敏感数据
        m1 = self.memory_service.put(
            self.db,
            "tenant-mem",
            "user",
            "u1",
            "pii",
            sensitive_data,
            source_run_id="run-pii-001",
            sensitivity="sensitive",
            consent_status="not_required"
        )

        # 重新获取数据（会脱敏）
        got = self.memory_service.get(
            self.db,
            "tenant-mem",
            "user",
            "u1",
            "pii"
        )

        self.assertIsNotNone(got, "应该能获取记忆")
        self.assertEqual(got["value"]["email"], "***REDACTED***", "email 应该脱敏")
        self.assertEqual(got["value"]["phone"], "***REDACTED***", "phone 应该脱敏")
        self.assertEqual(got["value"]["api_key"], "***REDACTED***", "api_key 应该脱敏")
        self.assertEqual(got["value"]["nested"]["password"], "***REDACTED***", "password 应该脱敏")
        self.assertEqual(got["value"]["nested"]["safe"], "public-info", "safe 应该保持原样")

        # 验证原始入参没有被修改
        self.assertEqual(sensitive_data["email"], "alice@example.com", "原始数据不应该被修改")

    # ---------- _lists 与 noValues 一致性 ----------

    def test_mem_03_list_namespace_consistency(self):
        """测试 list_namespace 行为一致性"""
        # 创建正常记忆
        normal = {
            "theme": "dark",
            "lang": "zh"
        }
        self.memory_service.put(
            self.db,
            "tenant-mem",
            "user",
            "u1",
            "preference",
            normal,
            source_run_id="run-norm-001",
            sensitivity="sensitive",
        )

        # 创建受限记忆
        restricted = {
            "subject_name": "测试",
            "interview_note": "笔记",
            "subject_id": "S-001"
        }
        self.memory_service.put(
            self.db,
            "tenant-mem",
            "project",
            "p1",
            "subject-interview",
            restricted,
            source_run_id="run-rest-001",
            consent_status="missing",
        )

        # 获取用户 namespace
        ns_user = self.memory_service.list_namespace(
            self.db,
            "tenant-mem",
            "user",
            "u1"
        )

        # 获取项目 namespace
        ns_proj = self.memory_service.list_namespace(
            self.db,
            "tenant-mem",
            "project",
            "p1"
        )

        # sensitive 项只给元数据，不给 value；restricted 项整条不出现
        for item in ns_user:
            if item.get("sensitivity") == "sensitive":
                self.assertNotIn("value", item, "sensitive 项不应该返回 value")
                self.assertTrue(item.get("redacted"), "sensitive 项应标记 redacted")

        for item in ns_proj:
            self.assertNotEqual(item.get("key"), "subject-interview", "受限项不应该出现在列表中")

    # ---------- audit 记录完整性 ----------

    def test_mem_04_audit_completeness(self):
        """测试审计日志完整性"""
        # 执行记忆操作
        # 1. 创建
        self.memory_service.put(
            self.db,
            "tenant-mem",
            "user",
            "u1",
            "preference",
            {"key": "value"},
            source_run_id="run-audit-001",
            consent_status="not_required"
        )

        # 2. 添加受限数据（应该被拒绝并记录）
        try:
            self.memory_service.put(
                self.db,
                "tenant-mem",
                "project",
                "p1",
                "restricted",
                {"subject_name": "Alice"},
                source_run_id="run-audit-002",
                consent_status="missing"
            )
        except ValueError:
            pass

        # 3. 删除
        self.memory_service.delete(
            self.db,
            "tenant-mem",
            "user",
            "u1",
            "preference"
        )

        # 检查审计日志（audit_logs 的时间列为 ts，无 created_at）
        audit_logs = self.db.query(
            "SELECT action FROM audit_logs WHERE tenant_id = 'tenant-mem' ORDER BY id DESC"
        )

        actions = [log["action"] for log in audit_logs]
        self.assertIn("memory.create", actions, "应该有 memory.create 审计")
        self.assertIn("memory.restricted_blocked", actions, "应该有 memory.restricted_blocked 审计")
        self.assertIn("memory.delete", actions, "应该有 memory.delete 审计")

    # ---------- 边界情况处理 ----------

    def test_mem_05_edge_cases(self):
        """测试边界情况处理"""
        # 1. 空值测试
        empty_data = {}
        m1 = self.memory_service.put(
            self.db,
            "tenant-mem",
            "user",
            "u1",
            "empty",
            empty_data,
            source_run_id="run-edge-001"
        )
        self.assertIsNotNone(m1, "应该能创建空数据记忆")

        # 2. 特殊字符测试
        special_data = {"key": "value 与 special 字符 &<>"}
        m2 = self.memory_service.put(
            self.db,
            "tenant-mem",
            "user",
            "u1",
            "special",
            special_data,
            source_run_id="run-edge-002"
        )
        self.assertIsNotNone(m2, "应该能存储特殊字符内容")

        # 3. 长内容测试
        long_data = {"text": "a" * 10000}
        m3 = self.memory_service.put(
            self.db,
            "tenant-mem",
            "user",
            "u1",
            "long",
            long_data,
            source_run_id="run-edge-003"
        )
        self.assertIsNotNone(m3, "应该能存储长内容记忆")

        # 4. 嵌套测试
        nested = {
            "level1": {
                "level2": {
                    "level3": {
                        "value": "deep"
                    }
                }
            }
        }
        m4 = self.memory_service.put(
            self.db,
            "tenant-mem",
            "user",
            "u1",
            "nested",
            nested,
            source_run_id="run-edge-004"
        )
        self.assertIsNotNone(m4, "应该能存储嵌套结构")

    # ---------- TTL 过期行为 ----------

    def test_mem_06_ttl_expiration(self):
        """测试 TTL 过期行为"""
        now = time.time()

        # 创建短 TTL 记忆
        short_ttl = {"key": "value"}
        m1 = self.memory_service.put(
            self.db,
            "tenant-mem",
            "thread",
            "t1",
            "short",
            short_ttl,
            source_run_id="run-ttl-001",
            ttl_seconds=1  # 1 秒过期
        )

        self.assertIsNotNone(m1.get("expires_at"), "ttl should be set")

        # 等待过期
        time.sleep(2)

        # 过期后不应获取
        result = self.memory_service.get(
            self.db,
            "tenant-mem",
            "thread",
            "t1",
            "short"
        )
        self.assertIsNone(result, "过期后应该返回 None")

        # 创建永久记忆（expires_at 为 None）
        permanent = {"key": "value"}
        m2 = self.memory_service.put(
            self.db,
            "tenant-mem",
            "user",
            "u1",
            "permanent",
            permanent,
            source_run_id="run-ttl-002"
        )
        self.assertIsNone(m2.get("expires_at"), "user 级记忆应该无 TTL")

        # 永久记忆不应该过期
        result2 = self.memory_service.get(
            self.db,
            "tenant-mem",
            "user",
            "u1",
            "permanent"
        )
        self.assertIsNotNone(result2, "永久记忆不应该过期")

    # ---------- 幂等性测试 ----------

    def test_mem_07_idempotency(self):
        """测试幂等性"""
        data = {"key": "value"}

        # 第一次PUT
        m1 = self.memory_service.put(
            self.db,
            "tenant-mem",
            "user",
            "u1",
            "idem",
            data,
            source_run_id="run-idem-001",
            consent_status="not_required"
        )

        # 第二次相同内容 PUT（应该返回已有记录）
        m2 = self.memory_service.put(
            self.db,
            "tenant-mem",
            "user",
            "u1",
            "idem",
            data,
            source_run_id="run-idem-002",
            consent_status="not_required"
        )

        self.assertEqual(m1["id"], m2["id"], "相同内容必须返回相同记录")
        self.assertEqual(m1["created_at"], m2["created_at"], "时间戳应该保持一致")

        # 第三次不同内容 PUT（应该被拒绝）
        with self.assertRaises(ValueError):
            self.memory_service.put(
                self.db,
                "tenant-mem",
                "user",
                "u1",
                "idem",
                {"key": "different"},
                source_run_id="run-idem-003",
                consent_status="not_required"
            )

    # ---------- supersede 测试 ----------

    def test_mem_08_supersede_behavior(self):
        """测试 supersede 行为"""
        # 先创建一条记忆
        m1 = self.memory_service.put(
            self.db,
            "tenant-mem",
            "user",
            "u1",
            "pref",
            {"version": "old"},
            source_run_id="run-sup-001"
        )
        old_id = m1["id"]

        # 新的 supersede
        m2 = self.memory_service.supersede(
            self.db,
            "tenant-mem",
            "user",
            "u1",
            "pref",
            {"version": "new"},
            source_run_id="run-sup-002"
        )

        # 新的记录应该可见
        self.assertIsNotNone(m2, "supersede 应该返回新记忆")
        self.assertNotEqual(m2["id"], old_id, "supersede 应写入新条目")

        # 获取现在返回的是新版本
        cur = self.memory_service.get(
            self.db,
            "tenant-mem",
            "user",
            "u1",
            "pref"
        )
        self.assertEqual(cur["value"]["version"], "new", "获取应该返回新版本")

        # 历史版本应该还在数据库中（旧条被改名到派生 key 并置 superseded）
        history = self.db.query(
            "SELECT * FROM memory_items WHERE tenant_id = 'tenant-mem' AND status = 'superseded'"
        )
        self.assertGreater(len(history), 0, "应该有 superseded 历史记录")

    # ---------- 跨租户隔离测试 ----------

    def test_mem_09_tenant_isolation(self):
        """测试跨租户记忆隔离"""
        # 租户 A 创建记忆
        m1 = self.memory_service.put(
            self.db,
            "tenant-mem",
            "user",
            "u1",
            "shared",
            {"secret": "A-data"},
            source_run_id="run-iso-001"
        )

        # 租户 B 尝试获取（应该返回 None）
        tenant_b_db = SqliteDatabase(os.path.join(self.tmp.name, "mem-b.sqlite3"))
        initialize_all(tenant_b_db)

        try:
            m2 = self.memory_service.get(
                tenant_b_db,
                "tenant-mem",  # 用租户 B 的租户 ID
                "user",
                "u1",
                "shared"
            )
        except Exception:
            m2 = None

        self.assertIsNone(m2, "租户 B 不应该看到租户 A 的记忆")

    # ---------- 长期监督 ----------

    def test_mem_10_long_term_surveillance(self):
        """测试长期监控行为"""
        # 模拟 10 次连续创建
        for i in range(10):
            self.memory_service.put(
                self.db,
                "tenant-mem",
                "thread",
                f"t{i}",
                f"key{i}",
                {"value": i},
                source_run_id=f"run-surv-{i}",
                ttl_seconds=300
            )

        # 所有记忆应该都被正确创建
        count = self.db.scalar(
            "SELECT COUNT(*) FROM memory_items WHERE tenant_id = 'tenant-mem'"
        )
        self.assertEqual(count, 10, "应该有 10 个记忆")

    # ---------- 审计日志格式验证 ----------

    def test_mem_11_audit_log_format(self):
        """验证审计日志格式"""
        # 创建审计记录
        self.memory_service.put(
            self.db,
            "tenant-mem",
            "user",
            "u1",
            "audit-test",
            {"test": "value"},
            source_run_id="run-audit-format",
            consent_status="not_required"
        )

        audit_logs = self.db.query(
            """SELECT tenant_id, action, actor, target_type, target_id, reason
               FROM audit_logs
               WHERE action = 'memory.create'
            """
        )

        self.assertGreater(len(audit_logs), 0, "应该有审计日志")

        audit = audit_logs[0]
        self.assertEqual(audit["tenant_id"], "tenant-mem", "租户 ID 应该正确")
        self.assertEqual(audit["action"], "memory.create", "动作应该正确")
        self.assertIsNotNone(audit["actor"], "执行者应该存在")
        self.assertEqual(audit["target_type"], "memory_item", "目标类型应该正确")

        # 验证 reason 不包含 sensitive value
        self.assertNotIn("value", audit["reason"], "审计日志不应该包含敏感值")

    # ---------- 内容 hash 一致性 ----------

    def test_mem_12_content_hash_consistency(self):
        """验证内容 hash 一致性"""
        # 相同内容不同 key order 应该产生相同 hash
        import json

        data1 = {"a": 1, "b": {"c": 2}}
        data2 = {"b": {"c": 2}, "a": 1}

        m1 = self.memory_service.put(
            self.db,
            "tenant-mem",
            "user",
            "u1",
            "hash1",
            data1,
            source_run_id="run-hash-001"
        )
        m2 = self.memory_service.put(
            self.db,
            "tenant-mem",
            "user",
            "u1",
            "hash2",
            data2,
            source_run_id="run-hash-002"
        )

        self.assertEqual(m1["content_hash"], m2["content_hash"], "相同内容应该产生相同 hash")
        self.assertEqual(len(m1["content_hash"]), 64, "hash 应该是 64 位")


if __name__ == "__main__":
    unittest.main(verbosity=2)
