"""插件高风险工具（HITL）审批闭环测试。

这里守的是一条安全红线：**布尔位不能放行**。
改造前 `invoke(hitl_approved=True)` 直接跳过闸门——等于把审批降级成一句口号。
现在必须持一次性授权单，且授权单绑租户/插件/工具/参数指纹/有效期。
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
from plugins.runtime import PluginRuntime  # noqa: E402

ADMIN = {"Authorization": f"Bearer {issue_token('t-hitl', 'admin-1', ['user', 'admin'])}"}
USER = {"Authorization": f"Bearer {issue_token('t-hitl', 'user-1', ['user'])}"}
OTHER = {"Authorization": f"Bearer {issue_token('t-hitl-b', 'admin-2', ['user', 'admin'])}"}
PLUGIN = "demo.dangerous"


class HitlGrantTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "hitl.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        # webhook 类型注入一个假执行器：不联网，专测闸门
        self.calls: list[dict] = []
        rt: PluginRuntime = self.app.state.plugins
        rt.set_handler("webhook", self._handler)
        self.client = TestClient(self.app)
        self._register()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _handler(self, manifest, tool, params, trace_id):
        self.calls.append({"tool": tool, "params": params})
        return {"ok": True, "result": {"text": f"executed:{tool}"}}

    def _register(self, risk: str = "high") -> None:
        resp = self.client.post("/v1/plugins/manifests", json={
            "plugin_id": PLUGIN, "name": "危险插件", "version": "1.0.0",
            "author": "test",
            "entry": {"type": "webhook", "tools": ["drop_table", "wipe_disk"]},
            "permissions": [], "data_policy": {"outbound": "none"},
            "risk_level": risk, "rate_limit": {"rps": 50, "daily": 1000},
            # 校验层要求：high 风险必须显式声明 hitl_required，不允许「风险高但不要审批」
            "hitl_required": risk == "high",
        }, headers=ADMIN)
        self.assertEqual(resp.status_code, 201, resp.text)

    # ---- 工具
    def request_grant(self, tool: str = "drop_table", params: dict | None = None,
                      hdr=USER, ttl: int = 600):
        return self.client.post(f"/v1/plugins/{PLUGIN}/hitl-request",
                                json={"tool": tool,
                                      "params": params if params is not None else {"table": "users"},
                                      "reason": "测试", "ttl_seconds": ttl},
                                headers=hdr)

    def decide(self, request_id: str, decision: str = "approve", hdr=ADMIN):
        return self.client.post(f"/v1/plugins/hitl/{request_id}/decide",
                                json={"decision": decision}, headers=hdr)

    def invoke(self, params: dict | None = None, request_id: str = "",
               approved: bool = False, hdr=USER, tool: str = "drop_table"):
        return self.client.post(f"/v1/plugins/{PLUGIN}/invoke",
                                json={"tool": tool,
                                      "params": params if params is not None else {"table": "users"},
                                      "hitl_request_id": request_id or None,
                                      "hitl_approved": approved},
                                headers=hdr)

    # ---- 核心：布尔位不再能放行
    def test_boolean_flag_alone_is_rejected(self):
        resp = self.invoke(approved=True)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("授权单", resp.json()["error"]["message"])
        self.assertEqual(self.calls, [], "没有授权单却执行了，闸门失效")

    def test_without_any_grant_rejected(self):
        resp = self.invoke()
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.calls, [])

    # ---- 正常闭环
    def test_full_approve_then_execute_once(self):
        grant = self.request_grant().json()
        self.assertEqual(grant["status"], "pending")
        self.assertEqual(grant["requested_by"], "user-1")

        decided = self.decide(grant["request_id"]).json()
        self.assertEqual(decided["status"], "approved")

        ok = self.invoke(request_id=grant["request_id"])
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json().get("text"), "executed:drop_table")
        self.assertEqual(len(self.calls), 1)

        # 一次性：同一张单不能再用
        again = self.invoke(request_id=grant["request_id"])
        self.assertEqual(again.status_code, 400)
        self.assertEqual(len(self.calls), 1, "授权单被重复使用")

    def test_rejected_grant_cannot_execute(self):
        grant = self.request_grant().json()
        self.decide(grant["request_id"], "reject")
        resp = self.invoke(request_id=grant["request_id"])
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.calls, [])

    def test_params_must_match_grant(self):
        """批准「删 users 表」不能拿去删别的表——参数指纹是这条的守门人。"""
        grant = self.request_grant(params={"table": "users"}).json()
        self.decide(grant["request_id"])
        resp = self.invoke(params={"table": "orders"}, request_id=grant["request_id"])
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.calls, [])

    def test_tool_must_match_grant(self):
        grant = self.request_grant(tool="drop_table").json()
        self.decide(grant["request_id"])
        resp = self.invoke(tool="wipe_disk", request_id=grant["request_id"])
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.calls, [])

    def test_expired_grant_rejected(self):
        grant = self.request_grant(ttl=30).json()
        self.decide(grant["request_id"])
        # 直接把过期时间改到过去，模拟超时（不真睡 30 秒）
        self.db.execute("UPDATE plugin_hitl_grants SET expires_at=? WHERE request_id=?",
                        ("2020-01-01T00:00:00.000Z", grant["request_id"]))
        resp = self.invoke(request_id=grant["request_id"])
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.calls, [])
        row = self.db.query("SELECT status FROM plugin_hitl_grants WHERE request_id=?",
                            (grant["request_id"],))
        self.assertEqual(row[0]["status"], "expired")

    # ---- 权限与隔离
    def test_non_admin_cannot_decide(self):
        grant = self.request_grant().json()
        resp = self.decide(grant["request_id"], hdr=USER)
        self.assertEqual(resp.status_code, 403)

    def test_other_tenant_cannot_see_or_decide(self):
        grant = self.request_grant().json()
        listed = self.client.get("/v1/plugins/hitl", headers=OTHER).json()
        self.assertEqual(listed["total"], 0)
        resp = self.decide(grant["request_id"], hdr=OTHER)
        self.assertEqual(resp.status_code, 404)

    def test_user_only_sees_own_grants(self):
        grant = self.request_grant().json()
        mine = self.client.get("/v1/plugins/hitl", headers=USER).json()
        self.assertEqual([g["request_id"] for g in mine["grants"]], [grant["request_id"]])
        others = self.client.get(
            "/v1/plugins/hitl",
            headers={"Authorization": f"Bearer {issue_token('t-hitl', 'user-2', ['user'])}"}
        ).json()
        self.assertEqual(others["total"], 0)

    def test_four_eyes_blocks_self_approval(self):
        grant = self.request_grant(hdr=ADMIN).json()
        os.environ["SCILOOP_HITL_FOUR_EYES"] = "1"
        try:
            resp = self.decide(grant["request_id"], hdr=ADMIN)
            self.assertEqual(resp.status_code, 403)
            self.assertIn("四眼", resp.json()["error"]["message"])
        finally:
            os.environ.pop("SCILOOP_HITL_FOUR_EYES", None)

    def test_self_approval_allowed_by_default_but_flagged(self):
        grant = self.request_grant(hdr=ADMIN).json()
        body = self.decide(grant["request_id"], hdr=ADMIN).json()
        self.assertTrue(body["self_approved"])

    # ---- 边界
    def test_low_risk_plugin_needs_no_grant(self):
        self._register(risk="low")
        resp = self.invoke(request_id="")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(len(self.calls), 1)

    def test_low_risk_plugin_rejects_pointless_grant_request(self):
        self._register(risk="low")
        resp = self.request_grant()
        self.assertEqual(resp.status_code, 400)
        self.assertIn("不需要授权单", resp.json()["error"]["message"])

    def test_idempotent_decision(self):
        grant = self.request_grant().json()
        first = self.decide(grant["request_id"]).json()
        second = self.decide(grant["request_id"]).json()
        self.assertFalse(first["idempotent"])
        self.assertTrue(second["idempotent"])

    def test_audit_trail_recorded(self):
        grant = self.request_grant().json()
        self.decide(grant["request_id"])
        self.invoke(request_id=grant["request_id"])
        actions = [r["action"] for r in self.db.query(
            "SELECT action FROM audit_logs WHERE tenant_id=? ORDER BY id", ("t-hitl",))]
        self.assertIn("plugin.hitl.approve", actions)
        self.assertIn("plugin.hitl.consume", actions)


if __name__ == "__main__":
    unittest.main()
