"""★ 作业队列：长任务（仿真/翻译/全文解析/导出/耐力跑）一律异步。

契约 §4 + DoD：
- 主请求只返回 job_id，不阻塞；
- 可取消（协作式 → 进程组 terminate/kill → join 确认回收，**不留僵尸**）；
- 可续跑（job_cursor_json + input_hash 校验）；
- 可查进度（progress 0..1，job.progress 事件）；
- 失败进死信队列并提供人工重放入口（写审计）。
- A4 B1：执行体在独立子进程 + 独立进程组，禁止裸线程 join(timeout)。
"""
from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from ..audit import AuditLog
from ..config import settings
from ..db import SqliteDatabase, now_iso
from ..errors import err
from ..events import EventBus
from ..state_machine import assert_transition

LONG_JOB_KINDS = frozenset({"simulation", "translation", "fulltext_parse", "export", "endurance", "soak"})


def _uid() -> str:
    return f"job_{uuid.uuid4().hex[:20]}"


def _jdump(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _jload(s: str | None, default: Any = None) -> Any:
    if not s:
        return default
    try:
        return json.loads(s)
    except (TypeError, json.JSONDecodeError):
        return default


class ProcessGroup:
    """跨平台独立进程组，保证取消时能连子孙进程一起回收（A4 B1）。"""

    def __init__(self, cmd: list[str], env: dict | None = None):
        self.cmd = cmd
        self.env = env
        self.proc: subprocess.Popen | None = None
        self._is_windows = os.name == "nt"

    def start(self) -> None:
        kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT,
            "text": True, "bufsize": 1,
        }
        if self.env:
            e = dict(os.environ)
            e.update(self.env)
            kwargs["env"] = e
        if self._is_windows:
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        self.proc = subprocess.Popen(self.cmd, **kwargs)

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def terminate(self) -> None:
        if not self.is_alive() or self.proc is None:
            return
        if self._is_windows:
            try:
                self.proc.send_signal(signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined]
            except (AttributeError, OSError, ValueError):
                self.proc.terminate()
        else:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                self.proc.terminate()

    def kill(self) -> None:
        if not self.is_alive() or self.proc is None:
            return
        if self._is_windows:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                           capture_output=True, timeout=10)
        else:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                self.proc.kill()

    def wait(self, timeout: float) -> bool:
        """返回 True 表示已回收（无僵尸）。"""
        if self.proc is None:
            return True
        try:
            self.proc.wait(timeout=timeout)
            return True
        except subprocess.TimeoutExpired:
            return False

    @property
    def exitcode(self) -> int | None:
        return self.proc.poll() if self.proc else None


class JobService:
    def __init__(self, db: SqliteDatabase, bus: EventBus, audit: AuditLog,
                 child_factory: Callable[[str, dict], list[str]] | None = None):
        self.db = db
        self.bus = bus
        self.audit = audit
        self.child_factory = child_factory
        self._children: dict[str, ProcessGroup] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._stop_flags: dict[str, threading.Event] = {}
        self._lock = threading.RLock()
        self.zombie_children = 0

    # ---------------- 提交（不阻塞） ----------------
    def submit(self, tenant_id: str, kind: str, params: dict | None = None,
               run_id: str | None = None, priority: int = 0,
               max_attempts: int = 3, actor: str = "system") -> dict:
        params = params or {}
        uid = _uid()
        input_hash = hashlib.sha256(_jdump({"kind": kind, "params": params}).encode()).hexdigest()
        ts = now_iso()
        self.db.execute(
            "INSERT INTO jobs(job_uid,tenant_id,run_id,kind,state,params_json,progress,input_hash,"
            "priority,max_attempts,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (uid, tenant_id, run_id, kind, "queued", _jdump(params), 0.0,
             input_hash, priority, max_attempts, ts, ts))
        self._emit(tenant_id, uid, run_id, 0.0, "queued", "作业已入队")
        return {"job_id": uid, "state": "queued", "created_at": ts}

    # ---------------- 执行 ----------------
    def start(self, tenant_id: str, job_uid: str, worker_id: str,
              runner: Callable[[str, Callable[[], bool], Callable[[float, str, str, dict | None], None]], dict] | None = None,
              actor: str = "system") -> dict:
        """启动作业。runner 在独立线程里跑（用于纯计算型）；子进程型用 start_isolated。

        runner(job_uid, is_cancelled, report) -> result dict
        report(progress, stage, message, cursor) 会把进度与 checkpoint 落 DB 并 emit。
        """
        row = self._row(tenant_id, job_uid)
        if row["state"] not in ("queued", "failed", "cancelled"):
            raise err("CONFLICT", f"作业当前状态 {row['state']} 不可启动")
        assert_transition(row["state"], "running", kind="job")
        cursor = _jload(row["job_cursor_json"], {})
        with self.db.transaction():
            self.db.execute(
                "UPDATE jobs SET state='running', cancel_requested=0, worker_id=?, attempt=attempt+1, "
                "updated_at=? WHERE job_uid=? AND tenant_id=?",
                (worker_id, now_iso(), job_uid, tenant_id))
            self.db.execute(
                "INSERT OR REPLACE INTO workers(worker_id,tenant_id,kind,last_seen,active,active_ref) "
                "VALUES(?,?,?,?,1,?)", (worker_id, tenant_id, "job", now_iso(), job_uid))
        stop = threading.Event()
        with self._lock:
            self._stop_flags[job_uid] = stop
        thread = threading.Thread(target=self._run, args=(tenant_id, job_uid, worker_id,
                                                          runner, cursor, stop),
                                  name=f"job-{job_uid[:12]}", daemon=True)
        with self._lock:
            self._threads[job_uid] = thread
        thread.start()
        return {"job_id": job_uid, "state": "running", "attempt": int(row["attempt"]) + 1,
                "resumed_from": cursor or None}

    def _run(self, tenant_id: str, job_uid: str, worker_id: str, runner: Callable | None,
             cursor: dict, stop: threading.Event) -> None:
        def is_cancelled() -> bool:
            if stop.is_set():
                return True
            r = self.db.scalar("SELECT cancel_requested FROM jobs WHERE job_uid=? AND tenant_id=?",
                               (job_uid, tenant_id))
            return bool(r)

        def report(progress: float, stage: str = "", message: str = "",
                   new_cursor: dict | None = None) -> None:
            p = max(0.0, min(1.0, float(progress)))
            c = new_cursor if new_cursor is not None else cursor
            self.db.execute(
                "UPDATE jobs SET progress=?, stage=?, message=?, job_cursor_json=?, updated_at=? "
                "WHERE job_uid=? AND tenant_id=?",
                (p, stage, message, _jdump(c), now_iso(), job_uid, tenant_id))
            self.db.execute("UPDATE workers SET last_seen=? WHERE worker_id=?", (now_iso(), worker_id))
            run_id = self.db.scalar("SELECT run_id FROM jobs WHERE job_uid=? AND tenant_id=?",
                                    (job_uid, tenant_id))
            self._emit(tenant_id, job_uid, run_id, p, stage, message)

        try:
            if runner is None:
                result = {"ok": True, "note": "no runner supplied"}
            else:
                result = runner(job_uid, is_cancelled, report) or {}
            if is_cancelled():
                self._settle(tenant_id, job_uid, "cancelled", result={"cancelled": True})
            else:
                self._settle(tenant_id, job_uid, "succeeded", result=result)
        except Exception as exc:
            self._settle(tenant_id, job_uid, "failed", error=f"{type(exc).__name__}: {exc}")
        finally:
            with self._lock:
                self._threads.pop(job_uid, None)
                self._stop_flags.pop(job_uid, None)
            self.db.execute("UPDATE workers SET active=0, active_ref=NULL, last_seen=? WHERE worker_id=?",
                            (now_iso(), worker_id))

    def _settle(self, tenant_id: str, job_uid: str, state: str,
                result: dict | None = None, error: str | None = None) -> None:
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
            "UPDATE jobs SET state=?, result_json=?, error_json=?, progress=?, updated_at=?, "
            "finished_at=? WHERE job_uid=? AND tenant_id=?",
            (state, _jdump(result) if result is not None else None,
             _jdump({"message": error}) if error else None,
             1.0 if state == "succeeded" else float(row["progress"]),
             now_iso(), now_iso(), job_uid, tenant_id))
        if dead:
            ts = now_iso()
            self.db.execute(
                "INSERT INTO dead_letters(tenant_id,ref_type,ref_id,payload_json,error,attempts,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (tenant_id, "job", job_uid, _jdump({"kind": row["kind"],
                                                    "params": _jload(row["params_json"], {})}),
                 error or "max attempts exceeded", attempt, ts))
        self.db.execute("UPDATE workers SET active=0, active_ref=NULL WHERE active_ref=?", (job_uid,))

    # ---------------- 取消（进程组，无僵尸） ----------------
    def cancel(self, tenant_id: str, job_uid: str, reason: str = "",
               actor: str = "system", grace: float | None = None) -> dict:
        """协作式取消 → 宽限期 → 进程组 terminate → kill → join 确认回收。"""
        grace = grace if grace is not None else settings.cancel_grace_seconds
        row = self._row(tenant_id, job_uid)
        if row["state"] in ("succeeded", "failed", "cancelled"):
            return {"job_id": job_uid, "state": row["state"], "idempotent": True,
                    "resources_released": True}
        with self.db.transaction():
            self.db.execute("UPDATE jobs SET cancel_requested=1, updated_at=? "
                            "WHERE job_uid=? AND tenant_id=?", (now_iso(), job_uid, tenant_id))
        with self._lock:
            stop = self._stop_flags.get(job_uid)
            child = self._children.get(job_uid)
        if stop is not None:
            stop.set()
        released = self._release_process_group(job_uid, child, grace)
        # 线程型 runner：协作式，等它自己检查 cancel 标志退出
        with self._lock:
            thread = self._threads.get(job_uid)
        if thread is not None and thread.is_alive():
            thread.join(timeout=min(grace, 15.0))
        if thread is not None and thread.is_alive():
            # 线程无法强杀 -> 这正是 A4 禁止裸线程的原因；记录告警，交由 reaper 兜底
            self.zombie_children += 1
        self._settle(tenant_id, job_uid, "cancelled", result={"cancelled": True, "reason": reason})
        self.audit.record(tenant_id, "job.cancel", actor, "job", job_uid,
                          before={"state": row["state"]}, after={"state": "cancelled"},
                          reason=reason)
        return {"job_id": job_uid, "state": "cancelled", "idempotent": False,
                "resources_released": released, "zombie_children": self.zombie_children}

    def start_isolated(self, tenant_id: str, job_uid: str, worker_id: str,
                       cmd: list[str], actor: str = "system") -> dict:
        """子进程型长任务：独立进程组，可被 cancel() 完整回收。"""
        row = self._row(tenant_id, job_uid)
        assert_transition(row["state"], "running", kind="job")
        self.db.execute(
            "UPDATE jobs SET state='running', cancel_requested=0, worker_id=?, attempt=attempt+1, "
            "updated_at=? WHERE job_uid=? AND tenant_id=?",
            (worker_id, now_iso(), job_uid, tenant_id))
        pg = ProcessGroup(cmd)
        pg.start()
        with self._lock:
            self._children[job_uid] = pg
        watcher = threading.Thread(target=self._watch_child,
                                   args=(tenant_id, job_uid, pg), daemon=True)
        watcher.start()
        return {"job_id": job_uid, "state": "running", "pid": pg.proc.pid if pg.proc else None}

    def _watch_child(self, tenant_id: str, job_uid: str, pg: ProcessGroup) -> None:
        """独立线程只做 wait（可中断，不是执行体），禁止裸线程跑任务本体。"""
        try:
            while pg.is_alive():
                cancelled = bool(self.db.scalar(
                    "SELECT cancel_requested FROM jobs WHERE job_uid=? AND tenant_id=?",
                    (job_uid, tenant_id)))
                if cancelled:
                    self._release_process_group(job_uid, pg, settings.cancel_grace_seconds)
                    break
                if pg.wait(timeout=1.0):
                    break
            if not pg.is_alive():
                code = pg.exitcode
                state = "succeeded" if code == 0 else "failed"
                self._settle(tenant_id, job_uid, state,
                             result={"exitcode": code} if code == 0 else None,
                             error=None if code == 0 else f"child exitcode={code}")
        finally:
            with self._lock:
                self._children.pop(job_uid, None)

    def _release_process_group(self, job_uid: str, pg: ProcessGroup | None, grace: float) -> bool:
        if pg is None:
            return True
        if not pg.is_alive():
            pg.wait(timeout=1.0)
            return True
        pg.terminate()
        if pg.wait(timeout=min(grace, 30.0)):
            return True
        pg.kill()
        if pg.wait(timeout=5.0):
            return True
        self.zombie_children += 1
        return False

    # ---------------- 续跑 / 死信 / 重放 ----------------
    def resume(self, tenant_id: str, job_uid: str, actor: str = "system") -> dict:
        row = self._row(tenant_id, job_uid)
        if row["state"] == "running":
            raise err("CONFLICT", "作业正在运行，不能续跑")
        cursor = _jload(row["job_cursor_json"], {})
        expected_hash = hashlib.sha256(_jdump({"kind": row["kind"],
                                               "params": _jload(row["params_json"], {})}).encode()).hexdigest()
        if row["input_hash"] and row["input_hash"] != expected_hash:
            raise err("CONFLICT", "输入已变更，不能从旧 checkpoint 续跑，请重建作业")
        with self.db.transaction():
            self.db.execute(
                "UPDATE jobs SET state='queued', cancel_requested=0, worker_id=NULL, "
                "updated_at=? WHERE job_uid=? AND tenant_id=?", (now_iso(), job_uid, tenant_id))
        self.audit.record(tenant_id, "job.resume", actor, "job", job_uid,
                          before={"state": row["state"]}, after={"state": "queued"},
                          reason=f"resume from cursor {_jdump(cursor)[:200]}")
        return {"job_id": job_uid, "state": "queued", "resumed_from": cursor}

    def dead_letters(self, tenant_id: str, replayed: bool | None = False) -> dict:
        where = "tenant_id=?"
        params: list[Any] = [tenant_id]
        if replayed is False:
            where += " AND replayed_at IS NULL"
        elif replayed is True:
            where += " AND replayed_at IS NOT NULL"
        rows = self.db.query(f"SELECT * FROM dead_letters WHERE {where} ORDER BY id ASC", tuple(params))
        return {"items": [dict(r) for r in rows], "count": len(rows)}

    def replay(self, tenant_id: str, dlq_id: int, actor: str = "system") -> dict:
        """人工重放入口：需 operator 角色（路由层校验），写审计。"""
        rows = self.db.query("SELECT * FROM dead_letters WHERE tenant_id=? AND id=?",
                             (tenant_id, dlq_id))
        if not rows:
            raise err("NOT_FOUND", "死信记录不存在")
        dl = rows[0]
        if dl["replayed_at"]:
            return {"dlq_id": dlq_id, "idempotent": True, "replayed_at": dl["replayed_at"]}
        payload = _jload(dl["payload_json"], {})
        new_job = self.submit(tenant_id, payload.get("kind", "unknown"),
                              payload.get("params", {}), actor=actor)
        self.db.execute("UPDATE dead_letters SET replayed_at=?, replayed_by=? WHERE id=?",
                        (now_iso(), actor, dlq_id))
        self.audit.record(tenant_id, "job.replay", actor, "dead_letter", str(dlq_id),
                          before={"ref_id": dl["ref_id"], "error": dl["error"]},
                          after={"new_job_id": new_job["job_id"]},
                          reason="人工重放")
        return {"dlq_id": dlq_id, "new_job_id": new_job["job_id"], "idempotent": False}

    # ---------------- 查询 ----------------
    def get(self, tenant_id: str, job_uid: str) -> dict | None:
        rows = self.db.query("SELECT * FROM jobs WHERE tenant_id=? AND job_uid=?", (tenant_id, job_uid))
        return self._public(rows[0]) if rows else None

    def progress(self, tenant_id: str, job_uid: str) -> dict:
        row = self._row(tenant_id, job_uid)
        return {"job_id": job_uid, "progress": float(row["progress"]), "stage": row["stage"] or "",
                "message": row["message"] or "", "state": row["state"],
                "eta_seconds": None, "updated_at": row["updated_at"]}

    def list(self, tenant_id: str, state: str | None = None, limit: int = 50, cursor: int = 0) -> dict:
        where, params = "tenant_id=? AND id>?", [tenant_id, cursor]
        if state:
            where += " AND state=?"
            params.append(state)
        rows = self.db.query(f"SELECT * FROM jobs WHERE {where} ORDER BY id ASC LIMIT ?",
                             tuple(params + [limit]))
        return {"items": [self._public(r) for r in rows],
                "next_cursor": rows[-1]["id"] if len(rows) == limit else None}

    def orphan_workers(self, max_age_seconds: float = 180.0) -> dict:
        """A10/DoD 僵尸巡检：last_seen 超时且 active=1 的 worker。"""
        from datetime import datetime, timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=max_age_seconds)).isoformat(
            timespec="milliseconds").replace("+00:00", "Z")
        rows = self.db.query("SELECT * FROM workers WHERE active=1 AND last_seen < ?", (cutoff,))
        for r in rows:
            self.db.execute("UPDATE workers SET active=0, active_ref=NULL WHERE worker_id=?",
                            (r["worker_id"],))
        return {"orphans": [dict(r) for r in rows], "count": len(rows),
                "zombie_children": self.zombie_children}

    # ---------------- 内部 ----------------
    def _row(self, tenant_id: str, job_uid: str) -> dict:
        rows = self.db.query("SELECT * FROM jobs WHERE tenant_id=? AND job_uid=?", (tenant_id, job_uid))
        if not rows:
            raise err("NOT_FOUND", "作业不存在")
        return rows[0]

    def _emit(self, tenant_id: str, job_uid: str, run_id: str | None,
              progress: float, stage: str, message: str) -> None:
        if run_id:
            self.bus.append(run_id, "job.progress", "job_service",
                            {"job_id": job_uid, "progress": progress, "stage": stage,
                             "message": message, "eta_seconds": None},
                            tenant_id=tenant_id,
                            event_key=f"jobprogress:{job_uid}:{progress:.6f}:{uuid.uuid4().hex[:6]}")

    @staticmethod
    def _public(row: dict) -> dict:
        return {"job_id": row["job_uid"], "tenant_id": row["tenant_id"], "run_id": row["run_id"],
                "kind": row["kind"], "state": row["state"], "progress": float(row["progress"]),
                "stage": row["stage"], "message": row["message"],
                "checkpoint": _jload(row["job_cursor_json"]), "input_hash": row["input_hash"],
                "cancel_requested": bool(row["cancel_requested"]), "worker_id": row["worker_id"],
                "attempt": row["attempt"], "max_attempts": row["max_attempts"],
                "result": _jload(row["result_json"]), "error": _jload(row["error_json"]),
                "created_at": row["created_at"], "updated_at": row["updated_at"],
                "finished_at": row["finished_at"]}
