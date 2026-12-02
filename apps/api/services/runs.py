"""运行时 run 服务：幂等创建、配额、checkpoint 初始态、HITL 审批、脱敏快照、产物下载。"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from ..audit import AuditLog
from ..config import settings
from ..db import SqliteDatabase, now_iso
from ..errors import err
from ..events import EventBus
from .workspaces import WorkspaceService

# A1 已冻结 docs/contracts/state.md 的通道清单（A3 只做保全/投影，不重新定义）。
# checkpoint 必须保存完整 channel_values：任何未知通道被裁剪都会在恢复时静默丢失（state.md §3.5）。
SCISTATE_CHANNELS: frozenset[str] = frozenset({
    "run_id", "project_id", "mode", "created_at",
    "brief", "kb_ids", "stage", "stage_visits", "last_gate", "last_route",
    "blocked_reason", "done", "pending_collab", "active_task", "plan_hint",
    "evidence", "citations", "results", "claims", "errors",
    "artifacts", "worker_artifacts", "metrics", "gates_passed",
    "tasks", "worker_results", "conflicts", "orchestration_log",
    "hitl_requests", "hitl_answers", "hitl_required", "pending_hitl",
    "budget", "plugin_calls", "format_report", "insufficient_evidence",
})
# A1 新增的 4 个通道（WORKLOG 00:38 点名 @A3 同步）
A1_NEW_CHANNELS: frozenset[str] = frozenset({
    "hitl_required", "pending_collab", "insufficient_evidence", "format_report",
})
MERGE_MAP_RESERVED_KEY = "__overwritten__"   # merge_map / keep_highest_version 留痕键

PATCH_ALLOWED = frozenset({"constraints", "brief.length", "compute_specs"})
REDACT_KEYS = frozenset({"api_key", "secret", "token", "password", "credential",
                         "private_key", "access_key", "raw_stack", "stack", "authorization"})

# 取消链路的状态集合。DB 的 runs.status 是**唯一真相源**：执行线程不持有可跨进程
# 共享的 Event，只能在节点边界自查这个字段；因此任何写终态的地方都必须先问它。
CANCELLABLE_STATUSES: frozenset[str] = frozenset({"queued", "running", "waiting_hitl"})
TERMINAL_STATUSES: frozenset[str] = frozenset({
    "completed", "failed", "cancelled", "canceled", "rejected", "blocked",
})
# A3 tasks 表里「尚未收敛」的状态（取消时一并投影，前端任务列表不会永远转圈）
_ACTIVE_TASK_STATES: tuple[str, ...] = ("pending", "ready", "running", "dispatched")


def _jdump(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _jload(s: str | None, default: Any = None) -> Any:
    if not s:
        return default
    try:
        return json.loads(s)
    except (TypeError, json.JSONDecodeError):
        return default


def _scrub(obj: Any) -> Any:
    """脱敏 + 剔除 merge_map 留痕键（A1 state.md §3.6：读侧必须跳过 __overwritten__）。"""
    if isinstance(obj, dict):
        return {k: ("***REDACTED***" if k.lower() in REDACT_KEYS else _scrub(v))
                for k, v in obj.items() if k != MERGE_MAP_RESERVED_KEY}
    if isinstance(obj, list):
        return [_scrub(x) for x in obj]
    return obj


def make_checkpoint_blob(state: dict, thread_id: str, parent_id: str | None = None) -> dict:
    """完整 Checkpoint blob（对齐真实 A1 docs/contracts/state.md）。

    ★ 不按 SCISTATE_CHANNELS 裁剪：LangGraph 对未声明通道会静默丢弃，
    但 A3 作为持久化层必须原样保全全部 channel_values（含 A1 新增 4 通道）。
    SCISTATE_CHANNELS 只用于校验/告警，不用于过滤。
    """
    return {
        "v": 1, "id": f"cp_{uuid.uuid4().hex[:20]}", "ts": now_iso(),
        "channel_values": state, "channel_versions": {}, "versions_seen": {},
        "thread_id": thread_id, "parent_checkpoint_id": parent_id,
    }


def _artifact_kind(name: str) -> str:
    """按扩展名归类，给前端选图标用；未知返回 other。"""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext in ("md", "markdown"):
        return "markdown"
    if ext == "json":
        return "json"
    if ext in ("bib", "ris"):
        return "bib"
    if ext in ("png", "jpg", "jpeg", "svg"):
        return "image"
    if ext in ("docx", "doc", "xlsx", "xls", "csv", "pdf", "txt", "py"):
        return "doc"
    return "other"


class RunService:
    def __init__(self, db: SqliteDatabase, bus: EventBus, audit: AuditLog):
        self.db = db
        self.bus = bus
        self.audit = audit

    # ---------------- 创建（幂等 + 配额） ----------------
    def create(self, principal, goal: str, brief: dict | None = None,
               constraints: dict | None = None, kb_ids: list[str] | None = None,
               priority: int = 0, idem_key: str | None = None,
               workspace_id: str | None = None) -> dict:
        body = {"goal": goal, "brief": brief, "constraints": constraints, "kb_ids": kb_ids or []}
        body_hash = hashlib.sha256(_jdump(body).encode()).hexdigest()
        tenant_id, user_id = principal.tenant_id, principal.user_id
        # 归属校验放在事务外：非法空间不必占配额，也不必回滚
        ws_id = WorkspaceService(self.db).ensure(tenant_id, workspace_id)
        with self.db.transaction(lock_key=f"runs:{tenant_id}"):
            if idem_key:
                rows = self.db.query("SELECT * FROM idempotency_keys WHERE tenant_id=? AND idem_key=?",
                                     (tenant_id, idem_key))
                if rows:
                    if rows[0]["body_hash"] != body_hash:
                        raise err("CONFLICT", "幂等键已用于不同的请求体")
                    cached = _jload(rows[0]["response_json"], {})
                    cached["idempotent"] = True
                    return cached
            # 配额
            hour = datetime.now(timezone.utc).strftime("%Y%m%d%H")
            used = int(self.db.scalar("SELECT count FROM run_quota WHERE tenant_id=? AND hour_bucket=?",
                                      (tenant_id, hour)) or 0)
            if used >= settings.max_runs_per_hour:
                raise err("RATE_LIMITED", "租户小时配额已用尽")
            running = int(self.db.scalar(
                "SELECT COUNT(*) FROM runs WHERE tenant_id=? AND status IN ('queued','running')",
                (tenant_id,)) or 0)
            if running >= settings.max_concurrent_runs:
                raise err("RATE_LIMITED", "并发 run 数已达上限")
            self.db.execute(
                "INSERT INTO run_quota(tenant_id,hour_bucket,count) VALUES(?,?,1) "
                "ON CONFLICT(tenant_id,hour_bucket) DO UPDATE SET count=count+1", (tenant_id, hour))
            uid = f"run_{uuid.uuid4().hex[:20]}"
            ts = now_iso()
            state = {"run_id": uid, "goal": goal, "constraints": constraints or {},
                     "brief": brief or {}, "kb_ids": kb_ids or [], "evidence": [],
                     "results": [], "citations": [], "errors": [], "iteration": 0,
                     "stage": "intake", "gates_passed": {},
                     "workspace_id": ws_id}
            self.db.execute(
                "INSERT INTO runs(run_uid,tenant_id,user_id,goal,status,state_json,version,brief_json,"
                "kb_ids_json,stage,gates_passed_json,workspace_id,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (uid, tenant_id, user_id, goal, "queued", _jdump(state), 1,
                 _jdump(brief or {}), _jdump(kb_ids or []), "intake", _jdump({}), ws_id, ts, ts))
            blob = make_checkpoint_blob(state, uid)
            self.db.execute(
                "INSERT INTO checkpoints(thread_id,checkpoint_ns,checkpoint_id,tenant_id,state_json,"
                "metadata_json,created_at) VALUES(?,?,?,?,?,?,?)",
                (uid, "", blob["id"], tenant_id, _jdump(blob), _jdump({"stage": "intake"}), ts))
            resp = {"run_id": uid, "status": "queued", "created_at": ts,
                    "idempotent": False, "workspace_id": ws_id}
            if idem_key:
                expires = (datetime.now(timezone.utc) + timedelta(
                    seconds=settings.idempotency_ttl_seconds)).isoformat()
                self.db.execute(
                    "INSERT OR IGNORE INTO idempotency_keys(tenant_id,idem_key,endpoint,body_hash,"
                    "response_json,created_at,expires_at) VALUES(?,?,?,?,?,?,?)",
                    (tenant_id, idem_key, "POST /v1/runs", body_hash, _jdump(resp), ts, expires))
        self.bus.append(uid, "run.started", "intake", {"goal": goal, "priority": priority},
                        tenant_id=tenant_id, event_key=f"run.started:{uid}")
        # 审计：创建运行为运维/合规必留痕动作（A8 验收项）
        self.audit.record(tenant_id, "run.create", principal.user_id, "run", uid,
                          after={"status": "queued", "priority": priority},
                          run_id=uid)
        return resp

    # ---------------- 列表（按工作空间） ----------------
    def list_runs(self, tenant_id: str, workspace_id: str | None = None,
                  limit: int = 50, before: str | None = None) -> dict:
        """列 run。

        `workspace_id=None` 表示**不过滤**——升级前的调用方没有空间概念，
        如果默认只看默认空间，它们会以为数据丢了。显式传 `''` 才是「只看默认空间」。
        """
        limit = max(1, min(200, int(limit or 50)))
        where = ["tenant_id=?"]
        params: list[Any] = [tenant_id]
        if workspace_id is not None:
            where.append("workspace_id=?")
            params.append(str(workspace_id).strip())
        if before:
            where.append("created_at < ?")
            params.append(str(before))
        rows = self.db.query(
            "SELECT run_uid, goal, status, stage, created_at, updated_at, workspace_id "
            "FROM runs WHERE " + " AND ".join(where) +
            " ORDER BY created_at DESC, id DESC LIMIT ?",
            tuple(params + [limit]))
        items = [{
            "run_id": str(r.get("run_uid") or ""),
            "goal": str(r.get("goal") or ""),
            "status": str(r.get("status") or ""),
            "stage": str(r.get("stage") or ""),
            "created_at": str(r.get("created_at") or ""),
            "updated_at": str(r.get("updated_at") or ""),
            "workspace_id": str(r.get("workspace_id") or ""),
        } for r in rows]
        return {"items": items, "total": len(items)}

    # ---------------- 状态快照（脱敏） ----------------
    def state(self, tenant_id: str, run_uid: str) -> dict:
        rows = self.db.query("SELECT * FROM runs WHERE tenant_id=? AND run_uid=?", (tenant_id, run_uid))
        if not rows:
            raise err("NOT_FOUND", "run 不存在")
        row = rows[0]
        # A1：快照必须来自 Checkpointer 的完整 blob，而不是 runs.state_json（只读投影）
        cp = self.db.query(
            "SELECT state_json FROM checkpoints WHERE thread_id=? AND is_final=0 "
            "ORDER BY created_at DESC LIMIT 1", (run_uid,))
        blob = _jload(cp[0]["state_json"], {}) if cp else {}
        state = _scrub(blob.get("channel_values") or _jload(row["state_json"], {}))
        rejections = self.db.query(
            "SELECT request_id,reason,decided_by,decided_at FROM hitl_requests "
            "WHERE tenant_id=? AND run_id=? AND decision='reject'", (tenant_id, run_uid))
        return {"run_id": run_uid, "version": row["version"], "updated_at": row["updated_at"],
                "stage": row["stage"], "gates_passed": _jload(row["gates_passed_json"], {}),
                "state": state,
                "hitl_rejections": [dict(r) for r in rejections]}

    def update_state(self, tenant_id: str, run_uid: str, patch: dict,
                     stage: str | None = None) -> dict:
        """供 HITL edit / 图执行推进 checkpoint；写新 blob，保留历史。"""
        rows = self.db.query("SELECT * FROM runs WHERE tenant_id=? AND run_uid=?", (tenant_id, run_uid))
        if not rows:
            raise err("NOT_FOUND", "run 不存在")
        row = rows[0]
        cp = self.db.query("SELECT * FROM checkpoints WHERE thread_id=? ORDER BY created_at DESC LIMIT 1",
                           (run_uid,))
        blob = _jload(cp[0]["state_json"], {}) if cp else {"channel_values": {}}
        state = dict(blob.get("channel_values") or {})
        state.update(patch)
        new_blob = make_checkpoint_blob(state, run_uid, blob.get("id"))
        ts = now_iso()
        with self.db.transaction(lock_key=f"runs:{run_uid}"):
            self.db.execute("INSERT INTO checkpoints(thread_id,checkpoint_ns,checkpoint_id,"
                            "parent_checkpoint_id,tenant_id,state_json,metadata_json,created_at) "
                            "VALUES(?,?,?,?,?,?,?,?)",
                            (run_uid, "", new_blob["id"], blob.get("id"), tenant_id,
                             _jdump(new_blob), _jdump({"stage": stage or row["stage"]}), ts))
            self.db.execute("UPDATE runs SET state_json=?, version=version+1, updated_at=?, stage=? "
                            "WHERE run_uid=? AND tenant_id=?",
                            (_jdump(state), ts, stage or row["stage"], run_uid, tenant_id))
        return {"run_id": run_uid, "version": int(row["version"]) + 1, "checkpoint_id": new_blob["id"]}

    def checkpoint_cleanup(self, keep_recent: int = 13) -> dict:
        """A1 保留策略：最终态 1 + 每阶段 gate 里程碑 ≤9 + 阶段内最近 3 ≈ 13/run。"""
        threads = self.db.query("SELECT DISTINCT thread_id FROM checkpoints")
        removed = 0
        for t in threads:
            tid = t["thread_id"]
            rows = self.db.query("SELECT checkpoint_id FROM checkpoints WHERE thread_id=? "
                                 "AND is_final=0 ORDER BY created_at DESC", (tid,))
            for r in rows[keep_recent:]:
                cid = r["checkpoint_id"]
                self.db.execute("DELETE FROM checkpoint_writes WHERE thread_id=? AND checkpoint_id=?",
                                (tid, cid))
                self.db.execute("DELETE FROM checkpoints WHERE thread_id=? AND checkpoint_id=?",
                                (tid, cid))
                removed += 1
        return {"removed": removed, "keep_recent": keep_recent}

    # ---------------- HITL 审批 ----------------
    def approve(self, principal, run_uid: str, decision: str, request_id: str,
                reason: str = "", patch: dict | None = None) -> dict:
        if decision not in ("approve", "reject", "edit"):
            raise err("CONFLICT", "decision 必须是 approve|reject|edit")
        rows = self.db.query("SELECT * FROM runs WHERE tenant_id=? AND run_uid=?",
                             (principal.tenant_id, run_uid))
        if not rows:
            raise err("NOT_FOUND", "run 不存在")
        existing = self.db.query(
            "SELECT * FROM hitl_requests WHERE tenant_id=? AND run_id=? AND request_id=?",
            (principal.tenant_id, run_uid, request_id))
        if existing:
            return {"run_id": run_uid, "request_id": request_id,
                    "decision": existing[0]["decision"], "idempotent": True}
        if decision == "edit":
            if not patch:
                raise err("CONFLICT", "edit 决策必须提供 patch")
            bad = sorted(set(patch.keys()) - PATCH_ALLOWED)
            if bad:
                raise err("CONFLICT", f"patch 含越界字段 {bad}；allowed_fields={sorted(PATCH_ALLOWED)}")
        ts = now_iso()
        self.db.execute(
            "INSERT INTO hitl_requests(tenant_id,run_id,request_id,node,reason,status,decision,"
            "patch_json,decided_by,decided_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (principal.tenant_id, run_uid, request_id, "hitl_gate", reason, "decided",
             decision, _jdump(patch) if patch else None, principal.user_id, ts, ts))
        applied = None
        if decision == "edit" and patch:
            # JSON Merge Patch：按字段覆盖，A3 不改写 compute_specs 内容
            merged: dict[str, Any] = {}
            for k, v in patch.items():
                if k == "brief.length":
                    merged["brief"] = {"length": v}
                else:
                    merged[k] = v
            applied = self.update_state(principal.tenant_id, run_uid, merged)
        self.audit.record(principal.tenant_id, "hitl.approve", principal.user_id,
                          "hitl_request", request_id,
                          before={"status": "pending"},
                          after={"decision": decision, "patch": patch},
                          reason=reason, run_id=run_uid)
        self.bus.append(run_uid, "hitl.request", "hitl_gate",
                        {"request_id": request_id, "decision": decision, "status": "decided"},
                        tenant_id=principal.tenant_id, event_key=f"hitl:{request_id}:{decision}")
        return {"run_id": run_uid, "request_id": request_id, "decision": decision,
                "idempotent": False, "patch_applied": applied}

    # ---------------- 取消 ----------------
    def cancel(self, principal, run_uid: str, reason: str = "") -> dict:
        """请求取消一个 run。

        语义（每条都有对应测试）：
        1. **不抢占**：Python 线程无法安全强杀，这里只把 ``runs.status`` 置为
           ``cancelled``；A9/Demo 执行线程在**节点边界**自查该字段并停止后续任务，
           正在跑的单个节点会自然收尾。这是唯一跨进程/跨执行器都成立的取消真相源。
        2. **幂等**：已处于终态时返回当前状态且不覆盖、不发第二次终态帧；
           并发重复请求靠条件 UPDATE + 事件幂等键收敛。
        3. **归属校验**：租户隔离，查不到统一 404（契约 §0.1 防探测）。
        4. **事件类型表冻结**：复用 ``run.finished``（status=cancelled）让 SSE 立即收尾，
           不新增事件类型；A2A 的 tasks/cancel 复用同一标志，行为一致。
        """
        rows = self.db.query(
            "SELECT status, stage FROM runs WHERE tenant_id=? AND run_uid=?",
            (principal.tenant_id, run_uid))
        if not rows:
            raise err("NOT_FOUND", "run 不存在")
        before = str(rows[0]["status"] or "")
        ts = now_iso()
        cancellable = tuple(CANCELLABLE_STATUSES)
        c_marks = ",".join("?" for _ in cancellable)
        with self.db.transaction(lock_key=f"runs:{run_uid}"):
            changed = self.db.execute(
                f"UPDATE runs SET status='cancelled', updated_at=? "
                f"WHERE tenant_id=? AND run_uid=? AND status IN ({c_marks})",
                (ts, principal.tenant_id, run_uid, *cancellable))
            if changed:
                marks = ",".join("?" for _ in _ACTIVE_TASK_STATES)
                self.db.execute(
                    f"UPDATE tasks SET state='cancelled', blocked_reason=?, updated_at=?, "
                    f"finished_at=? WHERE tenant_id=? AND run_id=? AND state IN ({marks})",
                    ("用户取消运行", ts, ts, principal.tenant_id, run_uid,
                     *_ACTIVE_TASK_STATES))

        status = ("cancelled" if changed else str(self.db.scalar(
            "SELECT status FROM runs WHERE tenant_id=? AND run_uid=?",
            (principal.tenant_id, run_uid)) or before))
        if changed:
            # 只有真正发生状态跃迁才发终态帧；对已完成的 run 重复调用不能把
            # 前端状态从 completed 改写成 cancelled。
            self.bus.append(run_uid, "run.finished", "a9.cancel", {
                "status": "cancelled", "detail": "cancelled",
                "reason": reason or "用户请求取消",
                "previous_status": before,
                "note": "已在节点边界停止后续任务；正在执行的单个节点会自然收尾",
            }, tenant_id=principal.tenant_id, event_key=f"cancel:{run_uid}")
            self.audit.record(principal.tenant_id, "run.cancel", principal.user_id,
                              "run", run_uid,
                              before={"status": before},
                              after={"status": "cancelled", "reason": reason},
                              reason=reason, run_id=run_uid)
        return {"run_id": run_uid, "status": status, "cancelled": bool(changed),
                "already_terminal": status in TERMINAL_STATUSES and not changed,
                "previous_status": before,
                "note": ("已请求取消，执行器将在下一个节点边界停止"
                         if changed else "run 已处于终态，无需取消")}

    def is_cancelled(self, run_uid: str) -> bool:
        """供执行线程在节点边界自查；查询失败按「未取消」处理（不误杀正常 run）。"""
        try:
            return str(self.db.scalar(
                "SELECT status FROM runs WHERE run_uid=?", (run_uid,)) or "") == "cancelled"
        except Exception:
            return False

    # ---------------- 产物 ----------------
    def register_artifact(self, tenant_id: str, run_uid: str, name: str,
                          path: str, size_bytes: int = 0, sha256: str | None = None) -> dict:
        """登记产物。sha256 没给就现算——复现清单要靠它判断产物是否被改过，
        留空等于给一个看起来有、实际没用的字段。
        """
        ts = now_iso()
        if not sha256:
            try:
                from pathlib import Path
                target = Path(str(path))
                if target.is_file():
                    digest = hashlib.sha256()
                    with target.open("rb") as fh:
                        for chunk in iter(lambda: fh.read(65536), b""):
                            digest.update(chunk)
                    sha256 = digest.hexdigest()
                    if not size_bytes:
                        size_bytes = target.stat().st_size
            except Exception:
                sha256 = None
        self.db.execute(
            "INSERT INTO artifacts(tenant_id,run_id,name,path,sha256,size_bytes,created_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(tenant_id,run_id,name) DO UPDATE SET "
            "path=excluded.path, sha256=excluded.sha256, size_bytes=excluded.size_bytes",
            (tenant_id, run_uid, name, path, sha256, size_bytes, ts))
        return {"run_id": run_uid, "name": name, "size_bytes": size_bytes,
                "sha256": sha256 or ""}

    def export_docx(self, tenant_id: str, run_uid: str,
                    file_name: str = "") -> dict:
        """把本 run 的 review.md 导出成 Word。

        为什么放在这里而不是让用户再问一遍：run 结束时正文已经写好在 review.md，
        用户说「整理成 word 文档」要的就是它。再跑一轮会重新检索、重新生成，
        既慢又可能得到不同结论。

        落盘位置：工作空间绑定了根目录 → 写根目录（用户能在自己课题文件夹里找到）；
        没绑定 → 写数据目录 artifacts/<run_id>/。
        """
        from pathlib import Path as _P

        rows = self.db.query(
            "SELECT path FROM artifacts WHERE tenant_id=? AND run_id=? "
            "AND (name='review.md' OR name LIKE 'review-v%.md') "
            "ORDER BY id DESC LIMIT 1", (tenant_id, run_uid))
        if not rows:
            raise err("NOT_FOUND", "这次运行还没有正文（review.md），无法导出")
        src = _P(str(rows[0]["path"] or ""))
        if not src.is_file():
            raise err("NOT_FOUND", "正文文件已丢失，无法导出")

        from ..orchestration.actions import _write_docx, unique_path
        from .workspaces import WorkspaceService

        ws_id = ""
        try:
            ws_id = str(self.db.scalar(
                "SELECT workspace_id FROM runs WHERE run_uid=?", (run_uid,)) or "")
        except Exception:
            ws_id = ""
        root = WorkspaceService(self.db).root_of(tenant_id, ws_id)
        if root:
            out_dir = _P(root)
        else:
            out_dir = _P(str(src.parent))
        out_dir.mkdir(parents=True, exist_ok=True)

        base = (file_name or "").strip() or (src.stem + ".docx")
        if not base.lower().endswith(".docx"):
            base += ".docx"
        # 文件名净化：不允许分隔符、前导点、连续点，避免借 file_name 写出目录
        base = base.replace("/", "_").replace("\\", "_")
        base = base.replace("..", "_").lstrip(".").strip() or "review.docx"
        dest = unique_path(out_dir, base)
        _write_docx(dest, src.read_text(encoding="utf-8", errors="replace"))

        size = dest.stat().st_size
        name = dest.name
        self.register_artifact(tenant_id, run_uid, name, str(dest), size)
        self.audit.record(tenant_id, "run.export", "system", "run", run_uid,
                          reason=f"docx:{name}")
        return {"artifact": name, "path": str(dest), "size_bytes": size}

    def export_markdown(self, tenant_id: str, run_uid: str) -> dict:
        from pathlib import Path
        from ..orchestration.actions import unique_path

        rows = self.db.query(
            "SELECT path FROM artifacts WHERE tenant_id=? AND run_id=? "
            "AND (name='review.md' OR name LIKE 'review-v%.md') "
            "ORDER BY id DESC LIMIT 1", (tenant_id, run_uid))
        if not rows or not Path(str(rows[0]["path"] or "")).is_file():
            raise err("NOT_FOUND", "这次运行还没有可导出的正文")
        src = Path(str(rows[0]["path"]))
        from .workspaces import WorkspaceService
        ws_id = str(self.db.scalar(
            "SELECT workspace_id FROM runs WHERE tenant_id=? AND run_uid=?",
            (tenant_id, run_uid)) or "")
        out_dir = Path(WorkspaceService(self.db).root_of(tenant_id, ws_id) or src.parent)
        out_dir.mkdir(parents=True, exist_ok=True)
        dest = unique_path(out_dir, "review-export.md")
        dest.write_bytes(src.read_bytes())
        size = dest.stat().st_size
        self.register_artifact(tenant_id, run_uid, dest.name, str(dest), size)
        return {"artifact": dest.name, "path": str(dest), "size_bytes": size}

    def artifacts(self, tenant_id: str, run_uid: str) -> list[dict]:
        """列出本 run 已登记的产物（不含文件内容，只给元数据）。

        为什么需要这个接口：右侧栏要显示「本轮产物」，而此前只有
        `GET /artifacts/{name}`（必须先知道名字）。产物名是执行期才确定的
        （review.md / references.bib / 具体文档名），前端猜不出来。
        """
        if not self.exists(tenant_id, run_uid):
            raise err("NOT_FOUND", "run 不存在")
        rows = self.db.query(
            "SELECT name, size_bytes, created_at FROM artifacts "
            "WHERE tenant_id=? AND run_id=? ORDER BY id", (tenant_id, run_uid))
        out = []
        for r in rows or []:
            name = str(r["name"] or "")
            out.append({
                "name": name,
                "size_bytes": int(r["size_bytes"] or 0),
                "created_at": str(r["created_at"] or ""),
                "kind": _artifact_kind(name),
            })
        return out

    def artifact(self, tenant_id: str, run_uid: str, name: str) -> dict:
        rows = self.db.query("SELECT * FROM artifacts WHERE tenant_id=? AND run_id=? AND name=?",
                             (tenant_id, run_uid, name))
        if not rows:
            raise err("NOT_FOUND", "产物不存在")
        self.audit.record(tenant_id, "artifact.download", "system", "artifact",
                          f"{run_uid}/{name}", reason="download")
        return dict(rows[0])

    def exists(self, tenant_id: str, run_uid: str) -> bool:
        return bool(self.db.scalar("SELECT 1 FROM runs WHERE tenant_id=? AND run_uid=?",
                                   (tenant_id, run_uid)))
