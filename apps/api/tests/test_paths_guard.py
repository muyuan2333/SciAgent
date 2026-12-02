"""路径围栏测试：工作空间绑定根目录后，越界读写必须被平台拒绝。

为什么要平台自己校验：MCP 文件系统插件的「允许目录」只是那个 server 的约定，
用户随时可以再接一个能写别处的插件。真正的保证在 `PluginRuntime.invoke` 这道统一入口。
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

from plugins.paths import (guard, is_inside, looks_like_path,  # noqa: E402
                           normalize_root, resolve)


class LookLikePathTest(unittest.TestCase):
    def test_absolute_and_relative(self):
        self.assertTrue(looks_like_path("/tmp/a.txt"))
        self.assertTrue(looks_like_path("D:\\data\\a.csv"))
        self.assertTrue(looks_like_path("~/.sciagent"))
        self.assertTrue(looks_like_path("./notes.md"))
        self.assertTrue(looks_like_path("sub/dir/file"))

    def test_urls_are_not_local_paths(self):
        """带 scheme 的是出网，归出网白名单管，不该被路径围栏拦。"""
        for url in ("https://example.org/a.pdf", "file:///x", "s3://bucket/k",
                    "ftp://h/p"):
            self.assertFalse(looks_like_path(url), url)

    def test_plain_text_is_not_path(self):
        self.assertFalse(looks_like_path("hello"))
        self.assertFalse(looks_like_path(""))
        self.assertFalse(looks_like_path(123))
        self.assertFalse(looks_like_path(None))


class GuardTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = os.path.realpath(self.tmp.name)
        self.inside = os.path.join(self.root, "paper.md")
        Path(self.inside).write_text("x", encoding="utf-8")
        self.outside = os.path.join(os.path.dirname(self.root), "secret.txt")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_empty_root_means_no_restriction(self):
        self.assertEqual(normalize_root(""), "")
        self.assertTrue(guard("", {"path": self.outside})["ok"])
        self.assertTrue(guard(None, {"path": "/etc/passwd"})["ok"])

    def test_inside_allowed(self):
        self.assertTrue(guard(self.root, {"path": self.inside})["ok"])

    def test_relative_resolved_under_root(self):
        self.assertTrue(guard(self.root, {"path": "paper.md"})["ok"])

    def test_parent_escape_rejected(self):
        """`..` 逃逸要被 realpath 折叠后暴露出来，而不是按字符串前缀放过。"""
        verdict = guard(self.root, {"path": "../secret.txt"})
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["key"], "path")
        self.assertIn("越界", verdict["reason"])

    def test_absolute_outside_rejected(self):
        self.assertFalse(guard(self.root, {"path": self.outside})["ok"])

    def test_nested_and_list_params(self):
        params = {"files": [self.inside, self.outside]}
        verdict = guard(self.root, params)
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["key"], "files")

    def test_nested_dict_path_key(self):
        params = {"opts": {"output_path": self.outside}}
        self.assertFalse(guard(self.root, params)["ok"])

    def test_url_param_not_blocked(self):
        self.assertTrue(guard(self.root, {"path": "https://example.org/a"})["ok"])

    def test_non_path_key_ignored(self):
        """非路径键里的字符串不该被误判（否则「content 里带个斜杠」就报错）。"""
        self.assertTrue(guard(self.root, {"content": "a/b/c"})["ok"])

    def test_sibling_prefix_not_confused(self):
        """`/data2` 不该被当作 `/data` 的子目录（字符串前缀判断就会错）。"""
        sibling = self.root + "_other"
        os.makedirs(sibling, exist_ok=True)
        try:
            self.assertFalse(is_inside(self.root, sibling))
        finally:
            os.rmdir(sibling)

    def test_resolve_expands_user_and_relative(self):
        self.assertEqual(resolve(self.root, "paper.md"),
                         os.path.realpath(self.inside))


if __name__ == "__main__":
    unittest.main()
