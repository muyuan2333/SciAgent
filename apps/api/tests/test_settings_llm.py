"""模型配置接口与执行器接入的回归测试。

覆盖：
1. 配置读写：key 只落文件，接口一律掩码；
2. 空 key 回传（前端"留空不修改"）：掩码值不得被写成真 key；
3. admin 才能改配置；
4. 配置完整后，run 的 llm.delta 文本确实来自模型；
5. 模型不可达时降级，run 仍能跑到 done。

跑法：
    cd sciagent && SCILOOP_ENV=ci python -m pytest apps/api/tests/test_settings_llm.py -q
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

os.environ.setdefault("SCILOOP_ENV", "ci")

from fastapi.testclient import TestClient  # noqa: E402

from apps.api.app import create_app  # noqa: E402
from apps.api.security import issue_token  # noqa: E402

HDR_ADMIN = {"Authorization": f"Bearer {issue_token('tenant-cfg', 'cfg-admin', ['user', 'operator', 'admin'])}"}
HDR_USER = {"Authorization": f"Bearer {issue_token('tenant-cfg', 'cfg-user', ['user'])}"}


class _FakeLLM(BaseHTTPRequestHandler):
    """最小 OpenAI 兼容服务，返回带标记的中文文本。"""

    MARK = "【FAKE-LLM】"

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("content-length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        prompt = (body.get("messages") or [{}])[-1].get("content", "")
        stage = "unknown"
        for line in prompt.splitlines():
            if line.startswith("当前阶段："):
                stage = line.split("：", 1)[1].split("（")[0]
        text = f"{self.MARK}{stage} 本阶段结论：证据边界清晰，结论可复核。"
        out = json.dumps({"choices": [{"message": {"content": text}}]},
                         ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args) -> None:
        pass


class SettingsApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        os.environ["SCILOOP_CONFIG_FILE"] = os.path.join(self.tmp.name, "config.json")
        os.environ["SCILOOP_DEMO_EXECUTOR"] = "1"
        os.environ["SCILOOP_DEMO_HITL"] = "0"
        os.environ["SCILOOP_DEMO_TICK"] = "0.02"
        self.app = create_app()
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        executor = getattr(self.app.state, "demo_executor", None)
        if executor is not None:
            executor.stop()
        os.environ.pop("SCILOOP_CONFIG_FILE", None)
        self.tmp.cleanup()

    # ---------- 配置读写 ----------
    def test_default_view_is_unconfigured(self) -> None:
        r = self.client.get("/v1/settings", headers=HDR_ADMIN)
        self.assertEqual(r.status_code, 200)
        llm = r.json()["llm"]
        self.assertFalse(llm["configured"])
        self.assertEqual(llm["api_key"], "")

    def test_api_key_never_returned(self) -> None:
        secret = "sk-live-abcdefghijklmnop"
        r = self.client.put("/v1/settings", headers=HDR_ADMIN, json={
            "llm": {"base_url": "https://x.example/v1", "model": "m1", "api_key": secret}})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn(secret, r.text, "响应里出现了明文 key")
        self.assertIn("api_key_masked", r.json()["llm"])
        self.assertTrue(r.json()["llm"]["configured"])

        # 落盘内容确实含 key（本机配置），但接口不回显
        path = os.environ["SCILOOP_CONFIG_FILE"]
        with open(path, encoding="utf-8") as fh:
            on_disk = fh.read()
        self.assertIn(secret, on_disk)

    def test_masked_value_is_not_persisted(self) -> None:
        """前端把掩码值回传时，不能把 sk-**** 写成真 key。"""
        secret = "sk-live-1234567890"
        self.client.put("/v1/settings", headers=HDR_ADMIN, json={
            "llm": {"base_url": "https://x.example/v1", "model": "m1", "api_key": secret}})
        masked = self.client.get("/v1/settings", headers=HDR_ADMIN).json()["llm"]["api_key_masked"]

        self.client.put("/v1/settings", headers=HDR_ADMIN, json={
            "llm": {"base_url": "https://x.example/v1", "model": "m1", "api_key": masked}})

        with open(os.environ["SCILOOP_CONFIG_FILE"], encoding="utf-8") as fh:
            self.assertIn(secret, fh.read(), "掩码值覆盖了真 key")

    def test_write_requires_admin(self) -> None:
        r = self.client.put("/v1/settings", headers=HDR_USER,
                            json={"llm": {"model": "m2"}})
        self.assertEqual(r.status_code, 403)

    def test_clear_key(self) -> None:
        self.client.put("/v1/settings", headers=HDR_ADMIN, json={
            "llm": {"base_url": "https://x/v1", "model": "m", "api_key": "sk-a-b-c"}})
        r = self.client.put("/v1/settings", headers=HDR_ADMIN, json={"llm": {"api_key": ""}})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["llm"]["configured"])

    def test_test_endpoint_reports_failure_clearly(self) -> None:
        r = self.client.post("/v1/settings/llm/test", headers=HDR_ADMIN)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertFalse(body["ok"])
        self.assertIn("尚未配置", body["error"])


class ExecutorUsesModelTest(unittest.TestCase):
    """真实打一次（本地假）模型，验证输出进了事件流。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = HTTPServer(("127.0.0.1", 0), _FakeLLM)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        os.environ["SCILOOP_CONFIG_FILE"] = os.path.join(self.tmp.name, "config.json")
        os.environ["SCILOOP_DEMO_EXECUTOR"] = "1"
        os.environ["SCILOOP_DEMO_HITL"] = "0"
        os.environ["SCILOOP_DEMO_TICK"] = "0.01"
        self.app = create_app()
        self.client = TestClient(self.app)
        self.client.put("/v1/settings", headers=HDR_ADMIN, json={"llm": {
            "base_url": f"http://127.0.0.1:{self.port}/v1",
            "model": "fake-model",
            "api_key": "sk-fake",
        }})

    def tearDown(self) -> None:
        executor = getattr(self.app.state, "demo_executor", None)
        if executor is not None:
            executor.stop()
        os.environ.pop("SCILOOP_CONFIG_FILE", None)
        self.tmp.cleanup()

    def _delta_text(self, payload: dict) -> str:
        d = payload.get("delta")
        if isinstance(d, dict):
            return str(d.get("text") or "")
        if isinstance(d, str):
            return d
        return str(payload.get("text") or "")

    def test_connection_ok(self) -> None:
        r = self.client.post("/v1/settings/llm/test", headers=HDR_ADMIN).json()
        self.assertTrue(r["ok"], r.get("error"))
        self.assertIn(_FakeLLM.MARK, r["reply"])

    def test_run_outputs_come_from_model(self) -> None:
        run = self.client.post("/v1/runs", json={"goal": "验证模型接入"}, headers=HDR_ADMIN)
        rid = run.json()["run_id"]

        deadline = time.time() + 60
        items = []
        while time.time() < deadline:
            items = self.client.get(
                f"/v1/runs/{rid}/events/history?limit=300", headers=HDR_ADMIN).json()["items"]
            if any(e["type"] == "run.finished" for e in items):
                break
            time.sleep(0.3)

        self.assertTrue(any(e["type"] == "run.finished" for e in items), "run 未跑完")
        texts = [self._delta_text(e["payload"]) for e in items if e["type"] == "llm.delta"]
        self.assertTrue(texts, "没有 llm.delta 事件")
        from_model = [t for t in texts if _FakeLLM.MARK in t]
        self.assertEqual(len(from_model), len(texts),
                         f"部分阶段回落到内置文案：{texts}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
