"""审计日志：敏感操作必落账（契约 §2.3 / §3 / §4、DoD 最后一条）。

DoD 要求覆盖三类：task.reassign（改派）、role.elevate（提权）、hitl.approve（审批）。
另覆盖 job.replay（死信人工重放）、plugin.invoke（高风险插件）、artifact.download。
"""
from __future__ import annotations

import json
import uuid
from typing import Any

from .db import SqliteDatabase, now_iso
from .events import EventBus

AUDIT_DDL: list[str] = [
    """CREATE TABLE IF NOT EXISTS audit_logs (
        id INTEGER PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        action TEXT NOT NULL,
        actor TEXT NOT NULL,
        target_type TEXT NOT NULL,
        target_id TEXT NOT NULL,
        before_json TEXT,
        after_json TEXT,
        reason TEXT,
        trace_id TEXT,
        ts TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_audit_tenant_action ON audit_logs(tenant_id, action, id)",
]

# DoD 明确要求的三类
REQUIRED_AUDIT_ACTIONS = ("task.reassign", "role.elevate", "hitl.approve")


class AuditLog:
    def __init__(self, db: SqliteDatabase, bus: EventBus | None = None):
        self.db = db
        self.bus = bus
        db.initialize(AUDIT_DDL)

    def record(self, tenant_id: str, action: str, actor: str, target_type: str,
               target_id: str, before: Any = None, after: Any = None,
               reason: str = "", trace_id: str = "", run_id: str | None = None) -> dict:
        tid = trace_id or uuid.uuid4().hex[:16]
        row_id = self.db.execute(
            "INSERT INTO audit_logs(tenant_id,action,actor,target_type,target_id,before_json,after_json,reason,trace_id,ts) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (tenant_id, action, actor, target_type, str(target_id),
             json.dumps(before, ensure_ascii=False) if before is not None else None,
             json.dumps(after, ensure_ascii=False) if after is not None else None,
             reason, tid, now_iso()))
        entry = {"id": row_id, "tenant_id": tenant_id, "action": action, "actor": actor,
                 "target_type": target_type, "target_id": str(target_id), "reason": reason,
                 "trace_id": tid}
        if self.bus is not None and run_id:
            self.bus.append(run_id, "audit.recorded", "audit", entry, trace_id=tid,
                            tenant_id=tenant_id, event_key=f"audit:{tid}")
        return entry

    def list(self, tenant_id: str, action: str | None = None, limit: int = 100,
             cursor: int = 0) -> dict:
        where = "tenant_id=? AND id>?"
        params: list[Any] = [tenant_id, cursor]
        if action:
            where += " AND action=?"
            params.append(action)
        rows = self.db.query(f"SELECT * FROM audit_logs WHERE {where} ORDER BY id ASC LIMIT ?",
                             tuple(params + [limit]))
        items = []
        for r in rows:
            d = dict(r)
            for k in ("before_json", "after_json"):
                if d.get(k):
                    try:
                        d[k] = json.loads(d[k])
                    except (TypeError, json.JSONDecodeError):
                        pass
            items.append(d)
        return {"items": items, "next_cursor": items[-1]["id"] if len(items) == limit else None}

    def coverage(self, tenant_id: str) -> dict:
        """DoD 自检：三类敏感操作是否都有记录。"""
        out = {}
        for action in REQUIRED_AUDIT_ACTIONS:
            out[action] = int(self.db.scalar(
                "SELECT COUNT(*) FROM audit_logs WHERE tenant_id=? AND action=?", (tenant_id, action)) or 0)
        out["all_covered"] = all(v > 0 for v in out.values())
        return out

    def record_internal_error(self, trace_id: str, kind: str, detail: str) -> None:
        """内部错误只写服务端日志表，绝不返回前端。"""
        try:
            self.db.execute(
                "INSERT INTO audit_logs(tenant_id,action,actor,target_type,target_id,reason,trace_id,ts) "
                "VALUES(?,?,?,?,?,?,?,?)",
                ("_system", "internal.error", "system", "exception", kind, detail[:2000], trace_id, now_iso()))
        except Exception:
            pass
