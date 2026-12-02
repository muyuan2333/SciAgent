"""工作空间：隔离语义的端到端测试。

验证命令：
    cd sciagent && SCILOOP_ENV=ci python -m pytest apps/api/tests/test_workspaces.py -q

覆盖的是「隔离真的成立」而不是「接口能返回 200」：
- 默认空间是虚拟空间（id=''），存量数据不改一行就归位；
- 跨租户不可见、不可用（按不存在处理，不泄露他人空间存在性）；
- run / 文件 / 记忆三类数据都按空间过滤；
- 删空间是「迁回默认空间」，不是级联删除。
"""
from __future__ import annotations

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
from apps.api.db import SqliteDatabase  # noqa: E402
from apps.api.events import EventBus  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402
from apps.api.security import issue_token  # noqa: E402
from apps.api.services.workspaces import (  # noqa: E402
    DEFAULT_WORKSPACE, workspace_ns_id,
)

TENANT = "tenant-ws"
OTHER = "tenant-other"
HDR = {"Authorization": f"Bearer {issue_token(TENANT, 'u1', ['user', 'admin'])}"}
HDR_OTHER = {"Authorization": f"Bearer {issue_token(OTHER, 'u2', ['user', 'admin'])}"}

_ENV_KEYS = ("SCILOOP_DEMO_EXECUTOR", "SCILOOP_ORCHESTRATOR")


class WorkspaceTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = {k: os.environ.get(k) for k in _ENV_KEYS}
        for key in _ENV_KEYS:
            os.environ[key] = "0"          # 不让后台执行器抢跑，测试只看数据面

        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "ws.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        try:
            self.db.close()
        except Exception:
            pass
        self.tmp.cleanup()
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # ---------------- helpers ----------------
    def new_workspace(self, name: str, headers=None) -> str:
        r = self.client.post("/v1/workspaces", headers=headers or HDR,
                             json={"name": name, "description": ""})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["workspace_id"]

    def new_run(self, goal: str, workspace_id=None, headers=None) -> dict:
        body = {"goal": goal}
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        r = self.client.post("/v1/runs", headers=headers or HDR, json=body)
        return {"status": r.status_code, "body": r.json()}

    def upload(self, name: str, workspace_id=None, headers=None) -> dict:
        data = {"workspace_id": workspace_id} if workspace_id is not None else {}
        r = self.client.post(
            "/v1/files/upload", headers=headers or HDR,
            files={"file": (name, b"hello workspace", "text/plain")}, data=data)
        return {"status": r.status_code, "body": r.json()}


class WorkspaceCrudTest(WorkspaceTestBase):
    def test_01_default_space_is_virtual_and_listed_first(self) -> None:
        r = self.client.get("/v1/workspaces", headers=HDR)
        self.assertEqual(r.status_code, 200)
        items = r.json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["workspace_id"], "")
        self.assertEqual(items[0]["name"], "默认空间")

    def test_02_create_and_count(self) -> None:
        ws = self.new_workspace("钙钛矿湿度稳定性")
        self.assertTrue(ws.startswith("ws_"))
        self.new_run("钙钛矿钝化层研究", workspace_id=ws)

        items = self.client.get("/v1/workspaces", headers=HDR).json()["items"]
        by_id = {w["workspace_id"]: w for w in items}
        self.assertEqual(by_id[ws]["runs"], 1)
        self.assertEqual(by_id[""]["runs"], 0)

    def test_03_duplicate_name_rejected(self) -> None:
        self.new_workspace("同名空间")
        r = self.client.post("/v1/workspaces", headers=HDR, json={"name": "同名空间"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("同名", r.json()["error"]["message"])

    def test_04_blank_name_rejected(self) -> None:
        r = self.client.post("/v1/workspaces", headers=HDR, json={"name": "   "})
        self.assertEqual(r.status_code, 400)

    def test_05_rename_and_patch(self) -> None:
        ws = self.new_workspace("旧名")
        r = self.client.patch(f"/v1/workspaces/{ws}", headers=HDR,
                              json={"name": "新名", "description": "改过"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["name"], "新名")
        self.assertEqual(r.json()["description"], "改过")

    def test_06_default_space_cannot_be_patched(self) -> None:
        # 空 id 在路径里无法表达，用空格绕过（服务层 strip 后视为默认空间）
        r = self.client.patch("/v1/workspaces/%20", headers=HDR, json={"name": "x"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("默认空间", r.json()["error"]["message"])


class WorkspaceIsolationTest(WorkspaceTestBase):
    def test_10_cross_tenant_invisible(self) -> None:
        ws = self.new_workspace("A 的空间")
        items = self.client.get("/v1/workspaces", headers=HDR_OTHER).json()["items"]
        self.assertEqual([w["workspace_id"] for w in items], [""])

        # 拿到 id 也不能用：按不存在处理，不暴露「别人有这个空间」
        r = self.client.get(f"/v1/workspaces/{ws}", headers=HDR_OTHER)
        self.assertEqual(r.status_code, 400)
        got = self.new_run("越权尝试", workspace_id=ws, headers=HDR_OTHER)
        self.assertEqual(got["status"], 400)

    def test_11_run_list_filtered_by_workspace(self) -> None:
        ws = self.new_workspace("课题甲")
        self.new_run("课题甲的目标", workspace_id=ws)
        self.new_run("默认空间的目标")

        only_default = self.client.get("/v1/runs?workspace_id=", headers=HDR).json()
        self.assertEqual([r["goal"] for r in only_default["items"]], ["默认空间的目标"])

        only_ws = self.client.get(f"/v1/runs?workspace_id={ws}", headers=HDR).json()
        self.assertEqual([r["goal"] for r in only_ws["items"]], ["课题甲的目标"])
        self.assertEqual(only_ws["items"][0]["workspace_id"], ws)

        # 不传参数 → 不过滤（升级前调用方语义）
        all_runs = self.client.get("/v1/runs", headers=HDR).json()
        self.assertEqual(all_runs["total"], 2)

    def test_12_run_records_workspace_id(self) -> None:
        ws = self.new_workspace("课题乙")
        got = self.new_run("归属检查", workspace_id=ws)
        self.assertEqual(got["status"], 201)
        self.assertEqual(got["body"]["workspace_id"], ws)
        row = self.db.query("SELECT workspace_id FROM runs WHERE run_uid=?",
                            (got["body"]["run_id"],))[0]
        self.assertEqual(row["workspace_id"], ws)

    def test_13_unknown_workspace_rejected(self) -> None:
        got = self.new_run("非法空间", workspace_id="ws_not_exist")
        self.assertEqual(got["status"], 400)

    def test_14_files_filtered_by_workspace(self) -> None:
        ws = self.new_workspace("课题丙")
        up = self.upload("paper.pdf", workspace_id=ws)
        self.assertEqual(up["status"], 200)
        self.assertEqual(up["body"]["workspace_id"], ws)
        self.upload("default.txt")

        only_ws = self.client.get(f"/v1/files?workspace_id={ws}", headers=HDR).json()
        self.assertEqual([f["filename"] for f in only_ws["files"]], ["paper.pdf"])

        only_default = self.client.get("/v1/files?workspace_id=", headers=HDR).json()
        self.assertEqual([f["filename"] for f in only_default["files"]], ["default.txt"])

        all_files = self.client.get("/v1/files", headers=HDR).json()
        self.assertEqual(all_files["total"], 2)

    def test_15_legacy_rows_belong_to_default_space(self) -> None:
        """升级前的数据 workspace_id 为空 → 天然属于默认空间，不需要迁移脚本。"""
        r = self.client.post("/v1/runs", headers=HDR, json={"goal": "老数据"})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()["workspace_id"], "")

        default_runs = self.client.get("/v1/runs?workspace_id=", headers=HDR).json()
        self.assertIn(r.json()["run_id"], [x["run_id"] for x in default_runs["items"]])


class WorkspaceMemoryIsolationTest(WorkspaceTestBase):
    def put_memory(self, key: str, text: str, workspace_id=None) -> int:
        body = {
            "namespace": "project", "ns_id": "ignored-when-workspace-given",
            "key": key, "value": {"text": text}, "memory_type": "finding",
            "status": "candidate", "sensitivity": "internal",
            "source_run_id": "run_test",
        }
        qs = "" if workspace_id is None else f"?workspace_id={workspace_id}"
        r = self.client.put(f"/v1/memory/project/ns/{key}{qs}", headers=HDR, json=body)
        return r.status_code

    def test_20_memory_isolated_between_workspaces(self) -> None:
        ws_a = self.new_workspace("记忆甲")
        ws_b = self.new_workspace("记忆乙")

        self.assertEqual(self.put_memory("same-key", "甲空间的结论", ws_a), 200)
        # 同一个 key 写进另一个空间：内容不同也不该触发 content conflict
        self.assertEqual(self.put_memory("same-key", "乙空间的结论", ws_b), 200)

        list_a = self.client.get(
            f"/v1/memory/project?workspace_id={ws_a}", headers=HDR).json()
        items_a = list_a if isinstance(list_a, list) else list_a.get("items", [])
        text_a = " ".join(str(i.get("value")) for i in items_a)
        self.assertIn("甲空间的结论", text_a)
        self.assertNotIn("乙空间的结论", text_a)

    def test_21_default_space_ns_id_unchanged(self) -> None:
        """默认空间的 ns_id 与升级前一致（= tenant_id），存量记忆才不会失联。"""
        self.assertEqual(workspace_ns_id(TENANT, DEFAULT_WORKSPACE), TENANT)
        self.assertEqual(workspace_ns_id(TENANT, "ws_abc"), f"{TENANT}:ws_abc")


class WorkspaceDeleteTest(WorkspaceTestBase):
    def test_30_delete_with_data_requires_force(self) -> None:
        ws = self.new_workspace("待删空间")
        self.new_run("要保留的运行", workspace_id=ws)

        r = self.client.delete(f"/v1/workspaces/{ws}", headers=HDR)
        self.assertEqual(r.status_code, 409)
        self.assertIn("force", r.json()["error"]["message"])

    def test_31_force_delete_migrates_to_default(self) -> None:
        ws = self.new_workspace("待删空间")
        created = self.new_run("要保留的运行", workspace_id=ws)
        self.upload("keep.txt", workspace_id=ws)

        r = self.client.delete(f"/v1/workspaces/{ws}?force=true", headers=HDR)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["migrated"]["runs"], 1)

        # 数据没被删，只是迁回默认空间
        default_runs = self.client.get("/v1/runs?workspace_id=", headers=HDR).json()
        self.assertIn(created["body"]["run_id"],
                      [x["run_id"] for x in default_runs["items"]])
        default_files = self.client.get("/v1/files?workspace_id=", headers=HDR).json()
        self.assertIn("keep.txt", [f["filename"] for f in default_files["files"]])

        # 空间本身已经没了
        self.assertEqual(self.client.get(f"/v1/workspaces/{ws}", headers=HDR).status_code,
                         400)

    def test_32_empty_space_deletes_without_force(self) -> None:
        ws = self.new_workspace("空空间")
        r = self.client.delete(f"/v1/workspaces/{ws}", headers=HDR)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["deleted"])


class WorkspaceSchemaMigrationTest(unittest.TestCase):
    """老库（无 workspace_id 列）升级时必须自动补列，且存量行落默认空间。"""

    def test_40_old_db_gets_column_and_default(self) -> None:
        import sqlite3
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        path = os.path.join(tmp.name, "old.sqlite3")
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE runs (id INTEGER PRIMARY KEY, run_uid TEXT, tenant_id TEXT NOT NULL,"
            " user_id TEXT, goal TEXT, status TEXT, state_json TEXT, version INT,"
            " brief_json TEXT, kb_ids_json TEXT, stage TEXT, gates_passed_json TEXT,"
            " created_at TEXT, updated_at TEXT)")
        conn.execute(
            "INSERT INTO runs (run_uid,tenant_id,user_id,goal,status,state_json,kb_ids_json,"
            "gates_passed_json,created_at,updated_at) VALUES ('r1','t1','u','g','completed',"
            "'{}','[]','{}','now','now')")
        conn.commit()
        conn.close()

        db = SqliteDatabase(path)
        try:
            initialize_all(db)
            cols = {r["name"] for r in db.query("PRAGMA table_info(runs)")}
            self.assertIn("workspace_id", cols)
            row = db.query("SELECT workspace_id FROM runs WHERE run_uid='r1'")[0]
            self.assertEqual(row["workspace_id"], "")
            # 幂等：再跑一次不报错
            initialize_all(db)
        finally:
            db.close()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
