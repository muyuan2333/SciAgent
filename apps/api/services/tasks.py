"""★ 任务服务（多智能体的地基）：状态机 + 租约 + 乐观锁 + DAG。

DoD：
- 同一任务不被两个 worker 同时执行：claim 在 BEGIN IMMEDIATE 事务里做
  `UPDATE ... WHERE state='ready' AND version=?`，只有 1 次能成功（100 并发只 1 次）。
- 租约失效回收：worker 心跳中断后 lease_until 过期，reap_expired_leases 自动回 ready。
- 改派写审计 task.reassign；提权写审计 role.elevate。
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from ..audit import AuditLog
from ..config import settings
from ..db import PostgresDatabase, SqliteDatabase, now_iso
from ..errors import err
from ..events import EventBus
from ..state_machine import (
    BLOCKED, CANCELLED, DONE, FAILED, PENDING, READY, RUNNING,
    StateTransitionError, assert_transition, validate_dag,
)


def _uid(prefix: str = "task") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


def _jdump(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _jload(s: str | None, default: Any = None) -> Any:
    if not s:
        return default
    try:
        return json.loads(s)
    except (TypeError, json.JSONDecodeError):
        return default


class TaskService:
    def __init__(self, db: SqliteDatabase, bus: EventBus, audit: AuditLog):
        self.db = db
        self.bus = bus
        self.audit = audit

    # ---------------- 创建 ----------------
    def create(self, tenant_id: str, task_type: str, payload: dict | None = None,
               run_id: str | None = None, depends_on: list[str] | None = None,
               priority: int = 0, max_attempts: int = 3,
               idem_key: str | None = None, actor: str = "system") -> dict:
        body_hash = hashlib.sha256(_jdump({"type": task_type, "payload": payload or {},
                                           "run_id": run_id, "depends_on": depends_on or []}).encode()).hexdigest()
        with self.db.transaction():
            if idem_key:
                row = self.db.query("SELECT * FROM idem_tasks WHERE tenant_id=? AND idem_key=?",
                                    (tenant_id, idem_key))
                if row:
                    if row[0]["body_hash"] != body_hash:
                        raise err("CONFLICT", "幂等键已用于不同的请求体")
                    return self.get(tenant_id, row[0]["task_uid"], idempotent=True)
            uid = _uid()
            state = PENDING if depends_on else READY
            ts = now_iso()
            self.db.execute(
                "INSERT INTO tasks(task_uid,tenant_id,run_id,type,payload_json,depends_on_json,state,"
                "priority,max_attempts,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (uid, tenant_id, run_id, task_type, _jdump(payload or {}), _jdump(depends_on or []),
                 state, priority, max_attempts, ts, ts))
            for dep in depends_on or []:
                self.db.execute("INSERT OR IGNORE INTO task_deps(tenant_id,task_uid,depends_on_uid) VALUES(?,?,?)",
                                (tenant_id, uid, dep))
            if idem_key:
                self.db.execute("INSERT OR IGNORE INTO idem_tasks(tenant_id,idem_key,task_uid,body_hash,created_at) "
                                "VALUES(?,?,?,?,?)", (tenant_id, idem_key, uid, body_hash, ts))
        self._emit_state(tenant_id, uid, None, state, run_id)
        return self.get(tenant_id, uid, idempotent=False)

    def create_batch(self, tenant_id: str, tasks: list[dict], actor: str = "system") -> dict:
        """批量创建 DAG：原子校验无环 + client_ref -> task_uid 映射。"""
        order = validate_dag(tasks)
        by_ref = {t["client_ref"]: t for t in tasks}
        mapping: dict[str, str] = {}
        created: list[dict] = []
        with self.db.transaction():
            for ref in order:
                t = by_ref[ref]
                deps = [mapping[d] for d in (t.get("depends_on") or [])]
                uid = _uid()
                state = PENDING if deps else READY
                ts = now_iso()
                self.db.execute(
                    "INSERT INTO tasks(task_uid,tenant_id,run_id,type,payload_json,depends_on_json,state,"
                    "priority,max_attempts,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (uid, tenant_id, t.get("run_id"), t["type"], _jdump(t.get("payload") or {}),
                     _jdump(deps), state, int(t.get("priority", 0)), int(t.get("max_attempts", 3)), ts, ts))
                for dep in deps:
                    self.db.execute("INSERT OR IGNORE INTO task_deps(tenant_id,task_uid,depends_on_uid) VALUES(?,?,?)",
                                    (tenant_id, uid, dep))
                mapping[ref] = uid
                created.append({"client_ref": ref, "task_uid": uid, "state": state})
        return {"items": created, "mapping": mapping, "topological_order": order}

    # ---------------- 领取（核心互斥） ----------------
    def claim(self, tenant_id: str, worker_id: str, types: list[str] | None = None,
              max_tasks: int = 1, lease_ms: int | None = None, actor: str = "system") -> list[dict]:
        """原子领取。SQLite: BEGIN IMMEDIATE 串行化；PG: 事务内 FOR UPDATE SKIP LOCKED。

        并发 N 个 worker 抢同一任务，只有 1 个能拿到（DoD 100 次只有 1 次成功）。
        """
        explicit_lease = lease_ms
        claimed: list[dict] = []
        ts = now_iso()
        with self.db.transaction():
            params: list[Any] = [tenant_id, READY]
            # PostgreSQL 专用：加 UP(K) FOR UPDATE SKIP LOCKED，这样不会阻塞其他事务
            # 对于 PG，我们改造 sql 查询
            base_sql = "SELECT * FROM tasks WHERE tenant_id=? AND state=?"
            if types:
                base_sql += " AND type IN (" + ",".join("?" for _ in types) + ")"
                params.extend(types)
            base_sql += " ORDER BY priority DESC, id ASC LIMIT ?"
            params.append(max_tasks)
            if isinstance(self.db, PostgresDatabase):
                # PG 用行锁跳过被占用行，不阻塞其他事务
                sql = base_sql + " FOR UPDATE SKIP LOCKED"
            else:
                # SQLite 不支持 FOR UPDATE；并发安全由外层 BEGIN IMMEDIATE 事务保证
                sql = base_sql
            candidates = self.db.query(sql, tuple(params))
            for row in candidates:
                token = uuid.uuid4().hex
                # A4 B2：租约按任务类型分档（长任务 300s / 短任务 30s），避免 120s 模型调用被误回收
                row_lease = explicit_lease or settings.lease_for(row["type"])
                until = (datetime.now(timezone.utc) + timedelta(milliseconds=row_lease)).isoformat(
                    timespec="milliseconds").replace("+00:00", "Z")
                # 乐观锁 CAS：version 必须匹配，状态必须是 ready
                n = self.db.execute(
                    "UPDATE tasks SET state=?, version=version+1, attempt=attempt+1, worker_id=?, "
                    "lease_token=?, lease_until=?, updated_at=? "
                    "WHERE task_uid=? AND tenant_id=? AND state=? AND version=?",
                    (RUNNING, worker_id, token, until, ts, row["task_uid"], tenant_id, READY, row["version"]))
                if n != 1:
                    continue  # 被别的 worker 抢走，跳过
                self.db.execute(
                    "INSERT INTO task_attempts(tenant_id,task_uid,worker_id,started_at) VALUES(?,?,?,?)",
                    (tenant_id, row["task_uid"], worker_id, ts))
                self.db.execute(
                    "INSERT INTO workers(worker_id,tenant_id,kind,last_seen,active,active_ref) "
                    "VALUES(?,?,?,?,1,?) ON CONFLICT(worker_id) DO UPDATE SET "
                    "last_seen=excluded.last_seen, active=1, active_ref=excluded.active_ref",
                    (worker_id, tenant_id, "task", ts, row["task_uid"]))
                claimed.append({"task_uid": row["task_uid"], "type": row["type"],
                                "payload": _jload(row["payload_json"], {}), "version": row["version"] + 1,
                                "lease_token": token, "lease_until": until, "attempt": row["attempt"] + 1,
                                "lease_ms": row_lease})
                self._emit_state(tenant_id, row["task_uid"], READY, RUNNING, row["run_id"])
        return claimed


    # ---------------- 心跳 / 租约 ----------------
    def heartbeat(self, tenant_id: str, task_uid: str, lease_token: str,
                  lease_ms: int | None = None, worker_id: str = "") -> dict:
        lease_ms = lease_ms or settings.lease_ms
        until = (datetime.now(timezone.utc) + timedelta(milliseconds=lease_ms)).isoformat(
            timespec="milliseconds").replace("+00:00", "Z")
        with self.db.transaction():
            row = self._row_for_update(tenant_id, task_uid)
            self._assert_lease(row, lease_token)
            self.db.execute("UPDATE tasks SET lease_until=?, updated_at=? WHERE task_uid=? AND tenant_id=?",
                            (until, now_iso(), task_uid, tenant_id))
            if worker_id:
                self.db.execute("UPDATE workers SET last_seen=? WHERE worker_id=?", (now_iso(), worker_id))
        return {"task_uid": task_uid, "lease_until": until, "state": RUNNING}

    def complete(self, tenant_id: str, task_uid: str, lease_token: str, result: dict,
                 actor: str = "system") -> dict:
        return self._finish(tenant_id, task_uid, lease_token, DONE, result=result, actor=actor)

    def fail(self, tenant_id: str, task_uid: str, lease_token: str, error: str,
             retryable: bool = True, actor: str = "system") -> dict:
        return self._finish(tenant_id, task_uid, lease_token, FAILED, error=error,
                            retryable=retryable, actor=actor)

    def _finish(self, tenant_id: str, task_uid: str, lease_token: str, to_state: str,
                result: dict | None = None, error: str | None = None,
                retryable: bool = True, actor: str = "system") -> dict:
        with self.db.transaction():
            row = self._row_for_update(tenant_id, task_uid)
            self._assert_lease(row, lease_token)
            before = row["state"]
            assert_transition(before, to_state)
            attempt = int(row["attempt"])
            max_attempts = int(row["max_attempts"])
            final_state = to_state
            dead = False
            if to_state == FAILED and retryable and attempt < max_attempts:
                final_state = READY  # 回 ready 等待重试
            elif to_state == FAILED:
                dead = True
            ts = now_iso()
            self.db.execute(
                "UPDATE tasks SET state=?, version=version+1, result_json=?, error_json=?, "
                "worker_id=NULL, lease_token=NULL, lease_until=NULL, updated_at=?, finished_at=? "
                "WHERE task_uid=? AND tenant_id=?",
                (final_state, _jdump(result) if result is not None else None,
                 _jdump({"message": error}) if error else None, ts,
                 ts if final_state in (DONE, FAILED, CANCELLED) else None, task_uid, tenant_id))
            self.db.execute(
                "UPDATE task_attempts SET ended_at=?, outcome=?, error_json=? "
                "WHERE id=(SELECT MAX(id) FROM task_attempts WHERE tenant_id=? AND task_uid=?)",
                (ts, final_state, _jdump({"message": error}) if error else None, tenant_id, task_uid))
            self.db.execute("UPDATE workers SET active=0, active_ref=NULL, last_seen=? WHERE active_ref=?",
                            (ts, task_uid))
            if dead:
                self._to_dead_letter(tenant_id, "task", task_uid, row, error or "task failed")
            run_id = row["run_id"]
        if final_state == DONE:
            self._promote_dependents(tenant_id, task_uid)
        self._emit_state(tenant_id, task_uid, before, final_state, run_id)
        return {"task_uid": task_uid, "state": final_state, "dead_letter": dead,
                "attempt": attempt, "max_attempts": max_attempts}

    def _promote_dependents(self, tenant_id: str, done_uid: str) -> int:
        """DAG：所有依赖完成后，下游 pending -> ready。"""
        rows = self.db.query(
            "SELECT task_uid, depends_on_json FROM tasks WHERE tenant_id=? AND state=?",
            (tenant_id, PENDING))
        promoted = 0
        for row in rows:
            deps = _jload(row["depends_on_json"], [])
            if done_uid not in deps:
                continue
            all_done = all(
                (self.db.scalar("SELECT state FROM tasks WHERE tenant_id=? AND task_uid=?", (tenant_id, d)) == DONE)
                for d in deps)
            if all_done:
                with self.db.transaction():
                    self.db.execute(
                        "UPDATE tasks SET state=?, version=version+1, updated_at=? "
                        "WHERE tenant_id=? AND task_uid=? AND state=?",
                        (READY, now_iso(), tenant_id, row["task_uid"], PENDING))
                    self._emit_state(tenant_id, row["task_uid"], PENDING, READY, None)
                promoted += 1
        return promoted

    # ---------------- 取消 / 阻塞 / 改派 ----------------
    def cancel(self, tenant_id: str, task_uid: str, reason: str = "", actor: str = "system") -> dict:
        with self.db.transaction():
            row = self._row_for_update(tenant_id, task_uid)
            before = row["state"]
            if before == CANCELLED:
                return {"task_uid": task_uid, "state": CANCELLED, "idempotent": True}
            assert_transition(before, CANCELLED)
            self.db.execute(
                "UPDATE tasks SET state=?, version=version+1, worker_id=NULL, lease_token=NULL, "
                "lease_until=NULL, updated_at=?, finished_at=? WHERE task_uid=? AND tenant_id=?",
                (CANCELLED, now_iso(), now_iso(), task_uid, tenant_id))
            run_id = row["run_id"]
        self._emit_state(tenant_id, task_uid, before, CANCELLED, run_id)
        return {"task_uid": task_uid, "state": CANCELLED, "idempotent": False}

    def block(self, tenant_id: str, task_uid: str, reason: str = "", actor: str = "system") -> dict:
        return self._simple_transition(tenant_id, task_uid, BLOCKED, reason, actor)

    def unblock(self, tenant_id: str, task_uid: str, actor: str = "system") -> dict:
        return self._simple_transition(tenant_id, task_uid, READY, "", actor)

    def reassign(self, tenant_id: str, task_uid: str, new_worker_id: str,
                 reason: str = "", actor: str = "system") -> dict:
        """改派：写审计 task.reassign（DoD 三类之一）。"""
        with self.db.transaction():
            row = self._row_for_update(tenant_id, task_uid)
            if row["state"] in (DONE, FAILED, CANCELLED):
                raise err("CONFLICT", "终态任务不可改派")
            before = {"worker_id": row["worker_id"], "state": row["state"]}
            self.db.execute(
                "UPDATE tasks SET state=?, version=version+1, worker_id=?, lease_token=NULL, "
                "lease_until=NULL, updated_at=? WHERE task_uid=? AND tenant_id=?",
                (READY, new_worker_id, now_iso(), task_uid, tenant_id))
            run_id = row["run_id"]
        self.audit.record(tenant_id, "task.reassign", actor, "task", task_uid,
                          before=before, after={"worker_id": new_worker_id, "state": READY},
                          reason=reason, run_id=run_id)
        self._emit_state(tenant_id, task_uid, row["state"], READY, run_id)
        return {"task_uid": task_uid, "state": READY, "worker_id": new_worker_id}

    def elevate_role(self, tenant_id: str, actor: str, target_user: str,
                     old_roles: list[str], new_roles: list[str], reason: str = "",
                     run_id: str | None = None) -> dict:
        """角色提权：写审计 role.elevate（DoD 三类之一）。"""
        if not new_roles or set(new_roles) == set(old_roles):
            raise err("CONFLICT", "角色无变化")
        entry = self.audit.record(tenant_id, "role.elevate", actor, "user", target_user,
                                  before={"roles": old_roles}, after={"roles": new_roles},
                                  reason=reason, run_id=run_id)
        return {"audited": True, "audit_id": entry["id"], "target_user": target_user,
                "roles": new_roles}

    # ---------------- 租约回收 ----------------
    def reap_expired_leases(self, tenant_id: str | None = None, now: str | None = None) -> dict:
        """DoD：worker 心跳中断后任务自动回 ready。作废旧 lease_token，attempt+1。"""
        ref = now or now_iso()
        where = "state=? AND lease_until IS NOT NULL AND lease_until < ?"
        params: list[Any] = [RUNNING, ref]
        if tenant_id:
            where = "tenant_id=? AND " + where
            params.insert(0, tenant_id)
        rows = self.db.query(f"SELECT * FROM tasks WHERE {where}", tuple(params))
        reclaimed = []
        for row in rows:
            with self.db.transaction():
                n = self.db.execute(
                    "UPDATE tasks SET state=?, version=version+1, attempt=attempt+1, worker_id=NULL, "
                    "lease_token=NULL, lease_until=NULL, updated_at=? "
                    "WHERE task_uid=? AND tenant_id=? AND state=? AND version=? AND lease_until=?",
                    (READY, now_iso(), row["task_uid"], row["tenant_id"], RUNNING,
                     row["version"], row["lease_until"]))
                if n != 1:
                    continue
                self.db.execute(
                    "UPDATE task_attempts SET ended_at=?, outcome=? WHERE id=(SELECT MAX(id) FROM "
                    "task_attempts WHERE tenant_id=? AND task_uid=?)",
                    (now_iso(), "lease_lost", row["tenant_id"], row["task_uid"]))
                self.db.execute("UPDATE workers SET active=0, active_ref=NULL WHERE active_ref=?",
                                (row["task_uid"],))
                self._emit_state(row["tenant_id"], row["task_uid"], RUNNING, READY, row["run_id"])
            reclaimed.append(row["task_uid"])
        return {"reclaimed": reclaimed, "count": len(reclaimed)}

    # ---------------- 查询 ----------------
    def get(self, tenant_id: str, task_uid: str, idempotent: bool = False) -> dict | None:
        rows = self.db.query("SELECT * FROM tasks WHERE tenant_id=? AND task_uid=?", (tenant_id, task_uid))
        if not rows:
            return None
        d = self._public(rows[0])
        d["idempotent"] = idempotent
        return d

    def list(self, tenant_id: str, state: str | None = None, task_type: str | None = None,
             run_id: str | None = None, limit: int = 50, cursor: int = 0) -> dict:
        where, params = "tenant_id=? AND id>?", [tenant_id, cursor]
        for col, val in (("state", state), ("type", task_type), ("run_id", run_id)):
            if val:
                where += f" AND {col}=?"
                params.append(val)
        rows = self.db.query(f"SELECT * FROM tasks WHERE {where} ORDER BY id ASC LIMIT ?",
                             tuple(params + [limit]))
        items = [self._public(r) for r in rows]
        return {"items": items, "next_cursor": rows[-1]["id"] if len(rows) == limit else None}

    # ---------------- 内部 ----------------
    def _row_for_update(self, tenant_id: str, task_uid: str) -> dict:
        rows = self.db.query("SELECT * FROM tasks WHERE tenant_id=? AND task_uid=?", (tenant_id, task_uid))
        if not rows:
            raise err("NOT_FOUND", "任务不存在")
        return rows[0]

    def _assert_lease(self, row: dict, lease_token: str) -> None:
        if row["state"] != RUNNING or not row["lease_token"] or row["lease_token"] != lease_token:
            raise err("TASK_LEASE_LOST", "租约已失效或 token 不匹配，回报被拒绝")
        if row["lease_until"] and str(row["lease_until"]) < now_iso():
            raise err("TASK_LEASE_LOST", "租约已过期，任务已被回收")

    def _simple_transition(self, tenant_id: str, task_uid: str, to_state: str,
                           reason: str, actor: str) -> dict:
        with self.db.transaction():
            row = self._row_for_update(tenant_id, task_uid)
            before = row["state"]
            assert_transition(before, to_state)
            self.db.execute("UPDATE tasks SET state=?, version=version+1, updated_at=? "
                            "WHERE task_uid=? AND tenant_id=?",
                            (to_state, now_iso(), task_uid, tenant_id))
            run_id = row["run_id"]
        self._emit_state(tenant_id, task_uid, before, to_state, run_id)
        return {"task_uid": task_uid, "state": to_state, "reason": reason}

    def _emit_state(self, tenant_id: str, task_uid: str, before: str | None,
                    to_state: str, run_id: str | None) -> None:
        if run_id:
            self.bus.append(run_id, "task.state", "task_service",
                            {"task_uid": task_uid, "from": before, "to": to_state},
                            tenant_id=tenant_id, event_key=f"taskstate:{task_uid}:{to_state}:{uuid.uuid4().hex[:8]}")

    def _to_dead_letter(self, tenant_id: str, ref_type: str, ref_id: str,
                        row: dict, error: str) -> None:
        self.db.execute(
            "INSERT INTO dead_letters(tenant_id,ref_type,ref_id,payload_json,error,attempts,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (tenant_id, ref_type, ref_id, _jdump({"type": row.get("type"), "payload": _jload(row.get("payload_json"), {})}),
             error, int(row.get("attempt", 0)), now_iso()))

    @staticmethod
    def _public(row: dict) -> dict:
        # §11.3：A9 对齐列必须出现在对外投影里，否则前端看不到「谁做的 / 哪个需求 /
        # 为什么阻塞 / 产出了哪些 artifact」，只能看到一个光秃秃的 task_uid。
        return {"task_uid": row["task_uid"], "tenant_id": row["tenant_id"], "run_id": row["run_id"],
                "type": row["type"], "state": row["state"], "version": row["version"],
                "attempt": row["attempt"], "max_attempts": row["max_attempts"],
                "priority": row["priority"], "worker_id": row["worker_id"],
                "lease_until": row["lease_until"], "payload": _jload(row["payload_json"], {}),
                "depends_on": _jload(row["depends_on_json"], []),
                "result": _jload(row["result_json"]), "error": _jload(row["error_json"]),
                "created_at": row["created_at"], "updated_at": row["updated_at"],
                "finished_at": row["finished_at"],
                # ---- A9 对齐字段（可空列，语义以 A9 models.py 为准） ----
                "root_id": row["root_id"], "parent_id": row["parent_id"], "rq": row["rq"],
                "title": row["title"], "description": row["description"],
                "assignee": row["assignee"] or row["worker_id"] or "",
                "budget": _jload(row["budget_json"], {}),
                "artifacts": _jload(row["artifacts_json"], []),
                "trace": _jload(row["trace_json"], []),
                "blocked_reason": row["blocked_reason"] or ""}
