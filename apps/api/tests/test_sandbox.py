"""远程沙箱客户端测试。

红线：
1. **不假装能跑**：没配置就 `configured=false` 且不发请求；响应不可解析就算失败；
2. **不泄露 token**：错误串里出现 token 必须被抹掉；
3. **不放开内网**：默认拒绝环回/内网地址，测试靠 `SCILOOP_SANDBOX_ALLOW_LOOPBACK=1` 才连本地。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("SCILOOP_ENV", "ci")
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from apps.api import sandbox  # noqa: E402
from apps.api.app import create_app  # noqa: E402
from apps.api.audit import AuditLog  # noqa: E402
from apps.api.db import SqliteDatabase  # noqa: E402
from apps.api.events import EventBus  # noqa: E402
from apps.api.orchestration.context import RunContext  # noqa: E402
from apps.api.orchestration.nodes import compute  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402
from apps.api.security import issue_token  # noqa: E402

ADMIN = {"Authorization": f"Bearer {issue_token('t-sb', 'u', ['user', 'admin'])}"}
PLAIN = {"Authorization": f"Bearer {issue_token('t-sb', 'u2', ['user'])}"}
SECRET = "tok-should-never-leak"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    mode = "ok"

    def log_message(self, *a):
        pass

    def _send(self, code: int, obj) -> None:
        body = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):                       # noqa: N802
        if self.path.rstrip("/") in ("/health", "/healthz"):
            self._send(200, {"ok": True})
        else:
            self._send(404, {"error": "nope"})

    def do_POST(self):                      # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw or b"{}")
        except Exception:
            payload = {}
        mode = Handler.mode
        if mode == "ok":
            code = str(payload.get("code") or "")
            self._send(200, {"stdout": f"ran:{len(code)}", "stderr": "",
                             "exit_code": 0, "duration_ms": 7})
        elif mode == "alt":                 # 宽容解析：output / returncode
            self._send(200, {"output": "alt-out", "returncode": 0})
        elif mode == "nonzero":
            self._send(200, {"stdout": "", "stderr": "boom", "exit_code": 2})
        elif mode == "html":
            self._send(200, b"<html>not json</html>")
        elif mode == "empty":
            self._send(200, {"status": "queued"})
        elif mode in ("compute_ok", "compute_wrong"):
            # 复算脚本由平台拼好发过来，这里不真跑；按真实口径回一组数字
            n = 2 if mode == "compute_ok" else 3
            self._send(200, {
                "stdout": json.dumps({"n_evidence": n, "traceable_ratio": 0.5,
                                      "confidence_mean": 0.6}),
                "stderr": "", "exit_code": 0})
        elif mode == "http500":
            self._send(500, {"error": f"internal, token={SECRET}"})
        else:
            self._send(404, {"error": "unknown mode"})


class SandboxClientTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()

    def setUp(self) -> None:
        Handler.mode = "ok"
        os.environ["SCILOOP_SANDBOX_ALLOW_LOOPBACK"] = "1"
        os.environ["SCILOOP_SANDBOX_TOKEN"] = SECRET

    def tearDown(self) -> None:
        for key in ("SCILOOP_SANDBOX_URL", "SCILOOP_SANDBOX_TOKEN",
                    "SCILOOP_SANDBOX_ALLOW_LOOPBACK", "SCILOOP_SANDBOX_TIMEOUT"):
            os.environ.pop(key, None)

    def test_unconfigured_is_honest(self):
        os.environ.pop("SCILOOP_SANDBOX_URL", None)
        st = sandbox.status()
        self.assertFalse(st["configured"])
        self.assertFalse(st["reachable"])
        out = sandbox.execute("print(1)")
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "NOT_CONFIGURED")

    def test_status_reachable(self):
        os.environ["SCILOOP_SANDBOX_URL"] = self.base
        st = sandbox.status()
        self.assertTrue(st["configured"])
        self.assertTrue(st["reachable"], st)
        self.assertTrue(st["has_token"])
        self.assertNotIn(SECRET, json.dumps(st))       # token 本身绝不回传

    def test_execute_ok(self):
        os.environ["SCILOOP_SANDBOX_URL"] = self.base
        code = "print('hi')"
        out = sandbox.execute(code)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["stdout"], f"ran:{len(code)}")
        self.assertEqual(out["exit_code"], 0)
        self.assertEqual(out["duration_ms"], 7)

    def test_execute_accepts_alternate_field_names(self):
        os.environ["SCILOOP_SANDBOX_URL"] = self.base
        Handler.mode = "alt"
        out = sandbox.execute("x")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["stdout"], "alt-out")

    def test_nonzero_exit_is_failure_with_output(self):
        os.environ["SCILOOP_SANDBOX_URL"] = self.base
        Handler.mode = "nonzero"
        out = sandbox.execute("raise SystemExit(2)")
        self.assertFalse(out["ok"])
        self.assertEqual(out["exit_code"], 2)
        self.assertEqual(out["stderr"], "boom")
        self.assertEqual(out["error"], "NONZERO_EXIT")

    def test_non_json_response_is_failure(self):
        os.environ["SCILOOP_SANDBOX_URL"] = self.base
        Handler.mode = "html"
        out = sandbox.execute("x")
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "SANDBOX_BAD_RESPONSE")

    def test_response_without_result_is_failure(self):
        """只回 {"status": "queued"} 不算跑成功——拿不到执行痕迹就是失败。"""
        os.environ["SCILOOP_SANDBOX_URL"] = self.base
        Handler.mode = "empty"
        out = sandbox.execute("x")
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "SANDBOX_BAD_RESPONSE")

    def test_http_error_does_not_leak_token(self):
        os.environ["SCILOOP_SANDBOX_URL"] = self.base
        Handler.mode = "http500"
        out = sandbox.execute("x")
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "SANDBOX_HTTP_ERROR")
        self.assertNotIn(SECRET, json.dumps(out))

    def test_loopback_blocked_without_opt_in(self):
        os.environ["SCILOOP_SANDBOX_URL"] = self.base
        os.environ.pop("SCILOOP_SANDBOX_ALLOW_LOOPBACK", None)
        out = sandbox.execute("x")
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "URL_REJECTED")

    def test_code_size_limit(self):
        os.environ["SCILOOP_SANDBOX_URL"] = self.base
        out = sandbox.execute("x" * (sandbox.MAX_CODE_CHARS + 1))
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "BAD_REQUEST")


class SandboxRouteTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "sb.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        os.environ["SCILOOP_SANDBOX_ALLOW_LOOPBACK"] = "1"

    def tearDown(self) -> None:
        self.srv.shutdown()
        for key in ("SCILOOP_SANDBOX_URL", "SCILOOP_SANDBOX_ALLOW_LOOPBACK"):
            os.environ.pop(key, None)
        self.db.close()
        self.tmp.cleanup()

    def test_status_unconfigured(self):
        os.environ.pop("SCILOOP_SANDBOX_URL", None)
        r = self.client.get("/v1/tools/sandbox/status", headers=PLAIN)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["configured"])

    def test_execute_requires_admin(self):
        os.environ["SCILOOP_SANDBOX_URL"] = self.base
        r = self.client.post("/v1/tools/sandbox/execute",
                             json={"code": "print(1)"}, headers=PLAIN)
        self.assertEqual(r.status_code, 403, r.text)

    def test_execute_ok_as_admin(self):
        os.environ["SCILOOP_SANDBOX_URL"] = self.base
        r = self.client.post("/v1/tools/sandbox/execute",
                            json={"code": "print(1)"}, headers=ADMIN)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["ok"], r.text)

    def test_empty_code_rejected_by_schema(self):
        os.environ["SCILOOP_SANDBOX_URL"] = self.base
        r = self.client.post("/v1/tools/sandbox/execute",
                            json={"code": ""}, headers=ADMIN)
        self.assertEqual(r.status_code, 422, r.text)


class ComputeCrosscheckTest(unittest.TestCase):
    """compute 配了沙箱要独立复算并对账；不一致必须暴露，不能悄悄用本地值。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()

    def setUp(self) -> None:
        Handler.mode = "compute_ok"
        os.environ["SCILOOP_SANDBOX_ALLOW_LOOPBACK"] = "1"
        os.environ["SCILOOP_SANDBOX_URL"] = self.base
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "cc.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.ctx = RunContext(run_id="run_cc", tenant_id="t-cc", goal="统计",
                              db=self.db, bus=self.bus)
        self.ctx.emit = lambda et, node, payload, key=None: self.bus.append(
            "run_cc", et, node, payload, tenant_id="t-cc", event_key=key)
        self.ctx.evidence = [
            {"title": "A", "doi": "10.1/a", "confidence": 0.8},
            {"title": "B", "confidence": 0.4},
        ]

    def tearDown(self) -> None:
        for key in ("SCILOOP_SANDBOX_URL", "SCILOOP_SANDBOX_ALLOW_LOOPBACK"):
            os.environ.pop(key, None)
        self.db.close()
        self.tmp.cleanup()

    def test_crosscheck_ok(self):
        res = compute(None, self.ctx)
        cc = res.data["sandbox_crosscheck"]
        self.assertEqual(cc["status"], "ok", cc)
        self.assertIn("沙箱复算一致", res.summary)

    def test_crosscheck_mismatch_is_exposed(self):
        Handler.mode = "compute_wrong"
        res = compute(None, self.ctx)
        cc = res.data["sandbox_crosscheck"]
        self.assertEqual(cc["status"], "mismatch", cc)
        self.assertTrue(cc["diffs"])
        self.assertIn("沙箱复算不一致", res.summary)
        self.bus.flush("run_cc")
        rows = self.db.query(
            "SELECT payload_json FROM run_events WHERE run_id=? AND type='format.issue'",
            ("run_cc",))
        self.assertTrue(any("不一致" in json.loads(r["payload_json"]).get("message", "")
                            for r in rows), rows)

    def test_not_configured_is_honest(self):
        os.environ.pop("SCILOOP_SANDBOX_URL", None)
        res = compute(None, self.ctx)
        self.assertEqual(res.data["sandbox_crosscheck"]["status"], "not_configured")
        self.assertNotIn("沙箱复算", res.summary)


if __name__ == "__main__":
    unittest.main()
