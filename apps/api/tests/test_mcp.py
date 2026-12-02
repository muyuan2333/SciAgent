"""MCP 接入测试：真起一个 stdio server 进程，验证握手、列工具、调工具、权限与降级。

不依赖网络：服务端是仓库内的 `mcp_fixture_server.py`。
"""
from __future__ import annotations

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
from apps.api.tests import mcp_http_fixture  # noqa: E402
from plugins.mcp_client import (HTTPMCPClient, MCPError,  # noqa: E402
                                StdioMCPClient, check_command_allowed,
                                create_client, flatten_content, flatten_resource,
                                probe, probe_http)

FIXTURE = str(Path(__file__).with_name("mcp_fixture_server.py"))
ADMIN = {"Authorization": f"Bearer {issue_token('t-mcp', 'u', ['user', 'admin'])}"}
PLAIN = {"Authorization": f"Bearer {issue_token('t-mcp', 'u2', ['user'])}"}


class ClientTest(unittest.TestCase):
    def test_reject_unlisted_command(self):
        with self.assertRaises(MCPError):
            check_command_allowed("powershell")

    def test_handshake_and_call(self):
        with StdioMCPClient(sys.executable, [FIXTURE], timeout=20) as client:
            self.assertEqual(client.server_info.get("name"), "fixture-mcp")
            self.assertEqual(client.protocol_version, "2024-11-05")
            tools = client.list_tools()
            self.assertEqual([t["name"] for t in tools], ["echo", "add"])
            out = client.call_tool("echo", {"text": "你好"})
            self.assertEqual(flatten_content(out), "echo:你好")
            num = client.call_tool("add", {"a": 2, "b": 40})
            self.assertEqual(flatten_content(num), "42.0")

    def test_unknown_tool_raises(self):
        with StdioMCPClient(sys.executable, [FIXTURE], timeout=20) as client:
            with self.assertRaises(MCPError):
                client.call_tool("nope", {})

    def test_probe_returns_schema(self):
        info = probe(sys.executable, [FIXTURE])
        self.assertTrue(info["ok"])
        self.assertEqual({t["name"] for t in info["tools"]}, {"echo", "add"})
        schema = next(t for t in info["tools"] if t["name"] == "add")["input_schema"]
        self.assertEqual(schema["properties"]["a"]["type"], "number")


class OptionalCapabilityTest(unittest.TestCase):
    """resources / prompts 是**可选**能力：有就用，没有不能算故障。"""

    def test_list_resources_and_read(self):
        with StdioMCPClient(sys.executable, [FIXTURE], timeout=20) as client:
            self.assertIn("resources", client.capabilities)
            items = client.list_resources()
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["uri"], "file:///notes/paper.md")
            self.assertEqual(items[0]["mimeType"], "text/markdown")

            raw = client.read_resource("file:///notes/paper.md")
            # 字段名是 contents（复数），用 flatten_content 会拿到空串
            self.assertEqual(flatten_content(raw), "")
            text = flatten_resource(raw)
            self.assertIn("8% 以下", text)

    def test_list_prompts_and_get(self):
        with StdioMCPClient(sys.executable, [FIXTURE], timeout=20) as client:
            prompts = client.list_prompts()
            self.assertEqual([p["name"] for p in prompts], ["summarize"])
            self.assertEqual(prompts[0]["arguments"][0]["name"], "text")

            got = client.get_prompt("summarize", {"text": "abc"})
            self.assertEqual(got["messages"][0]["content"]["text"], "请总结：abc")

    def test_unknown_resource_raises_with_code(self):
        with StdioMCPClient(sys.executable, [FIXTURE], timeout=20) as client:
            with self.assertRaises(MCPError) as ctx:
                client.read_resource("file:///nope.md")
            self.assertEqual(ctx.exception.code, -32602)

    def test_tools_only_server_declares_no_extras(self):
        with StdioMCPClient(sys.executable, [FIXTURE, "--tools-only"],
                            timeout=20) as client:
            self.assertNotIn("resources", client.capabilities)
            self.assertNotIn("prompts", client.capabilities)
            with self.assertRaises(MCPError) as ctx:
                client.list_resources()
            # -32601 = 服务端没有这个能力，不是连接坏了
            self.assertEqual(ctx.exception.code, -32601)

    def test_probe_reports_extras(self):
        info = probe(sys.executable, [FIXTURE])
        self.assertTrue(info["ok"])
        self.assertEqual(len(info["resources"]), 1)
        self.assertEqual(len(info["prompts"]), 1)
        self.assertEqual(info["unsupported"], [])
        self.assertEqual(info["errors"], {})

    def test_probe_marks_unsupported_without_error(self):
        info = probe(sys.executable, [FIXTURE, "--tools-only"])
        self.assertTrue(info["ok"])
        self.assertEqual(info["resources"], [])
        self.assertEqual(sorted(info["unsupported"]), ["prompts", "resources"])
        self.assertEqual(info["errors"], {})


class HttpTransportTest(unittest.TestCase):
    """streamable HTTP 传输：JSON 与 SSE 两种响应都要能解析。"""

    @classmethod
    def setUpClass(cls):
        cls.srv = mcp_http_fixture.serve(0)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_handshake_and_call_json(self):
        url = f"http://127.0.0.1:{self.port}/mcp"
        with HTTPMCPClient(url, timeout=10) as client:
            self.assertEqual(client.server_info.get("name"), "fixture-http")
            self.assertEqual([t["name"] for t in client.list_tools()], ["echo"])
            out = client.call_tool("echo", {"text": "hi"})
            self.assertEqual(flatten_content(out), "http-echo:hi")
            self.assertEqual(client.session_id, "fixture-session")

    def test_sse_response_is_parsed(self):
        url = f"http://127.0.0.1:{self.port}/mcp?sse=1"
        with HTTPMCPClient(url, timeout=10) as client:
            out = client.call_tool("echo", {"text": "sse"})
            self.assertEqual(flatten_content(out), "http-echo:sse")

    def test_probe_http(self):
        info = probe_http(f"http://127.0.0.1:{self.port}/mcp")
        self.assertTrue(info["ok"])
        self.assertEqual(info["tools"][0]["name"], "echo")

    def test_http_resources(self):
        url = f"http://127.0.0.1:{self.port}/mcp"
        with HTTPMCPClient(url, timeout=10) as client:
            # 空对象也是声明：{"resources": {}} 表示支持但无选项
            self.assertIn("resources", client.capabilities)
            self.assertEqual(len(client.list_resources()), 1)
            text = flatten_resource(client.read_resource("https://example.org/data.csv"))
            self.assertIn("1,2", text)
        info = probe_http(url)
        self.assertEqual(len(info["resources"]), 1)
        # http fixture 没实现 prompts/get，按「未声明」处理而不是报错
        self.assertIn("prompts", info["unsupported"])

    def test_create_client_selects_transport(self):
        self.assertIsInstance(create_client({"url": "http://127.0.0.1:1/mcp"}),
                              HTTPMCPClient)
        self.assertIsInstance(create_client({"command": sys.executable}),
                              StdioMCPClient)
        with self.assertRaises(MCPError):
            create_client({})

    def test_bad_url_rejected(self):
        with self.assertRaises(MCPError):
            HTTPMCPClient("file:///etc/passwd")


class PluginMcpTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "mcp.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        try:
            self.app.state.plugins.close_mcp()
        finally:
            self.db.close()
            self.tmp.cleanup()

    def _manifest(self, pid: str = "demo.mcp") -> dict:
        return {
            "plugin_id": pid,
            "name": "测试 MCP",
            "version": "1.0.0",
            "author": "a3",
            "entry": {"type": "mcp", "command": sys.executable,
                      "args": [FIXTURE], "tools": ["echo", "add"]},
            "permissions": [],
            "data_policy": {"outbound": "none"},
            "risk_level": "low",
            "rate_limit": {"rps": 20, "daily": 5000},
        }

    def test_probe_requires_admin(self):
        r = self.client.post("/v1/plugins/mcp/probe",
                             json={"command": sys.executable, "args": [FIXTURE]},
                             headers=PLAIN)
        self.assertEqual(r.status_code, 403)

    def test_probe_ok(self):
        r = self.client.post("/v1/plugins/mcp/probe",
                             json={"command": sys.executable, "args": [FIXTURE]},
                             headers=ADMIN)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertEqual(len(body["tools"]), 2)

    def test_register_requires_admin(self):
        r = self.client.post("/v1/plugins/manifests", json=self._manifest(),
                             headers=PLAIN)
        self.assertEqual(r.status_code, 403)

    def test_register_and_invoke(self):
        reg = self.client.post("/v1/plugins/manifests", json=self._manifest(),
                               headers=ADMIN)
        self.assertEqual(reg.status_code, 201, reg.text)

        r = self.client.post("/v1/plugins/demo.mcp/invoke",
                             json={"tool": "add", "params": {"a": 1, "b": 2}},
                             headers=ADMIN)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        # 成功时直接返回 handler 的 result（与 openapi 插件一致，无外层包装）
        self.assertEqual(body.get("text"), "3.0", body)
        self.assertFalse(body.get("is_error"))

        # 第二次调用复用同一进程，仍应正常
        r2 = self.client.post("/v1/plugins/demo.mcp/invoke",
                              json={"tool": "echo", "params": {"text": "hi"}},
                              headers=ADMIN)
        self.assertEqual(r2.json().get("text"), "echo:hi")

    def test_undeclared_tool_rejected(self):
        self.client.post("/v1/plugins/manifests", json=self._manifest(), headers=ADMIN)
        r = self.client.post("/v1/plugins/demo.mcp/invoke",
                             json={"tool": "delete_everything", "params": {}},
                             headers=ADMIN)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json().get("error"), "MCP_TOOL_NOT_DECLARED")

    def test_register_and_invoke_over_http(self):
        srv = mcp_http_fixture.serve(0)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            m = self._manifest("demo.mcp.http")
            m["entry"] = {"type": "mcp", "url": f"http://127.0.0.1:{port}/mcp",
                          "tools": ["echo"]}
            self.assertEqual(self.client.post("/v1/plugins/manifests", json=m,
                                              headers=ADMIN).status_code, 201)
            r = self.client.post("/v1/plugins/demo.mcp.http/invoke",
                                 json={"tool": "echo", "params": {"text": "web"}},
                                 headers=ADMIN)
            self.assertEqual(r.json().get("text"), "http-echo:web", r.text)
        finally:
            srv.shutdown()

    def test_bad_command_degrades_without_crashing(self):
        m = self._manifest("demo.bad")
        m["entry"] = {"type": "mcp", "command": "powershell", "args": []}
        self.client.post("/v1/plugins/manifests", json=m, headers=ADMIN)
        r = self.client.post("/v1/plugins/demo.bad/invoke",
                             json={"tool": "echo", "params": {}}, headers=ADMIN)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json().get("error"), "MCP_FAILED")
        self.assertIn("不允许启动", r.json().get("message", ""))

    # ---------------------------------------------------- resources / prompts
    def test_mcp_resources_route(self):
        self.client.post("/v1/plugins/manifests", json=self._manifest(), headers=ADMIN)
        r = self.client.get("/v1/plugins/demo.mcp/mcp/resources", headers=ADMIN)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["supported"])
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["resources"][0]["uri"], "file:///notes/paper.md")

    def test_mcp_resource_read_needs_admin(self):
        self.client.post("/v1/plugins/manifests", json=self._manifest(), headers=ADMIN)
        payload = {"uri": "file:///notes/paper.md"}

        denied = self.client.post("/v1/plugins/demo.mcp/mcp/resources/read",
                                  json=payload, headers=PLAIN)
        self.assertEqual(denied.status_code, 403, denied.text)

        r = self.client.post("/v1/plugins/demo.mcp/mcp/resources/read",
                             json=payload, headers=ADMIN)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertIn("8% 以下", body["text"])
        self.assertEqual(body["chars"], len(body["text"]))

    def test_mcp_read_unknown_resource_degrades(self):
        self.client.post("/v1/plugins/manifests", json=self._manifest(), headers=ADMIN)
        r = self.client.post("/v1/plugins/demo.mcp/mcp/resources/read",
                             json={"uri": "file:///nope.md"}, headers=ADMIN)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json().get("error"), "MCP_FAILED")
        self.assertIn("unknown resource", r.json().get("message", ""))

    def test_mcp_prompts_route(self):
        self.client.post("/v1/plugins/manifests", json=self._manifest(), headers=ADMIN)
        r = self.client.get("/v1/plugins/demo.mcp/mcp/prompts", headers=PLAIN)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([p["name"] for p in r.json()["prompts"]], ["summarize"])

        got = self.client.post("/v1/plugins/demo.mcp/mcp/prompts/get",
                               json={"name": "summarize", "arguments": {"text": "abc"}},
                               headers=PLAIN)
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual(got.json()["text"], "请总结：abc")

    def test_mcp_resources_unsupported_is_not_an_error(self):
        m = self._manifest("demo.tools")
        m["entry"] = {"type": "mcp", "command": sys.executable,
                      "args": [FIXTURE, "--tools-only"], "tools": ["echo"]}
        self.client.post("/v1/plugins/manifests", json=m, headers=ADMIN)

        r = self.client.get("/v1/plugins/demo.tools/mcp/resources", headers=ADMIN)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["ok"])
        self.assertFalse(r.json()["supported"])
        self.assertEqual(r.json()["resources"], [])

    def test_mcp_resources_on_missing_plugin_is_404(self):
        r = self.client.get("/v1/plugins/nope/mcp/resources", headers=ADMIN)
        self.assertEqual(r.status_code, 404, r.text)


class MissingCommandHintTest(unittest.TestCase):
    """命令不存在时要说清「缺什么、怎么办」，不能只回一句「不存在」。

    只测提示文案分派，不真起进程——CI 机器上 npx 可能装了也可能没装，
    真起进程会让用例随环境飘。
    """

    def _client(self, command: str):
        from plugins.mcp_client import StdioMCPClient

        return StdioMCPClient(command, [])

    def test_npx_hint_mentions_node(self):
        msg = self._client("npx")._missing_command_hint()
        self.assertIn("Node.js", msg)
        self.assertIn("nodejs.org", msg)
        self.assertIn("HTTP 传输", msg)

    def test_npx_cmd_variant_also_recognized(self):
        """Windows 上真实可执行名是 npx.CMD，basename 归一后仍要识别。"""
        self.assertIn("Node.js", self._client("npx.CMD")._missing_command_hint())

    def test_uvx_hint_mentions_uv(self):
        msg = self._client("uvx")._missing_command_hint()
        self.assertIn("uv", msg)

    def test_unknown_command_keeps_plain_message(self):
        # 构造时会被白名单拦下，所以先建一个合法命令再改 command
        client = self._client("python")
        client.command = "definitely-not-a-real-binary"
        msg = client._missing_command_hint()
        self.assertIn("命令不存在", msg)
        self.assertNotIn("Node.js", msg)


if __name__ == "__main__":
    unittest.main()
