"""测试全局隔离：把产物目录、数据目录钉在临时目录里。

不这么做的后果是实测到的：`apps/api/tests` 跑久了，用户
`%LOCALAPPDATA%/SciAgent/artifacts` 下堆了 **921 个** run 目录——
全是测试产物，和真实使用混在一起，既污染也不安全（测试会读到别人留下的文件）。

这里在收集阶段就把 `SCILOOP_DATA_DIR` 强制指向临时目录（不是 setdefault：
要盖掉外部环境可能已有的值），进程退出时清掉。
"""
from __future__ import annotations

import atexit
import os
import shutil
import tempfile

_TMP_DATA = tempfile.mkdtemp(prefix="sciloop-tests-")

# 强制覆盖：外部若已设 SCILOOP_DATA_DIR（比如开发时指向真实目录），
# 测试也绝不能往里写。
os.environ["SCILOOP_DATA_DIR"] = _TMP_DATA
os.environ.setdefault("SCILOOP_ENV", "ci")


@atexit.register
def _cleanup() -> None:
    shutil.rmtree(_TMP_DATA, ignore_errors=True)
