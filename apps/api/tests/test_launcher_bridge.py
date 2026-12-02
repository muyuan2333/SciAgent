"""启动器原生桥测试：只做「选一个目录」，且任何异常都不能把界面搞崩。

为什么不提供「列目录」的 HTTP 接口：那等于把本机目录树做成可枚举的 API。
这里只返回用户在系统对话框里亲手选中的那一个路径；取消/缺依赖/异常一律返回空串，
由前端退回手填。
"""
from __future__ import annotations

import os
import sys
import types
import unittest
from pathlib import Path

os.environ.setdefault("SCILOOP_ENV", "ci")
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import launcher  # noqa: E402


class _FakeWindow:
    def __init__(self, result):
        self.result = result
        self.calls: list[dict] = []

    def create_file_dialog(self, kind, **kwargs):
        self.calls.append({"kind": kind, **kwargs})
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _fake_webview(windows, folder_dialog="FOLDER"):
    mod = types.SimpleNamespace()
    mod.FOLDER_DIALOG = folder_dialog
    mod.windows = list(windows)
    return mod


class JsBridgeTest(unittest.TestCase):
    def setUp(self):
        self._orig = sys.modules.get("webview")

    def tearDown(self):
        if self._orig is None:
            sys.modules.pop("webview", None)
        else:
            sys.modules["webview"] = self._orig

    def _install(self, mod) -> None:
        sys.modules["webview"] = mod  # type: ignore[assignment]

    def test_returns_picked_folder(self):
        win = _FakeWindow(("D:\\lab\\perovskite",))
        self._install(_fake_webview([win]))
        out = launcher.JsBridge().choose_folder()
        self.assertEqual(out, "D:\\lab\\perovskite")
        self.assertEqual(len(win.calls), 1)

    def test_cancel_returns_empty(self):
        self._install(_fake_webview([_FakeWindow(None)]))
        self.assertEqual(launcher.JsBridge().choose_folder(), "")

    def test_no_window_returns_empty(self):
        """headless / 桥还没建好时不能抛，返回空串让前端退回手填。"""
        self._install(_fake_webview([]))
        self.assertEqual(launcher.JsBridge().choose_folder(), "")

    def test_dialog_exception_returns_empty(self):
        self._install(_fake_webview([_FakeWindow(RuntimeError("boom"))]))
        self.assertEqual(launcher.JsBridge().choose_folder(), "")

    def test_webview_missing_returns_empty(self):
        sys.modules["webview"] = None  # type: ignore[assignment]
        self.assertEqual(launcher.JsBridge().choose_folder(), "")

    def test_old_pywebview_without_directory_kwarg(self):
        """老版本不认 directory= 时，要退一步再试，而不是直接失败。"""

        class OldWindow:
            def __init__(self):
                self.n = 0

            def create_file_dialog(self, kind, **kwargs):
                self.n += 1
                if kwargs:
                    raise TypeError("unexpected keyword")
                return ("D:\\fallback",)

        win = OldWindow()
        self._install(_fake_webview([win]))
        self.assertEqual(launcher.JsBridge().choose_folder("D:\\lab"), "D:\\fallback")
        self.assertEqual(win.n, 2)

    def test_initial_dir_is_passed(self):
        win = _FakeWindow(("D:\\x",))
        self._install(_fake_webview([win]))
        launcher.JsBridge().choose_folder("D:\\lab")
        self.assertEqual(win.calls[0].get("directory"), "D:\\lab")


if __name__ == "__main__":
    unittest.main()
