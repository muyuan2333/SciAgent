"""长任务 runner：真正干活的那部分，与 ``LongRunWorker`` 的线程/状态管理分离。

约定（别改，改了 worker 那边会误判）：

* 正常结束 → 返回 ``dict``，worker 记为 ``succeeded``
* 主动取消 → ``{"cancelled": True}`` → ``cancelled``
* 超时     → ``{"timeout": True, "hours": N}`` → ``failed``
* 出错     → ``{"error": "..."}`` → ``failed``

目前只注册了一个 runner：``run_tracker``——盯住一个已经存在的 run 跑到终态。
它适合「开着不管 8 小时」的场景：心跳、进度、可取消，且进度来自真实 run 状态，
不是按时钟硬算出来的假百分比。

要接真正的新长任务（比如迭代优化、参数扫描），在这里加一个 runner 并注册进
``RUNNERS``，worker 与路由都不用改。
"""
from __future__ import annotations

import time
from typing import Any, Callable

from . import __name__ as _pkg  # noqa: F401  （保持与包同层，便于将来拆分）

#: run.status 的终态
_TERMINAL = frozenset({"done", "completed", "failed", "cancelled", "canceled", "rejected"})

#: 阶段 → 进度估计（只用于进度条，不参与业务判断）
_STAGE_PROGRESS: dict[str, float] = {
    "intake": 0.05, "plan": 0.15, "search": 0.35, "read": 0.55,
    "verify": 0.70, "compute": 0.75, "memory": 0.80,
    "write": 0.88, "cite": 0.92, "review": 0.96, "done": 1.0,
}


def track_run(db: Any, run_id: str, *, max_hours: float | None = None,
              poll_seconds: float = 2.0) -> Callable[..., dict]:
    """返回一个 runner：跟踪 ``run_id`` 到终态，期间上报真实进度。"""

    def runner(tenant_id: str, is_cancelled: Callable[[], bool],
               report: Callable[..., None]) -> dict:
        from ..config import settings

        hours = float(max_hours if max_hours is not None else (settings.longrun_hours or 8))
        deadline = time.time() + hours * 3600
        last_stage = ""
        while True:
            if is_cancelled():
                return {"cancelled": True, "run_id": run_id}
            if time.time() > deadline:
                return {"timeout": True, "hours": hours, "run_id": run_id}

            try:
                rows = db.query(
                    "SELECT status, stage FROM runs WHERE run_uid=? AND tenant_id=?",
                    (run_id, tenant_id))
            except Exception as exc:
                return {"error": f"读取 run 失败：{type(exc).__name__}"}
            if not rows:
                return {"error": f"run 不存在：{run_id}"}

            status = str(rows[0]["status"] or "")
            stage = str(rows[0]["stage"] or "")
            progress = _STAGE_PROGRESS.get(stage, 0.1)
            # 轨道推进时上报一次，避免每 2 秒刷一条重复进度
            if stage != last_stage or status in _TERMINAL:
                report(progress, stage=stage, message=f"run {status or 'running'}")
                last_stage = stage

            if status in _TERMINAL:
                return {"run_id": run_id, "status": status, "hours_elapsed":
                        round((time.time() - (deadline - hours * 3600)) / 3600, 2)}
            time.sleep(max(0.2, poll_seconds))

    return runner


#: kind → 构造器。新增长任务类型只在这里加一行。
RUNNERS: dict[str, Callable[..., Callable[..., dict]]] = {
    "run_tracker": track_run,
}


def build_runner(kind: str, db: Any, params: dict) -> Callable[..., dict]:
    """按 kind 造 runner；未注册的 kind 抛 ValueError（不假装能跑）。"""
    factory = RUNNERS.get(str(kind or "").strip())
    if factory is None:
        raise ValueError(f"未注册的长任务类型：{kind}；可选 {sorted(RUNNERS)}")
    run_id = str(params.get("run_id") or "").strip()
    if not run_id:
        raise ValueError("run_tracker 需要 params.run_id")
    kwargs: dict[str, Any] = {}
    if params.get("max_hours") is not None:
        kwargs["max_hours"] = float(params["max_hours"])
    if params.get("poll_seconds") is not None:
        kwargs["poll_seconds"] = float(params["poll_seconds"])
    return factory(db, run_id, **kwargs)


__all__ = ["track_run", "build_runner", "RUNNERS"]
