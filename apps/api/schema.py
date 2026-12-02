"""A3 权威 DDL（SQLite 本地/CI 等价实现）。

生产 Postgres 16 的 DDL 见 infra/db/migrations/*.sql（语义一一对应）。
所有表带 tenant_id（租户隔离硬要求）；任务表带 version（乐观锁）与 lease_*（租约）。
"""
from __future__ import annotations

from .audit import AUDIT_DDL
from .events import EVENT_DDL
from kb.service.schema import (
    KB_SCHEMA_SQL,
    LITERATURE_SCHEMA_SQL,
    CITATION_SCHEMA_SQL,
    EXPORT_SCHEMA_SQL,
)
from kb.memory.schema import MEMORY_SCHEMA_SQL
from plugins.manifest.schema import PLUGIN_SCHEMA_SQL
from .skills import SKILL_DDL
from .a2a import A2A_DDL
from .services.followup import FOLLOWUP_DDL

RUN_DDL: list[str] = [
    """CREATE TABLE IF NOT EXISTS runs (
        id INTEGER PRIMARY KEY,
        run_uid TEXT NOT NULL UNIQUE,
        tenant_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        goal TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued',
        state_json TEXT NOT NULL DEFAULT '{}',
        version INTEGER NOT NULL DEFAULT 1,
        brief_json TEXT,
        kb_ids_json TEXT NOT NULL DEFAULT '[]',
        stage TEXT,
        gates_passed_json TEXT NOT NULL DEFAULT '{}',  -- 真实 A1 state.md §2.5: dict[stage, GateResult]
        -- 工作空间归属。空串 = 默认空间（虚拟空间，不落 workspaces 表），
        -- 语义上等价于「该租户的原始全局空间」，保证存量数据无需迁移即归位。
        workspace_id TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_runs_tenant ON runs(tenant_id, id)",
    """CREATE TABLE IF NOT EXISTS idempotency_keys (
        tenant_id TEXT NOT NULL,
        idem_key TEXT NOT NULL,
        endpoint TEXT NOT NULL,
        body_hash TEXT NOT NULL,
        response_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        PRIMARY KEY (tenant_id, idem_key)
    )""",
    """CREATE TABLE IF NOT EXISTS checkpoints (
        -- A1 会签前置条件 1：thread_id = run_id 只是「取值约定」，不是主键设计。
        -- 复合主键对齐 LangGraph PostgresSaver：(thread_id, checkpoint_ns, checkpoint_id)
        thread_id TEXT NOT NULL,
        checkpoint_ns TEXT NOT NULL DEFAULT '',
        checkpoint_id TEXT NOT NULL,
        parent_checkpoint_id TEXT,
        tenant_id TEXT NOT NULL,
        checkpoint_type TEXT,
        -- 完整 Checkpoint blob（channel_values / channel_versions / versions_seen / v / ts / id），
        -- 不是拍平的 SciState 快照；GET /state 的快照由它投影而来。
        state_json TEXT NOT NULL,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        serializer_version TEXT NOT NULL DEFAULT 'json-v1',
        is_final INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_cp_thread_created ON checkpoints(thread_id, created_at)",
    """CREATE TABLE IF NOT EXISTS checkpoint_writes (
        -- 承接 pending writes / resume 语义，与 PostgresSaver 的 writes 表对齐
        thread_id TEXT NOT NULL,
        checkpoint_ns TEXT NOT NULL DEFAULT '',
        checkpoint_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        task_path TEXT NOT NULL DEFAULT '',
        idx INTEGER NOT NULL,
        channel TEXT NOT NULL,
        type TEXT,
        value_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
    )""",
    """CREATE TABLE IF NOT EXISTS event_seq (
        -- A1 前置条件 2：原子分配 run 内单调 event_id，替代 PG 下不安全的 MAX+1
        run_id TEXT PRIMARY KEY,
        last_event_id INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS artifacts (
        id INTEGER PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        run_id TEXT NOT NULL,
        name TEXT NOT NULL,
        path TEXT NOT NULL,
        sha256 TEXT,
        size_bytes INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        UNIQUE (tenant_id, run_id, name)
    )""",
    """CREATE TABLE IF NOT EXISTS hitl_requests (
        id INTEGER PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        run_id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        node TEXT,
        reason TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        decision TEXT,
        patch_json TEXT,
        decided_by TEXT,
        decided_at TEXT,
        created_at TEXT NOT NULL,
        UNIQUE (tenant_id, run_id, request_id)
    )""",
    """CREATE TABLE IF NOT EXISTS run_events (
        -- r3 批压缩：event_id_end 为批末帧 id，NULL 表示未压缩的一帧一行。
        -- 与 apps/api/events.py 的 EVENT_DDL 语义一致；本地/CI 由 EVENT_DDL 实际建表。
        run_id       TEXT NOT NULL,
        event_id     INTEGER NOT NULL,
        event_id_end INTEGER,
        type         TEXT NOT NULL,
        node         TEXT,
        ts           TEXT NOT NULL,
        payload_json TEXT NOT NULL DEFAULT '{}',
        trace_id     TEXT,
        PRIMARY KEY (run_id, event_id)
    )""",
    """CREATE TABLE IF NOT EXISTS run_quota (
        tenant_id TEXT NOT NULL, hour_bucket TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (tenant_id, hour_bucket)
    )""",
    """CREATE TABLE IF NOT EXISTS tool_ledger (
        -- A1 交付变更：ToolLedger 主键由 key 改为 (run_id, key)；
        -- 旧库以 calls_legacy_v1 迁移保留（见 infra/db/migrations/0001_init.sql）。
        -- A3 只提供存储，不解释调用语义；同一 run 内同 key 幂等。
        run_id TEXT NOT NULL, key TEXT NOT NULL, tenant_id TEXT NOT NULL,
        payload_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,
        PRIMARY KEY (run_id, key)
    )""",
    """CREATE TABLE IF NOT EXISTS calls_legacy_v1 (
        -- 旧 ToolLedger(key 单列主键) 的迁移归档表，A1 指定命名
        id INTEGER PRIMARY KEY, legacy_key TEXT NOT NULL, run_id TEXT,
        payload_json TEXT NOT NULL DEFAULT '{}', migrated_at TEXT NOT NULL
    )""",
]

TASK_DDL: list[str] = [
    """CREATE TABLE IF NOT EXISTS tasks (
        id INTEGER PRIMARY KEY,
        task_uid TEXT NOT NULL UNIQUE,
        tenant_id TEXT NOT NULL,
        run_id TEXT,
        type TEXT NOT NULL,
        payload_json TEXT NOT NULL DEFAULT '{}',
        depends_on_json TEXT NOT NULL DEFAULT '[]',
        state TEXT NOT NULL DEFAULT 'pending',
        version INTEGER NOT NULL DEFAULT 1,
        attempt INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 3,
        priority INTEGER NOT NULL DEFAULT 0,
        worker_id TEXT,
        lease_token TEXT,
        lease_until TEXT,
        result_json TEXT,
        error_json TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        finished_at TEXT,
        -- ★ 与真实 A9 dispatch.md / models.py Task 对齐的可空列（§11.3）
        -- 语义以 A9 models.py 为准，A3 不重新解释；由 dispatch_adapter 双向映射。
        root_id TEXT,             -- 整个 DAG 的根 task_id
        parent_id TEXT,           -- 任务拆解层级
        rq TEXT,                  -- 关联需求编号，如 RQ-06
        title TEXT,
        description TEXT,
        assignee TEXT,            -- 对应 A3 worker_id
        budget_json TEXT,         -- TaskBudget 序列化
        artifacts_json TEXT NOT NULL DEFAULT '[]',   -- artifact hash 列表
        trace_json TEXT NOT NULL DEFAULT '[]',       -- TaskTrace 列表
        blocked_reason TEXT NOT NULL DEFAULT ''     -- blocked 必填，禁止「无法分配」
    )""",
    "CREATE INDEX IF NOT EXISTS idx_tasks_claim ON tasks(tenant_id, state, priority, id)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_lease ON tasks(state, lease_until)",
    """CREATE TABLE IF NOT EXISTS task_deps (
        tenant_id TEXT NOT NULL, task_uid TEXT NOT NULL, depends_on_uid TEXT NOT NULL,
        PRIMARY KEY (tenant_id, task_uid, depends_on_uid)
    )""",
    """CREATE TABLE IF NOT EXISTS task_attempts (
        id INTEGER PRIMARY KEY,
        tenant_id TEXT NOT NULL, task_uid TEXT NOT NULL, worker_id TEXT NOT NULL,
        started_at TEXT NOT NULL, ended_at TEXT, outcome TEXT, error_json TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS idem_tasks (
        tenant_id TEXT NOT NULL, idem_key TEXT NOT NULL, task_uid TEXT NOT NULL,
        body_hash TEXT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY (tenant_id, idem_key)
    )""",
]

JOB_DDL: list[str] = [
    """CREATE TABLE IF NOT EXISTS jobs (
        id INTEGER PRIMARY KEY,
        job_uid TEXT NOT NULL UNIQUE,
        tenant_id TEXT NOT NULL,
        run_id TEXT,
        kind TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'queued',
        params_json TEXT NOT NULL DEFAULT '{}',
        progress REAL NOT NULL DEFAULT 0.0,   -- 0..1 浮点，契约 §4
        priority INTEGER NOT NULL DEFAULT 0,
        stage TEXT,
        message TEXT,
        -- A1 建议项 4：作业续跑游标改叫 job_cursor_json，与 LangGraph `checkpoints` 表明确区分
        job_cursor_json TEXT,
        input_hash TEXT,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        worker_id TEXT,
        attempt INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 3,
        result_json TEXT,
        error_json TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        finished_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs(tenant_id, state, id)",
    """CREATE TABLE IF NOT EXISTS dead_letters (
        id INTEGER PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        ref_type TEXT NOT NULL,      -- job | task
        ref_id TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        error TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        replayed_at TEXT,
        replayed_by TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS workers (
        worker_id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'job',
        last_seen TEXT NOT NULL,
        active INTEGER NOT NULL DEFAULT 0,
        active_ref TEXT
    )""",
]

FILE_DDL: list[str] = [
    """CREATE TABLE IF NOT EXISTS files (
        file_id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        filename TEXT NOT NULL,
        size INTEGER NOT NULL,
        mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
        hash_sha256 TEXT,
        path TEXT NOT NULL,
        -- 同 runs：空串 = 默认空间
        workspace_id TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        is_deleted INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS idx_files_tenant ON files(tenant_id, created_at)",
]

WORKSPACE_DDL: list[str] = [
    """CREATE TABLE IF NOT EXISTS workspaces (
        workspace_id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        name TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        created_by TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        archived INTEGER NOT NULL DEFAULT 0,
        -- 绑定的根目录：空串表示不限制（默认空间即如此）
        root_dir TEXT NOT NULL DEFAULT ''
    )""",
    "CREATE INDEX IF NOT EXISTS idx_workspaces_tenant ON workspaces(tenant_id, created_at)",
    # 同租户内重名会让切换器无法区分，直接挡在库层
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_workspaces_name ON workspaces(tenant_id, name)",
]

# Agent 间消息：协商过程必须能完整回放，所以只追加、不改历史。
# seq 是「每个 run 内」自增，用来排序与 reply_to 引用。
AGENT_MESSAGE_DDL: list[str] = [
    """CREATE TABLE IF NOT EXISTS agent_messages (
        run_id     TEXT NOT NULL,
        tenant_id  TEXT NOT NULL,
        seq        INTEGER NOT NULL,
        from_role  TEXT NOT NULL,
        to_role    TEXT NOT NULL,
        kind       TEXT NOT NULL DEFAULT 'question',
        content    TEXT NOT NULL,
        reply_to   INTEGER,
        created_at TEXT NOT NULL,
        PRIMARY KEY (run_id, seq)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_agent_msg_run ON agent_messages(run_id, seq)",
]

# 老库升级：CREATE TABLE IF NOT EXISTS 不会给已存在的表补列，必须显式 ALTER。
# 列定义必须带 DEFAULT，否则已有行无法满足 NOT NULL。
COLUMN_MIGRATIONS: list[tuple[str, str, str]] = [
    ("runs", "workspace_id", "TEXT NOT NULL DEFAULT ''"),
    ("files", "workspace_id", "TEXT NOT NULL DEFAULT ''"),
    # 老库的 workspaces 表没有 root_dir：补列后默认空串 = 不限制，行为与升级前一致
    ("workspaces", "root_dir", "TEXT NOT NULL DEFAULT ''"),
]

# 依赖 workspace_id 的索引必须等补列之后再建，否则老库直接报 no such column
POST_MIGRATION_DDL: list[str] = [
    "CREATE INDEX IF NOT EXISTS idx_runs_workspace ON runs(tenant_id, workspace_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_files_workspace ON files(tenant_id, workspace_id, created_at)",
]

ALL_DDL: list[str] = (
    RUN_DDL + EVENT_DDL + AUDIT_DDL + TASK_DDL + JOB_DDL +
    KB_SCHEMA_SQL + LITERATURE_SCHEMA_SQL + CITATION_SCHEMA_SQL +
    EXPORT_SCHEMA_SQL + MEMORY_SCHEMA_SQL + PLUGIN_SCHEMA_SQL +
    FILE_DDL + WORKSPACE_DDL + SKILL_DDL + A2A_DDL + FOLLOWUP_DDL +
    AGENT_MESSAGE_DDL
)


def _columns(db, table: str) -> set[str]:
    """当前表的列名。SQLite 走 PRAGMA，Postgres 走 information_schema。"""
    try:
        rows = db.query(f"PRAGMA table_info({table})")
        names = {str(r.get("name")) for r in rows or []}
        if names:
            return names
    except Exception:
        pass
    try:
        rows = db.query(
            "SELECT column_name AS name FROM information_schema.columns "
            "WHERE table_name=?", (table,))
        return {str(r.get("name")) for r in rows or []}
    except Exception:
        return set()


def apply_column_migrations(db) -> list[str]:
    """给老库补列（幂等）。返回实际执行的 ALTER 列表，便于启动日志留痕。"""
    applied: list[str] = []
    for table, column, ddl in COLUMN_MIGRATIONS:
        existing = _columns(db, table)
        if not existing or column in existing:
            continue
        try:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
            applied.append(f"{table}.{column}")
        except Exception:
            # 并发启动两进程可能同时 ALTER：后到者报「duplicate column」，视为已完成
            if column not in _columns(db, table):
                raise
    return applied


def initialize_all(db, extra_ddl: list[str] | None = None) -> None:
    """初始化全部 DDL（运行时 + 领域服务）。extra_ddl 供插件/测试追加。

    先建表再补列：老库的 CREATE TABLE IF NOT EXISTS 是空转，列只能靠 ALTER 补。
    """
    db.initialize(ALL_DDL + list(extra_ddl or []))
    apply_column_migrations(db)
    db.initialize(POST_MIGRATION_DDL)
