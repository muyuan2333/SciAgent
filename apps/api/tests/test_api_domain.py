"""领域服务（KB / 文献 / 引用 / 导出 / 记忆 / 插件）HTTP 层回归测试。

验证命令：
    cd sciagent && SCILOOP_ENV=ci python -m pytest apps/api/tests/test_api_domain.py -q
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

os.environ.setdefault("SCILOOP_ENV", "ci")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from fastapi.testclient import TestClient  # noqa: E402

from apps.api.app import create_app  # noqa: E402
from apps.api.audit import AuditLog  # noqa: E402
from apps.api.db import SqliteDatabase  # noqa: E402
from apps.api.events import EventBus  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402
from apps.api.security import issue_token  # noqa: E402

TOKEN_A = issue_token("tenant-a", "user-a", ["user", "operator"])
TOKEN_B = issue_token("tenant-b", "user-b", ["user"])
HDR_A = {"Authorization": f"Bearer {TOKEN_A}"}
HDR_B = {"Authorization": f"Bearer {TOKEN_B}"}


class DomainServiceApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "domain.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    # ---------------- KB ----------------
    def test_01_collection_crud(self) -> None:
        r = self.client.post("/v1/kb/collections", json={
            "name": "光电", "field": "physics", "project_id": "p1"}, headers=HDR_A)
        self.assertEqual(r.status_code, 201, r.text)
        cid = r.json()["id"]
        self.assertEqual(r.json()["name"], "光电")

        r = self.client.get(f"/v1/kb/collections/{cid}", headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["version"], 1)

        r = self.client.patch(f"/v1/kb/collections/{cid}", json={
            "name": "光电子学", "version": 1}, headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["name"], "光电子学")
        self.assertEqual(r.json()["version"], 2)

        r = self.client.patch(f"/v1/kb/collections/{cid}", json={
            "name": "x", "version": 3}, headers=HDR_A)  # 乐观锁冲突
        self.assertEqual(r.status_code, 409)

        r = self.client.delete(f"/v1/kb/collections/{cid}", headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.client.get(f"/v1/kb/collections/{cid}", headers=HDR_A).status_code, 404)

    def test_02_isolation_and_versioned_item(self) -> None:
        cid = self.client.post("/v1/kb/collections", json={
            "name": "光电", "field": "physics"}, headers=HDR_A).json()["id"]
        r = self.client.post("/v1/kb/items", json={
            "collection_id": cid, "kind": "concept", "title": "MoS2 带隙",
            "content": {"value": 1.8}}, headers=HDR_A)
        self.assertEqual(r.status_code, 201, r.text)
        iid = r.json()["id"]
        self.assertEqual(r.json()["version"], 1)

        r = self.client.patch(f"/v1/kb/items/{iid}", json={
            "content": {"value": 1.9}, "expected_version": 1}, headers=HDR_A)
        self.assertEqual(r.json()["version"], 2)

        r = self.client.get(f"/v1/kb/items/{iid}/versions", headers=HDR_A)
        self.assertEqual(len(r.json()), 2)

        r = self.client.post(f"/v1/kb/items/{iid}/versions/1/restore",
                             json={"changed_by": "user-a"}, headers=HDR_A)
        self.assertEqual(r.json()["version"], 3)
        self.assertEqual(r.json()["content_json"]["value"], 1.8)

        # 跨租户：collection 查不到
        r = self.client.get(f"/v1/kb/collections/{cid}", headers=HDR_B)
        self.assertEqual(r.status_code, 404)

    def test_03_list_items_requires_collection_ids(self) -> None:
        r = self.client.get("/v1/kb/items", headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["items"], [])

    def test_04_permission(self) -> None:
        cid = self.client.post("/v1/kb/collections", json={
            "name": "光电", "field": "physics"}, headers=HDR_A).json()["id"]
        r = self.client.put("/v1/kb/permissions", json={
            "collection_id": cid, "subject_id": "user-b", "role": "reader"}, headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.get("/v1/kb/permissions", params={
            "collection_id": cid, "subject_id": "user-b"}, headers=HDR_A)
        self.assertTrue(r.json()["granted"])

    # ---------------- 文献 ----------------
    def test_05_works_and_merge(self) -> None:
        r = self.client.post("/v1/literature/works", json={
            "doi": "10.1021/acsnano.12345", "title": "MoS2 photodetector",
            "authors": ["A. Author"], "year": 2023, "venue": "ACS Nano",
            "canonical_url": "https://example.org/1"}, headers=HDR_A)
        self.assertEqual(r.status_code, 201, r.text)
        wid = r.json()["id"]

        # 同 DOI 重复 -> 幂等返回既有（须带 canonical_url，否则按自由文本拒绝）
        r2 = self.client.post("/v1/literature/works", json={
            "doi": "10.1021/acsnano.12345", "title": "MoS2 photodetector",
            "canonical_url": "https://example.org/1"}, headers=HDR_A)
        self.assertEqual(r2.json()["id"], wid)

        # 自由文本条目 -> 拒绝
        r = self.client.post("/v1/literature/works", json={
            "title": "hand written work"}, headers=HDR_A)
        self.assertEqual(r.status_code, 400)

        r = self.client.post("/v1/literature/works/merge", json={
            "keep_id": wid, "merge_id": wid}, headers=HDR_A)
        self.assertEqual(r.json()["status"], "noop")

    # ---------------- 引用 ----------------
    def test_06_render_and_styles(self) -> None:
        r = self.client.get("/v1/citations/styles", headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertGreaterEqual(len(r.json()), 8)

        r = self.client.get("/v1/citations/journal-style", params={
            "journal": "Nature Energy"}, headers=HDR_A)
        self.assertEqual(r.json()["style"], "nature")
        self.assertTrue(r.json()["matched"])

        r = self.client.post("/v1/citations/render", json={
            "style": "gb7714-2015", "work_ids": []}, headers=HDR_A)
        self.assertEqual(r.status_code, 422)  # work_ids 至少 1 项（pydantic 校验）

    # ---------------- 记忆 ----------------
    def test_07_memory_crud_and_restricted(self) -> None:
        r = self.client.put("/v1/memory/user/p1/key1", json={
            "namespace": "user", "ns_id": "p1", "key": "key1",
            "value": {"theme": "2D materials"}, "memory_type": "preference",
            "status": "verified", "source_run_id": "run-x"}, headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["restricted"])

        r = self.client.get("/v1/memory/user/p1/key1", headers=HDR_A)
        self.assertEqual(r.json()["value"]["theme"], "2D materials")

        r = self.client.get("/v1/memory/user", params={"ns_id": "p1"}, headers=HDR_A)
        self.assertEqual(len(r.json()), 1)

        r = self.client.delete("/v1/memory/user/p1/key1", headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.get("/v1/memory/user/p1/key1", headers=HDR_A)
        self.assertEqual(r.status_code, 404)

    def test_08_restricted_blocked(self) -> None:
        r = self.client.put("/v1/memory/thread/t1/key-ethics", json={
            "namespace": "thread", "ns_id": "t1", "key": "key-ethics",
            "value": {"subject_name": "张三", "interview_id": "I-001"},
            "memory_type": "finding", "status": "candidate",
            "consent_status": "partial", "source_run_id": "run-x"}, headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["restricted"])

        r = self.client.get("/v1/memory/thread/t1/key-ethics", headers=HDR_A)
        self.assertEqual(r.status_code, 404)  # 受限条目整条拦截

        r = self.client.get("/v1/memory/thread", params={"ns_id": "t1"}, headers=HDR_A)
        self.assertEqual(r.json(), [])  # 列表不列出

    def test_09_content_conflict_and_supersede(self) -> None:
        r = self.client.put("/v1/memory/user/p1/key-c", json={
            "namespace": "user", "ns_id": "p1", "key": "key-c",
            "value": {"v": 1}, "memory_type": "constraint", "status": "candidate",
            "source_run_id": "run-x"}, headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)

        r = self.client.put("/v1/memory/user/p1/key-c", json={
            "namespace": "user", "ns_id": "p1", "key": "key-c",
            "value": {"v": 2}, "memory_type": "constraint", "status": "candidate",
            "source_run_id": "run-x"}, headers=HDR_A)
        self.assertEqual(r.status_code, 409)

        r = self.client.post("/v1/memory/user/p1/key-c/supersede", json={
            "old_key": "key-c", "new_value": {"v": 2}}, headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("superseded_id", r.json())

        r = self.client.get("/v1/memory/user/p1/key-c", headers=HDR_A)
        self.assertEqual(r.json()["value"]["v"], 2)

    # ---------------- 插件 ----------------
    def test_10_plugin_lifecycle(self) -> None:
        r = self.client.post("/v1/plugins/manifests", json={
            "plugin_id": "demo-plugin", "name": "演示插件", "version": "1.0.0",
            "author": "A3", "entry": {"type": "openapi", "url": "https://api.example.com"},
            "permissions": ["network:domains[api.example.com]"], "data_policy": {
                "outbound": "metadata", "regions": ["cn"]}, "risk_level": "low",
            "rate_limit": {"rps": 10, "daily": 1000}}, headers=HDR_A)
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.json()["plugin_id"], "demo-plugin")

        r = self.client.get("/v1/plugins", headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertGreaterEqual(len(r.json()), 1)

        r = self.client.get("/v1/plugins/demo-plugin", headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)

        # 调用：low 风险，本地 handler 未注入 -> 降级返回（不抛）
        r = self.client.post("/v1/plugins/demo-plugin/invoke", json={
            "tool": "ping"}, headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)

        r = self.client.delete("/v1/plugins/demo-plugin", headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.get("/v1/plugins/demo-plugin", headers=HDR_A)
        self.assertEqual(r.status_code, 404)

    def test_11_high_risk_requires_hitl(self) -> None:
        r = self.client.post("/v1/plugins/manifests", json={
            "plugin_id": "risky-plugin", "name": "高风险插件", "version": "1.0.0",
            "author": "A3", "entry": {"type": "openapi", "url": "https://api.example.com"},
            "permissions": ["network:domains[api.example.com]"], "data_policy": {
                "outbound": "metadata", "regions": ["cn"]}, "risk_level": "high",
            "hitl_required": True, "rate_limit": {"rps": 1, "daily": 100}}, headers=HDR_A)
        self.assertEqual(r.status_code, 201, r.text)

        r = self.client.post("/v1/plugins/risky-plugin/invoke", json={
            "tool": "exfil"}, headers=HDR_A)
        self.assertEqual(r.status_code, 400)  # HITL 未批准 -> 拒绝

    def test_12_import_openapi(self) -> None:
        r = self.client.post("/v1/plugins/import-openapi", json={
            "url": "https://api.example.com/openapi.json"}, headers=HDR_A)
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["error"]["code"], "BAD_REQUEST")

    # ---------------- 导出 ----------------
    def test_13_export_queued(self) -> None:
        r = self.client.post("/v1/exports", json={
            "format": "docx", "target": {"collection_ids": [1]}}, headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("job_id", r.json())
        self.assertEqual(r.json()["status"], "queued")

        r = self.client.post("/v1/exports", json={
            "format": "unsupported", "target": {}}, headers=HDR_A)
        self.assertEqual(r.status_code, 400)

    # ---------------- 跨租户 ----------------
    def test_14_cross_tenant_isolation(self) -> None:
        cid = self.client.post("/v1/kb/collections", json={
            "name": "跨租户", "field": "physics"}, headers=HDR_A).json()["id"]
        r = self.client.get(f"/v1/kb/collections/{cid}", headers=HDR_B)
        self.assertEqual(r.status_code, 404)

        r = self.client.post("/v1/literature/works", json={
            "doi": "10.x/only-a", "title": "only A", "canonical_url": "https://a.example"},
            headers=HDR_A).json()["id"]
        r = self.client.get(f"/v1/literature/works/{r}", headers=HDR_B)
        self.assertEqual(r.status_code, 404)
