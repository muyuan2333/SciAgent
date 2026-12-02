"""模型配置来源一致性测试。

真实事故：`base_url` 取自 .env（书生），`api_key` 取自本地设置文件（另一家），
拿 A 家的钥匙开 B 家的门 → `401 invalid_api_key`，看起来像「密钥失效」。
修复要求：三项要么整组来自配置文件，要么整组来自环境变量，绝不混搭。
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from apps.api.services.llm import _friendly_http_error, load_settings, public_view

CFG_ENV = {
    "SCILOOP_LLM_BASE_URL": "https://env.example.com/v1",
    "SCILOOP_LLM_MODEL": "env-model",
    "SHUSHENG_API_KEY": "env-key-123456",
    "SCILOOP_LLM_API_KEY": "",
}


class SettingsSourceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in CFG_ENV])
        self.cfg = Path(self.tmp.name) / "config.json"
        os.environ["SCILOOP_DATA_DIR"] = self.tmp.name
        os.environ["SCILOOP_CONFIG_FILE"] = str(self.cfg)

    def tearDown(self):
        os.environ.pop("SCILOOP_DATA_DIR", None)
        os.environ.pop("SCILOOP_CONFIG_FILE", None)

    def _write_cfg(self, llm: dict) -> None:
        self.cfg.write_text(json.dumps({"llm": llm}), encoding="utf-8")

    def _env(self, **over):
        env = dict(CFG_ENV)
        env.update(over)
        return mock.patch.dict(os.environ, env, clear=False)

    def test_complete_config_wins_entirely(self):
        self._write_cfg({"base_url": "https://cfg.example.com/v1",
                         "model": "cfg-model", "api_key": "cfg-key"})
        with self._env():
            s = load_settings()
        self.assertEqual(s["_source"], "config")
        # 关键：不能出现 base_url 来自 env、key 来自 config 的混搭
        self.assertEqual(s["llm"]["base_url"], "https://cfg.example.com/v1")
        self.assertEqual(s["llm"]["model"], "cfg-model")
        self.assertEqual(s["llm"]["api_key"], "cfg-key")

    def test_partial_config_falls_back_to_env_as_a_group(self):
        # 配置里只有 key（正是事故现场），env 是完整的一套 → 整组用 env
        self._write_cfg({"base_url": "https://cfg.example.com/v1", "api_key": "stale-key"})
        with self._env():
            s = load_settings()
        self.assertEqual(s["_source"], "env")
        self.assertEqual(s["llm"]["base_url"], "https://env.example.com/v1")
        self.assertEqual(s["llm"]["model"], "env-model")
        self.assertEqual(s["llm"]["api_key"], "env-key-123456")

    def test_no_config_no_env(self):
        with self._env(SCILOOP_LLM_BASE_URL="", SCILOOP_LLM_MODEL="", SHUSHENG_API_KEY=""):
            s = load_settings()
        self.assertFalse(s["llm"]["api_key"])
        self.assertEqual(public_view(s)["llm"]["source"], "none")

    def test_public_view_exposes_source_and_masks_key(self):
        self._write_cfg({"base_url": "https://cfg.example.com/v1",
                         "model": "cfg-model", "api_key": "sk-abcdefgh1234"})
        with self._env():
            view = public_view()
        self.assertEqual(view["llm"]["source"], "config")
        self.assertEqual(view["llm"]["source_label"], "本地设置")
        self.assertEqual(view["llm"]["api_key"], "")
        self.assertIn("*", view["llm"]["api_key_masked"])
        self.assertNotIn("abcdefgh", view["llm"]["api_key_masked"])

    def test_save_settings_does_not_persist_internal_marker(self):
        from apps.api.services.llm import save_settings
        with self._env():
            save_settings({"llm": {"base_url": "https://x/v1", "model": "m",
                                  "api_key": "k"}})
        raw = json.loads(self.cfg.read_text(encoding="utf-8"))
        self.assertNotIn("_source", raw)


class FriendlyErrorTest(unittest.TestCase):
    def test_401_invalid_key_is_actionable(self):
        msg = _friendly_http_error(401, '{"code":"invalid_api_key"}',
                                   mock.Mock(base_url="https://x.example.com/v1"))
        self.assertIn("API Key 无效", msg)
        self.assertIn("同一家服务", msg)
        self.assertIn("x.example.com", msg)
        self.assertIn("HTTP 401", msg)          # 原始信息保留，便于排查

    def test_404_hints_base_url(self):
        msg = _friendly_http_error(404, "not found", mock.Mock(base_url="https://x/v1"))
        self.assertIn("/v1", msg)

    def test_unknown_code_keeps_raw(self):
        msg = _friendly_http_error(500, "boom", None)
        self.assertIn("500", msg)
        self.assertIn("boom", msg)


if __name__ == "__main__":
    unittest.main()
