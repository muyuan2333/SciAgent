"""A2A 客户端与插件 handler 测试。

远端是仓库内的 ``a2a_fixture.py``（真 HTTP，固定节奏把任务推到 completed），
不走外网，也不依赖我们的服务端实现——这样「我调别人」这条路是真验证过的。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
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
from apps.api.tests import a2a_fixture  # noqa: E402
from plugins.a2a_client import A2AClient, A2AError, flatten_task, probe  # noqa: E402

ADMIN = {"Authorization": f"Bearer {issue_token('t-a2a-cli', 'u', ['user', 'admin'])}"}


class _ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.srv = a2a_fixture.serve(0)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()

    def client(self, token: str = a2a_fixture.TOKEN, url: str = "") -> A2AClient:
        return A2AClient(url or self.base, bearer=token, timeout=10)


# ============================================================ 客户端
class ClientTest(_ServerCase):
    def test_probe_reads_card_without_auth(self):
        info = probe(self.base)
        self.assertTrue(info["ok"])
        self.assertEqual(info["protocol_version"], "0.3.0")
        self.assertEqual(info["agent"]["name"], "Fixture Agent")
        self.assertEqual([t["name"] for t in info["tools"]], ["echo", "slow"])

    def test_card_url_normalisation(self):
        for raw in (self.base, f"{self.base}/a2a", f"{self.base}/",
                    f"{self.base}/.well-known/agent-card.json"):
            client = self.client(url=raw)
            self.assertEqual(client.fetch_card()["name"], "Fixture Agent", raw)
            self.assertTrue(client.rpc_url().endswith("/a2a"), raw)

    def test_run_polls_until_completed(self):
        out = self.client().run(text="说点什么", poll=0.01, timeout=10)
        self.assertEqual(out["state"], "completed")
        self.assertIn("远端处理完成", out["text"])
        self.assertTrue(out["taskId"].startswith("task_fixture_"))
        self.assertEqual(out["task"]["artifacts"][0]["artifactId"], "echo.txt")

    def test_run_with_skill(self):
        out = self.client().run(text="hi", skill_id="echo", poll=0.01, timeout=10)
        self.assertEqual(out["state"], "completed")

    def test_unknown_skill_raises_with_hint(self):
        with self.assertRaises(A2AError) as ctx:
            self.client().run(text="hi", skill_id="nope", poll=0.01, timeout=10)
        self.assertIn("参数不合法", str(ctx.exception))

    def test_task_not_found_hint(self):
        with self.assertRaises(A2AError) as ctx:
            self.client().get_task("task_missing")
        self.assertIn("任务不存在", str(ctx.exception))

    def test_bad_token_raises_http_error(self):
        with self.assertRaises(A2AError) as ctx:
            self.client(token="wrong").run(text="hi", poll=0.01, timeout=5)
        self.assertIn("401", str(ctx.exception))

    def test_timeout_on_stuck_task(self):
        with self.assertRaises(A2AError) as ctx:
            self.client().run(text="永远不会结束", skill_id="slow",
                              poll=0.01, timeout=0.3)
        self.assertIn("超时", str(ctx.exception))
        self.assertIn("taskId=", str(ctx.exception))

    def test_cancel(self):
        out = self.client().run(text="hi", skill_id="slow", wait=False)
        task = self.client().cancel(out["taskId"])
        self.assertEqual(task["status"]["state"], "canceled")

    def test_flatten_task_handles_data_parts(self):
        task = {"status": {"state": "completed", "message": {"parts": [
            {"kind": "text", "text": "先说一句"}]}},
            "artifacts": [{"artifactId": "a.docx", "parts": [
                {"kind": "data", "data": {"name": "a.docx", "sizeBytes": 12}}]}]}
        text = flatten_task(task)
        self.assertIn("先说一句", text)
        self.assertIn("a.docx", text)
        self.assertIn("二进制", text)

    def test_message_only_response_becomes_completed(self):
        """远端可能直接回 message 而不建任务，要当成一次已完成交互。"""
        class _Stub(A2AClient):
            def rpc(self, method, params=None):
                return {"kind": "message", "messageId": "m1", "role": "agent",
                        "parts": [{"kind": "text", "text": "直接回答"}]}
        out = _Stub(self.base).run(text="hi", poll=0.01, timeout=5)
        self.assertEqual(out["state"], "completed")
        self.assertIn("直接回答", out["text"])


# ============================================================ 插件 handler
class RuntimeHandlerTest(_ServerCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "a2a.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _manifest(self, plugin_id: str = "demo.a2a", tools=None,
                  outbound: str = "none") -> dict:
        return {
            "plugin_id": plugin_id, "name": "远端 Agent", "version": "1.0.0",
            "author": "test",
            "entry": {"type": "a2a", "url": self.base,
                      "tools": tools if tools is not None else ["echo", "slow"],
                      "bearer": a2a_fixture.TOKEN, "task_timeout": 10},
            "permissions": [], "data_policy": {"outbound": outbound, "regions": ["cn"]},
            "risk_level": "low", "rate_limit": {"rps": 50, "daily": 1000},
        }

    def _register(self, manifest: dict):
        return self.client.post("/v1/plugins/manifests", json=manifest, headers=ADMIN)

    def test_register_and_invoke_by_skill(self):
        self.assertEqual(self._register(self._manifest()).status_code, 201)
        resp = self.client.post("/v1/plugins/demo.a2a/invoke",
                                json={"tool": "echo", "params": {"text": "委派过去"}},
                                headers=ADMIN)
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertNotIn("error", body, body)
        self.assertIn("远端处理完成", body.get("text", ""))
        self.assertEqual(body.get("state"), "completed")

    def test_invoke_without_skill_uses_goal(self):
        self.assertEqual(self._register(self._manifest()).status_code, 201)
        resp = self.client.post("/v1/plugins/demo.a2a/invoke",
                                json={"tool": "send", "params": {"goal": "随便聊聊"}},
                                headers=ADMIN)
        body = resp.json()
        self.assertNotIn("error", body, body)
        self.assertIn("随便聊聊", body.get("text", ""))

    def test_scalar_params_become_skill_params(self):
        self.assertEqual(self._register(self._manifest()).status_code, 201)
        resp = self.client.post("/v1/plugins/demo.a2a/invoke",
                                json={"tool": "echo",
                                      "params": {"text": "hi", "topic": "CRISPR"}},
                                headers=ADMIN)
        self.assertNotIn("error", resp.json(), resp.text)

    def test_undeclared_skill_blocked(self):
        self.assertEqual(self._register(self._manifest(tools=["echo"])).status_code, 201)
        resp = self.client.post("/v1/plugins/demo.a2a/invoke",
                                json={"tool": "slow", "params": {"text": "x"}},
                                headers=ADMIN)
        self.assertEqual(resp.json().get("error"), "A2A_SKILL_NOT_DECLARED")

    def test_no_input_rejected(self):
        self.assertEqual(self._register(self._manifest()).status_code, 201)
        resp = self.client.post("/v1/plugins/demo.a2a/invoke",
                                json={"tool": "echo", "params": {}}, headers=ADMIN)
        self.assertEqual(resp.json().get("error"), "A2A_NO_INPUT")

    def test_entry_url_not_domain_checked_but_params_url_is(self):
        """entry.url 是对端地址（注册时把关）；params 里现填 URL 仍要过白名单。"""
        self.assertEqual(self._register(self._manifest(outbound="none")).status_code, 201)
        ok = self.client.post("/v1/plugins/demo.a2a/invoke",
                              json={"tool": "echo", "params": {"text": "hi"}},
                              headers=ADMIN)
        self.assertNotIn("error", ok.json(), ok.text)
        blocked = self.client.post("/v1/plugins/demo.a2a/invoke",
                                   json={"tool": "echo",
                                         "params": {"text": "hi",
                                                    "url": "http://evil.example.com/x"}},
                                   headers=ADMIN)
        # outbound=none 时任何外发目标都直接拒（OUTBOUND_FORBIDDEN 比域名不匹配更早命中），
        # 关键是「params 里现填的 URL 没被放过」
        self.assertIn(blocked.json().get("error"),
                      ("OUTBOUND_FORBIDDEN", "DOMAIN_NOT_ALLOWED"))

    def test_unreachable_remote_degrades(self):
        m = self._manifest(plugin_id="demo.a2a.dead")
        m["entry"]["url"] = "http://127.0.0.1:1"      # 没人监听
        self.assertEqual(self._register(m).status_code, 201)
        resp = self.client.post("/v1/plugins/demo.a2a.dead/invoke",
                                json={"tool": "echo", "params": {"text": "hi"}},
                                headers=ADMIN)
        self.assertEqual(resp.json().get("error"), "A2A_FAILED")

    def test_entry_type_accepted_by_manifest_schema(self):
        resp = self._register(self._manifest(plugin_id="demo.a2a.schema"))
        self.assertEqual(resp.status_code, 201, resp.text)
        self.assertEqual(resp.json()["entry_type"], "a2a")

    # ---- 一键接入（probe + connect）
    def test_probe_endpoint_lists_skills(self):
        resp = self.client.post("/v1/plugins/a2a/probe",
                                json={"url": self.base, "bearer": a2a_fixture.TOKEN},
                                headers=ADMIN)
        body = resp.json()
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["protocol_version"], "0.3.0")
        self.assertEqual([t["name"] for t in body["tools"]], ["echo", "slow"])

    def test_probe_endpoint_reports_unreachable(self):
        resp = self.client.post("/v1/plugins/a2a/probe",
                                json={"url": "http://127.0.0.1:1"}, headers=ADMIN)
        body = resp.json()
        self.assertFalse(body["ok"])
        self.assertTrue(body["error"])

    def test_connect_registers_plugin_in_one_step(self):
        resp = self.client.post("/v1/plugins/a2a/connect",
                                json={"url": self.base, "bearer": a2a_fixture.TOKEN,
                                      "skills": ["echo"]}, headers=ADMIN)
        self.assertEqual(resp.status_code, 201, resp.text)
        body = resp.json()
        self.assertEqual(body["entry_type"], "a2a")
        self.assertEqual(body["tools"], ["echo"])
        self.assertTrue(body["plugin_id"].startswith("a2a."))
        self.assertEqual(body["protocol_version"], "0.3.0")

        # 注册完能立刻调用
        invoke = self.client.post(f"/v1/plugins/{body['plugin_id']}/invoke",
                                  json={"tool": "echo", "params": {"text": "连通了"}},
                                  headers=ADMIN)
        self.assertIn("远端处理完成", invoke.json().get("text", ""))

    def test_connect_requires_admin(self):
        plain = {"Authorization": f"Bearer {issue_token('t-a2a-cli', 'u2', ['user'])}"}
        resp = self.client.post("/v1/plugins/a2a/connect",
                                json={"url": self.base}, headers=plain)
        self.assertEqual(resp.status_code, 403)

    def test_connect_rejects_unreachable(self):
        resp = self.client.post("/v1/plugins/a2a/connect",
                                json={"url": "http://127.0.0.1:1"}, headers=ADMIN)
        self.assertEqual(resp.status_code, 400)


if __name__ == "__main__":
    unittest.main()
