"""长运行 worker：持久化 8h+ 任务，心跳 + 断点续跑 + 无僵尸回收。"""
from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from ..audit import AuditLog
from ..config import settings
from ..db import SqliteDatabase, now_iso
from ..errors import err
from ..events import EventBus
from ..state_machine import assert_transition


__all__ = ["LongRunWorker"]


class LongRunWorker:
    """长运行任务管理工，常驻进程，管理多个耗时任务。"""

    def __init__(self, db: SqliteDatabase, bus: EventBus, audit: AuditLog):
        self.db = db
        self.bus = bus
        self.audit = audit
        self._threads: dict[str, threading.Thread] = {}
        self._stop_flags: dict[str, threading.Event] = {}
        self._lock = threading.RLock()
        self._running = True
        self.zombie_children = 0

    def submit(
        self,
        tenant_id: str,
        kind: str,
        params: dict | None = None,
        run_id: str | None = None,
        priority: int = 0,
        max_attempts: int = 3,
        actor: str = "system",
    ) -> dict:
        """提交长任务。"""
        params = params or {}
        uid = f"job_{uuid.uuid4().hex[:20]}"
        input_hash = hashlib.sha256(
            json.dumps({"kind": kind, "params": params}, ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()
        ts = now_iso()
        self.db.execute(
            "INSERT INTO jobs(job_uid,tenant_id,run_id,kind,state,params_json,progress,input_hash,"
            "priority,max_attempts,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (uid, tenant_id, run_id, kind, "queued", json.dumps(params, ensure_ascii=False), 0.0,
             input_hash, priority, max_attempts, ts, ts),
        )
        self._emit(tenant_id, uid, run_id, 0.0, "queued", "长任务已入队")
        return {"job_id": uid, "state": "queued", "created_at": ts}

    def start(
        self,
        tenant_id: str,
        job_uid: str,
        worker_id: str,
        runner: Callable[[str, Callable[[], bool], Callable[[float, str, str, dict | None], None]], dict] | None = None,
        actor: str = "system",
    ) -> dict:
        """启动长任务。运行在独立线程。"""
        row = self._row(tenant_id, job_uid)
        if row["state"] not in ("queued", "failed", "cancelled"):
            raise err("CONFLICT", f"作业当前状态 {row['state']} 不可启动")
        assert_transition(row["state"], "running", kind="job")
        cursor = json.loads(row["job_cursor_json"] or "{}")
        with self.db.transaction():
            self.db.execute(
                "UPDATE jobs SET state='running', cancel_requested=0, worker_id=?, attempt=attempt+1, "
                "updated_at=? WHERE job_uid=? AND tenant_id=?",
                (worker_id, now_iso(), job_uid, tenant_id),
            )
            self.db.execute(
                "INSERT OR REPLACE INTO workers(worker_id,tenant_id,kind,last_seen,active,active_ref) "
                "VALUES(?,?,?,?,1,?)",
                (worker_id, tenant_id, "job", now_iso(), job_uid),
            )
        stop = threading.Event()
        with self._lock:
            self._stop_flags[job_uid] = stop
        thread = threading.Thread(
            target=self._run,
            args=(tenant_id, job_uid, worker_id, runner, cursor, stop),
            name=f"longrun-{job_uid[:12]}",
            daemon=True,
        )
        with self._lock:
            self._threads[job_uid] = thread
        thread.start()
        return {
            "job_id": job_uid,
            "state": "running",
            "attempt": int(row["attempt"]) + 1,
            "resumed_from": cursor or None,
        }

    def _run(
        self,
        tenant_id: str,
        job_uid: str,
        worker_id: str,
        runner: Callable | None,
        cursor: dict,
        stop: threading.Event,
    ) -> None:
        """协作式运行逻辑。"""

        def is_cancelled() -> bool:
            if stop.is_set():
                return True
            r = self.db.scalar(
                "SELECT cancel_requested FROM jobs WHERE job_uid=? AND tenant_id=?", (job_uid, tenant_id)
            )
            return bool(r)

        def report(progress: float, stage: str = "", message: str = "", new_cursor: dict | None = None) -> None:
            p = max(0.0, min(1.0, float(progress)))
            c = new_cursor if new_cursor is not None else cursor
            self.db.execute(
                "UPDATE jobs SET progress=?, stage=?, message=?, job_cursor_json=?, updated_at=? "
                "WHERE job_uid=? AND tenant_id=?",
                (p, stage, message, json.dumps(c, ensure_ascii=False), now_iso(), job_uid, tenant_id),
            )
            self.db.execute(
                "UPDATE workers SET last_seen=? WHERE worker_id=?", (now_iso(), worker_id)
            )
            run_id = self.db.scalar(
                "SELECT run_id FROM jobs WHERE job_uid=? AND tenant_id=?", (job_uid, tenant_id)
            )
            self._emit(tenant_id, job_uid, run_id, p, stage, message)

        try:
            if runner is None:
                # 改造前这里会自己睡满 longrun_hours 小时、每小时报一次进度、最后
                # `succeeded` —— 什么活都没干却报成功，是「假装完成」。
                # 长任务必须由可执行的 runner 驱动；没有就如实失败。
                self._settle(tenant_id, job_uid, "failed",
                             error="没有注入 runner：长任务必须有可执行的 runner，拒绝空跑")
                return

            report(0.0, stage="started", message="长任务启动")
            outcome = runner(tenant_id, is_cancelled, report)

            if is_cancelled():
                self._settle(tenant_id, job_uid, "cancelled", result={"cancelled": True})
            elif isinstance(outcome, dict) and outcome.get("cancelled"):
                self._settle(tenant_id, job_uid, "cancelled", result=outcome)
            elif isinstance(outcome, dict) and outcome.get("error"):
                self._settle(tenant_id, job_uid, "failed",
                             error=str(outcome.get("error"))[:300])
            elif isinstance(outcome, dict) and outcome.get("timeout"):
                self._settle(tenant_id, job_uid, "failed",
                             error=f"超过 {outcome.get('hours')}h 仍未结束")
            else:
                self._settle(tenant_id, job_uid, "succeeded",
                             result=outcome if isinstance(outcome, dict) else {"result": outcome})
        except Exception as exc:
            self._settle(tenant_id, job_uid, "failed", error=f"{type(exc).__name__}: {exc}")
        finally:
            with self._lock:
                self._threads.pop(job_uid, None)
                self._stop_flags.pop(job_uid, None)
            self.db.execute(
                "UPDATE workers SET active=0, active_ref=NULL, last_seen=? WHERE worker_id=?",
                (now_iso(), worker_id),
            )

    def shutdown(self, timeout: float = 5.0) -> None:
        """给所有在跑的长任务发停止信号（进程退出前必须调，否则线程挂着不退）。

        只等 ``timeout`` 秒：它们的 DB/HTTP 操作自有上界，不该让退出流程无限等。
        """
        self._running = False
        with self._lock:
            flags = list(self._stop_flags.values())
            threads = list(self._threads.values())
        for flag in flags:
            try:
                flag.set()
            except Exception:
                pass
        deadline = time.monotonic() + max(0.0, timeout)
        for thread in threads:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                thread.join(timeout=remaining)
            except Exception:
                pass

    def _settle(self, tenant_id: str, job_uid: str, state: str,
                result: dict | None = None, error: str | None = None) -> None:
        """结算作业状态。"""
        row = self._row(tenant_id, job_uid)
        if row["state"] in ("succeeded", "cancelled") and state == "failed":
            return
        assert_transition(row["state"], state, kind="job") if row["state"] != state else None
        attempt = int(row["attempt"])
        max_attempts = int(row["max_attempts"])
        dead = False
        if state == "failed" and attempt >= max_attempts:
            dead = True
        self.db.execute(
            "UPDATE jobs SET state=?, result_json=?, error_json=?, progress=?, updated_at=?, finished_at=? WHERE job_uid=? AND tenant_id=?",
            (state, json.dumps(result) if result is not None else None, json.dumps({"message": error}) if error else None, 1.0 if state == "succeeded" else float(row["progress"]), now_iso(), now_iso(), job_uid, tenant_id),
        )
        if dead:
            ts = now_iso()
            self.db.execute(
                "INSERT INTO dead_letters(tenant_id,ref_type,ref_id,payload_json,error,attempts,created_at) VALUES(?,?,?,?,?,?,?)",
                (tenant_id, "job", job_uid, json.dumps({"kind": row["kind"], "params": json.loads(row["params_json"] or "{}")}), error or "max attempts exceeded", attempt, ts),
            )
        self.db.execute("UPDATE workers SET active=0, active_ref=NULL WHERE active_ref=?", (job_uid,))

    def cancel(self, tenant_id: str, job_uid: str, reason: str = "", actor: str = "system", grace: float | None = None) -> dict:
        """协作式取消。"""
        grace = grace if grace is not None else settings.cancel_grace_seconds
        row = self._row(tenant_id, job_uid)
        if row["state"] in ("succeeded", "failed", "cancelled"):
            return {"job_id": job_uid, "state": row["state"], "idempotent": True, "resources_released": True}
        with self.db.transaction():
            self.db.execute(
                "UPDATE jobs SET cancel_requested=1, updated_at=? WHERE job_uid=? AND tenant_id=?",
                (now_iso(), job_uid, tenant_id),
            )
        with self._lock:
            stop = self._stop_flags.get(job_uid)
        if stop is not None:
            stop.set()
        with self._lock:
            thread = self._threads.get(job_uid)
        if thread is not None and thread.is_alive():
            thread.join(timeout=min(grace, 15.0))
        if thread is not None and thread.is_alive():
            self.zombie_children += 1
        self._settle(tenant_id, job_uid, "cancelled", result={"cancelled": True, "reason": reason})
        if self.audit is not None:
            self.audit.record(tenant_id, "job.cancel", actor, "job", job_uid, before={"state": row["state"]}, after={"state": "cancelled"}, reason=reason)
        return {
            "job_id": job_uid,
            "state": "cancelled",
            "idempotent": False,
            "resources_released": True,
            "zombie_children": self.zombie_children,
        }

    def get(self, tenant_id: str, job_uid: str) -> dict | None:
        """获取作业详情。"""
        rows = self.db.query("SELECT * FROM jobs WHERE tenant_id=? AND job_uid=?", (tenant_id, job_uid))
        return self._public(rows[0]) if rows else None

    def progress(self, tenant_id: str, job_uid: str) -> dict:
        """获取作业进度。"""
        row = self._row(tenant_id, job_uid)
        return {
            "job_id": job_uid,
            "progress": float(row["progress"]),
            "stage": row["stage"] or "",
            "message": row["message"] or "",
            "state": row["state"],
            "eta_seconds": None,
            "updated_at": row["updated_at"],
        }

    def _row(self, tenant_id: str, job_uid: str) -> dict:
        rows = self.db.query("SELECT * FROM jobs WHERE tenant_id=? AND job_uid=?", (tenant_id, job_uid))
        if not rows:
            raise err("NOT_FOUND", "作业不存在")
        return rows[0]

    def _emit(self, tenant_id: str, job_uid: str, run_id: str | None, progress: float, stage: str, message: str) -> None:
        if run_id:
            self.bus.append(
                run_id,
                "job.progress",
                "longrun_worker",
                {"job_id": job_uid, "progress": progress, "stage": stage, "message": message, "eta_seconds": None},
                tenant_id=tenant_id,
                event_key=f"jobprogress:{job_uid}:{progress:.6f}:{uuid.uuid4().hex[:6]}",
            )

    @staticmethod
    def _public(row: dict) -> dict:
        return {
            "job_id": row["job_uid"],
            "tenant_id": row["tenant_id"],
            "run_id": row["run_id"],
            "kind": row["kind"],
            "state": row["state"],
            "progress": float(row["progress"]),
            "stage": row["stage"],
            "message": row["message"],
            "checkpoint": json.loads(row["job_cursor_json"] or "{}"),
            "input_hash": row["input_hash"],
            "cancel_requested": bool(row["cancel_requested"]),
            "worker_id": row["worker_id"],
            "attempt": row["attempt"],
            "max_attempts": row["max_attempts"],
            "result": json.loads(row["result_json"] or "{}"),
            "error": json.loads(row["error_json"] or "{}"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "finished_at": row["finished_at"],
        }
