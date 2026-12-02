"""MCP 一键接入 / 粘贴导入测试。

- 模板参数解析与占位符填充（不起进程）；
- `mcpServers` 配置的三种写法都能解析；
- 导入用仓库内 stdio fixture，不依赖网络。
"""
from __future__ import annotations

import json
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
from plugins.mcp_presets import (PRESET_BY_ID, PRESETS, default_plugin_id,  # noqa: E402
                                 parse_mcp_config, resolve_preset)

FIXTURE = str(Path(__file__).with_name("mcp_fixture_server.py"))
ADMIN = {"Authorization": f"Bearer {issue_token('t-pre', 'u', ['user', 'admin'])}"}
PLAIN = {"Authorization": f"Bearer {issue_token('t-pre', 'u2', ['user'])}"}


class ResolvePresetTest(unittest.TestCase):
    def test_filesystem_fills_dir(self):
        preset = PRESET_BY_ID["filesystem"]
        entry = resolve_preset(preset, {"dir": r"D:\work\data"})
        self.assertEqual(entry["command"], "npx")
        self.assertIn(r"D:\work\data", entry["args"])
        self.assertFalse(any("{" in a for a in entry["args"]))

    def test_missing_required_raises(self):
        with self.assertRaises(ValueError) as ctx:
            resolve_preset(PRESET_BY_ID["filesystem"], {})
        self.assertIn("目录", str(ctx.exception))

    def test_no_param_preset(self):
        entry = resolve_preset(PRESET_BY_ID["everything"], {})
        self.assertEqual(entry["command"], "npx")
        self.assertTrue(entry["args"])

    def test_optional_env_only_when_filled(self):
        preset = PRESET_BY_ID["memory"]
        self.assertNotIn("env", resolve_preset(preset, {}))
        entry = resolve_preset(preset, {"memory_file": r"D:\m.json"})
        self.assertEqual(entry["env"]["MEMORY_FILE_PATH"], r"D:\m.json")

    def test_all_presets_are_resolvable(self):
        for p in PRESETS:
            values = {prm["name"]: "x" for prm in p.get("params") or []}
            entry = resolve_preset(p, values)
            self.assertIn("command", entry, p["id"])
            self.assertFalse(any("{" in a for a in entry["args"]), p["id"])


class ParseConfigTest(unittest.TestCase):
    def test_mcp_servers_shape(self):
        cfg = {"mcpServers": {
            "fs": {"command": "npx", "args": ["-y", "pkg", "D:/w"]},
            "web": {"url": "https://x/mcp", "headers": {"X-Token": "1"}},
        }}
        out = parse_mcp_config(cfg)
        names = [s["name"] for s in out]
        self.assertEqual(names, ["fs", "web"])
        self.assertEqual(out[0]["entry"]["args"], ["-y", "pkg", "D:/w"])
        self.assertEqual(out[1]["entry"]["headers"]["X-Token"], "1")

    def test_plain_map_and_single_object(self):
        self.assertEqual(len(parse_mcp_config({"a": {"command": "node"}})), 1)
        self.assertEqual(len(parse_mcp_config({"command": "node", "args": ["x"]})), 1)

    def test_string_json(self):
        out = parse_mcp_config('{"mcpServers": {"a": {"command": "node"}}}')
        self.assertEqual(out[0]["name"], "a")

    def test_bad_json(self):
        with self.assertRaises(ValueError):
            parse_mcp_config("{not json")

    def test_empty_or_useless(self):
        with self.assertRaises(ValueError):
            parse_mcp_config({})
        with self.assertRaises(ValueError):
            parse_mcp_config({"mcpServers": {"a": {"foo": 1}}})

    def test_args_as_string(self):
        out = parse_mcp_config({"a": {"command": "node", "args": "-v"}})
        self.assertEqual(out[0]["entry"]["args"], ["-v"])

    def test_plugin_id_slug(self):
        self.assertEqual(default_plugin_id("Local FS!"), "mcp.local-fs")

    def test_chinese_names_do_not_collide(self):
        """纯中文名不能被清成同一个 mcp.server，否则装第二个模板就覆盖第一个。"""
        a = default_plugin_id("协议自测台")
        b = default_plugin_id("记忆库")
        self.assertTrue(a.startswith("mcp.server-"))
        self.assertNotEqual(a, b)
        self.assertEqual(a, default_plugin_id("协议自测台"))   # 稳定


class PresetApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "pre.sqlite3"))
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

    def test_list_presets(self):
        r = self.client.get("/v1/plugins/mcp/presets", headers=ADMIN)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(len(body["presets"]), len(PRESETS))
        self.assertIn("home", body["env_dirs"])

    def test_install_requires_admin(self):
        r = self.client.post("/v1/plugins/mcp/install",
                             json={"preset_id": "everything"}, headers=PLAIN)
        self.assertEqual(r.status_code, 403)

    def test_install_unknown_preset(self):
        r = self.client.post("/v1/plugins/mcp/install",
                             json={"preset_id": "nope"}, headers=ADMIN)
        self.assertEqual(r.status_code, 404)

    def test_install_missing_param(self):
        r = self.client.post("/v1/plugins/mcp/install",
                             json={"preset_id": "filesystem", "params": {}},
                             headers=ADMIN)
        self.assertEqual(r.status_code, 400)
        self.assertIn("目录", r.text)


class ImportApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "imp.sqlite3"))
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

    def _config(self, extra: dict | None = None) -> str:
        servers = {"fixture": {"command": sys.executable, "args": [FIXTURE]}}
        servers.update(extra or {})
        return json.dumps({"mcpServers": servers})

    def test_import_registers_and_invokes(self):
        r = self.client.post("/v1/plugins/mcp/import",
                             json={"config": self._config()}, headers=ADMIN)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["registered"], 1)
        self.assertTrue(body["results"][0]["ok"])

        pid = body["results"][0]["plugin_id"]
        call = self.client.post(f"/v1/plugins/{pid}/invoke",
                                json={"tool": "add", "params": {"a": 2, "b": 3}},
                                headers=ADMIN)
        self.assertEqual(call.json().get("text"), "5.0")

    def test_import_partial_failure(self):
        cfg = self._config({"bad": {"command": "powershell", "args": []}})
        body = self.client.post("/v1/plugins/mcp/import",
                                json={"config": cfg}, headers=ADMIN).json()
        self.assertEqual(body["total"], 2)
        self.assertEqual(body["registered"], 1)
        failed = [r for r in body["results"] if not r["ok"]]
        self.assertEqual(failed[0]["name"], "bad")
        self.assertIn("不允许启动", failed[0]["error"])

    def test_import_bad_json(self):
        r = self.client.post("/v1/plugins/mcp/import",
                             json={"config": "{oops"}, headers=ADMIN)
        self.assertEqual(r.status_code, 400)

    def test_import_requires_admin(self):
        r = self.client.post("/v1/plugins/mcp/import",
                             json={"config": self._config()}, headers=PLAIN)
        self.assertEqual(r.status_code, 403)


if __name__ == "__main__":
    unittest.main()
