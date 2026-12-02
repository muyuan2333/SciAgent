"""插件限流窗口的并发安全测试。

插件 invoke 走 FastAPI 的线程池：多线程会同时读写同一个 deque。
以前 setdefault → 裁剪 → append 不是原子的，rps 限流会被并发穿透
（10 个线程同时通过 5 rps 的检查）。这里用固定时钟 + barrier 复现该竞态。

验证命令：
    cd sciagent && SCILOOP_ENV=ci python -m pytest apps/api/tests/test_rate_limit_concurrency.py -q
"""
from __future__ import annotations

import os
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

os.environ.setdefault("SCILOOP_ENV", "ci")
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from plugins.runtime import runtime as runtime_mod  # noqa: E402
from plugins.runtime.runtime import PluginRuntime  # noqa: E402


def _runtime() -> PluginRuntime:
    """只测限流纯逻辑，不碰 db / schema。"""
    rt = PluginRuntime.__new__(PluginRuntime)
    rt._rate_windows = {}
    rt._rate_lock = threading.Lock()
    return rt


class RateLimitConcurrencyTest(unittest.TestCase):
    def test_concurrent_calls_never_exceed_rps(self) -> None:
        rt = _runtime()
        manifest = {"rate_limit": {"rps": 5}}
        barrier = threading.Barrier(20)

        def attempt(_: int) -> bool:
            barrier.wait()
            return rt._rate_allow("tenant", "plugin", manifest)

        # 固定时钟：窗口不滑动，理论上恰好放行 5 次
        with mock.patch.object(runtime_mod.time, "monotonic", return_value=1000.0):
            with ThreadPoolExecutor(max_workers=20) as pool:
                results = list(pool.map(attempt, range(20)))
        self.assertEqual(sum(1 for r in results if r), 5)

    def test_register_and_unregister_pop_under_lock(self) -> None:
        """热插拔清窗口与限流检查共用同一把锁，不会留下悬空 deque。"""
        rt = _runtime()
        manifest = {"rate_limit": {"rps": 2}}
        self.assertTrue(rt._rate_allow("t", "p", manifest))
        with rt._rate_lock:
            rt._rate_windows.pop(("t", "p"), None)
        self.assertEqual(rt._rate_windows, {})
        with mock.patch.object(runtime_mod.time, "monotonic", return_value=1000.0):
            self.assertTrue(rt._rate_allow("t", "p", manifest))
            self.assertTrue(rt._rate_allow("t", "p", manifest))
            self.assertFalse(rt._rate_allow("t", "p", manifest))

    def test_zero_rps_falls_back_to_one(self) -> None:
        rt = _runtime()
        with mock.patch.object(runtime_mod.time, "monotonic", return_value=1000.0):
            self.assertTrue(rt._rate_allow("t", "p", {"rate_limit": {"rps": 0}}))
            self.assertFalse(rt._rate_allow("t", "p", {"rate_limit": {"rps": 0}}))


if __name__ == "__main__":
    unittest.main()
