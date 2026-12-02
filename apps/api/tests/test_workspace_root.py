"""工作空间根目录 → 路径围栏的端到端接线测试。

这条链有四段，任一段断了「agent 只能在这个文件夹里工作」就只是口号：
建空间时存 root_dir → 运行时按 run 查到 root → 工具调用带上 root →
`PluginRuntime.invoke` 里比对并拒绝越界。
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
from apps.api.services.workspaces import WorkspaceService  # noqa: E402
from plugins.runtime import PluginRuntime  # noqa: E402

ADMIN = {"Authorization": f"Bearer {issue_token('t-wp', 'u1', ['user', 'admin'])}"}
PLUGIN = "demo.fs"


class WorkspaceRootTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "wp.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)
        self.calls: list[dict] = []
        rt: PluginRuntime = self.app.state.plugins
        rt.set_handler("webhook", self._handler)

        # 一个真实的「工作目录」和它外面的一个文件
        self.root = os.path.realpath(os.path.join(self.tmp.name, "lab"))
        os.makedirs(self.root, exist_ok=True)
        self.inside = os.path.join(self.root, "paper.md")
        Path(self.inside).write_text("x", encoding="utf-8")
        self.outside = os.path.realpath(os.path.join(self.tmp.name, "secret.txt"))
        Path(self.outside).write_text("s", encoding="utf-8")
        self._register()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _handler(self, manifest, tool, params, trace_id):
        self.calls.append({"tool": tool, "params": params})
        return {"ok": True, "result": {"text": f"executed:{tool}"}}

    def _register(self) -> None:
        resp = self.client.post("/v1/plugins/manifests", json={
            "plugin_id": PLUGIN, "name": "文件插件", "version": "1.0.0",
            "author": "a3",
            "entry": {"type": "webhook", "tools": ["read_file", "write_file"]},
            "permissions": [], "data_policy": {"outbound": "none"},
            "risk_level": "low", "rate_limit": {"rps": 50, "daily": 9999},
        }, headers=ADMIN)
        self.assertEqual(resp.status_code, 201, resp.text)

    def _invoke(self, params: dict, workspace_id: str | None = None,
                root: str | None = None) -> dict:
        rt: PluginRuntime = self.app.state.plugins
        return rt.invoke("t-wp", PLUGIN, "read_file", params,
                         actor="u1", workspace_root=root if root is not None else "")

    # ---- 空间侧：root_dir 能存、能改、默认不限制
    def test_create_with_root_dir(self):
        r = self.client.post("/v1/workspaces",
                             json={"name": "实验室", "root_dir": self.root},
                             headers=ADMIN)
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.json()["root_dir"], self.root)

    def test_create_with_missing_root_dir_is_400(self):
        r = self.client.post("/v1/workspaces",
                             json={"name": "坏目录",
                                   "root_dir": os.path.join(self.tmp.name, "nope")},
                             headers=ADMIN)
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("不存在", r.text)

    def test_default_workspace_has_no_root(self):
        svc = WorkspaceService(self.db)
        self.assertEqual(svc.root_of("t-wp", ""), "")

    def test_patch_root_dir(self):
        r = self.client.post("/v1/workspaces", json={"name": "可改"},
                             headers=ADMIN)
        ws_id = r.json()["workspace_id"]
        self.assertEqual(r.json()["root_dir"], "")

        patched = self.client.patch(f"/v1/workspaces/{ws_id}",
                                    json={"root_dir": self.root}, headers=ADMIN)
        self.assertEqual(patched.status_code, 200, patched.text)
        self.assertEqual(patched.json()["root_dir"], self.root)
        self.assertEqual(WorkspaceService(self.db).root_of("t-wp", ws_id), self.root)

    # ---- 围栏侧：越界要被拒，且拒绝理由可读
    def test_outside_path_blocked(self):
        out = self._invoke({"path": self.outside}, root=self.root)
        self.assertEqual(out.get("error"), "PATH_OUT_OF_SCOPE", out)
        self.assertIn("越界", out.get("message", ""))
        self.assertEqual(self.calls, [], "越界请求不该真的执行插件")

    def test_inside_path_allowed(self):
        out = self._invoke({"path": self.inside}, root=self.root)
        self.assertNotIn("error", out, out)
        self.assertEqual(len(self.calls), 1)

    def test_parent_escape_blocked(self):
        out = self._invoke({"path": "../secret.txt"}, root=self.root)
        self.assertEqual(out.get("error"), "PATH_OUT_OF_SCOPE", out)

    def test_no_root_means_no_restriction(self):
        """默认空间不绑定目录：行为与升级前一致（否则存量用户全被拦）。"""
        out = self._invoke({"path": self.outside}, root="")
        self.assertNotIn("error", out, out)

    def test_http_invoke_can_scope_by_workspace(self):
        r = self.client.post("/v1/workspaces",
                             json={"name": "带目录", "root_dir": self.root},
                             headers=ADMIN)
        ws_id = r.json()["workspace_id"]
        body = {"tool": "read_file", "params": {"path": self.outside},
                "workspace_id": ws_id}
        resp = self.client.post(f"/v1/plugins/{PLUGIN}/invoke", json=body,
                                headers=ADMIN)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json().get("error"), "PATH_OUT_OF_SCOPE", resp.text)

        # 不带 workspace_id 时不限制（与旧调用方兼容）
        resp2 = self.client.post(f"/v1/plugins/{PLUGIN}/invoke",
                                 json={"tool": "read_file",
                                       "params": {"path": self.outside}},
                                 headers=ADMIN)
        self.assertNotIn("error", resp2.json(), resp2.text)

    def test_blocked_invocation_is_recorded(self):
        """被拦也要留痕（plugin_invocations.status=blocked_path），不能悄悄丢。"""
        self._invoke({"path": self.outside}, root=self.root)
        rows = self.db.query(
            "SELECT status FROM plugin_invocations WHERE tenant_id=? AND plugin_id=?",
            ("t-wp", PLUGIN))
        self.assertTrue(rows, "越界调用没有留下任何记录")
        self.assertIn("blocked_path", [str(r.get("status")) for r in rows])


if __name__ == "__main__":
    unittest.main()
