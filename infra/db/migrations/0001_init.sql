-- SciLoop A3 · 平台后端 · Postgres 16 初始迁移
-- 与 apps/api/schema.py 的 SQLite DDL 语义一一对应（本地/CI 用 SQLite，生产强制 PG）。
-- 生产禁止 sqlite / InMemory / SqliteSaver：见 apps/api/config.py validate()（fail-closed）。
--
-- 跨角色对齐：
--   * A1 docs/contracts/state.md：checkpoints 存完整 Checkpoint blob；
--     ToolLedger 主键由 key 改为 (run_id, key)，旧库迁移为 calls_legacy_v1。
--   * A9 docs/contracts/dispatch.md：tasks 增加编排域字段（root_id/rq/budget/...）。
--   * A7 docs/contracts/retrieval.md：works 由 A7 拥有；本迁移只建 A3 侧的 API/存储表。
--
-- 注意：本文件只建 A3 拥有的表。A7 的 connectors/data/kb/index/cite 与
-- A1 的 agent/ 由各自角色在自己的迁移中维护，A3 不越权创建。

BEGIN;

-- ─────────────────────────── run / checkpoint ───────────────────────────
CREATE TABLE IF NOT EXISTS runs (
    id              BIGSERIAL PRIMARY KEY,
    run_uid         TEXT NOT NULL UNIQUE,
    tenant_id       TEXT NOT NULL,
    user_id         TEXT NOT NULL,
    goal            TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'queued',
    -- 只读投影：权威状态在 checkpoints.state_json 的完整 channel_values 里
    state_json      JSONB NOT NULL DEFAULT '{}'::jsonb,
    version         INTEGER NOT NULL DEFAULT 1,
    brief_json      JSONB,
    kb_ids_json     JSONB NOT NULL DEFAULT '[]'::jsonb,
    stage           TEXT,
    -- A1 state.md §2.5：gates_passed 是 dict[stage, GateResult]，不是数组
    gates_passed_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_runs_tenant ON runs (tenant_id, id);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    tenant_id   TEXT NOT NULL,
    idem_key    TEXT NOT NULL,
    endpoint    TEXT NOT NULL,
    body_hash   TEXT NOT NULL,
    response_json JSONB NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at  TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, idem_key)
);

-- 复合主键对齐 LangGraph PostgresSaver：(thread_id, checkpoint_ns, checkpoint_id)
-- thread_id = run_id 只是取值约定，不是主键设计（A1 会签前置条件 1）。
CREATE TABLE IF NOT EXISTS checkpoints (
    thread_id           TEXT NOT NULL,
    checkpoint_ns       TEXT NOT NULL DEFAULT '',
    checkpoint_id       TEXT NOT NULL,
    parent_checkpoint_id TEXT,
    tenant_id           TEXT NOT NULL,
    checkpoint_type     TEXT,
    state_json          JSONB NOT NULL,   -- 完整 Checkpoint blob，不许拍平/裁剪通道
    metadata_json       JSONB NOT NULL DEFAULT '{}'::jsonb,
    serializer_version  TEXT NOT NULL DEFAULT 'json-v1',
    is_final            INTEGER NOT NULL DEFAULT 0,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);
CREATE INDEX IF NOT EXISTS idx_cp_thread_created ON checkpoints (thread_id, created_at);

CREATE TABLE IF NOT EXISTS checkpoint_writes (
    thread_id     TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    task_id       TEXT NOT NULL,
    task_path     TEXT NOT NULL DEFAULT '',
    idx           INTEGER NOT NULL,
    channel       TEXT NOT NULL,
    type          TEXT,
    value_json    JSONB NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);

-- A1 交付变更：ToolLedger 主键 (run_id, key)；旧库归档到 calls_legacy_v1
CREATE TABLE IF NOT EXISTS tool_ledger (
    run_id       TEXT NOT NULL,
    key          TEXT NOT NULL,
    tenant_id    TEXT NOT NULL,
    payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, key)
);
CREATE TABLE IF NOT EXISTS calls_legacy_v1 (
    id           BIGSERIAL PRIMARY KEY,
    legacy_key   TEXT NOT NULL,
    run_id       TEXT,
    payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    migrated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- event_id 用 UPSERT ... RETURNING 原子分配，避免 PG 并发下 MAX(event_id)+1 撞主键
CREATE TABLE IF NOT EXISTS event_seq (
    run_id         TEXT PRIMARY KEY,
    last_event_id  BIGINT NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS artifacts (
    id         BIGSERIAL PRIMARY KEY,
    tenant_id  TEXT NOT NULL,
    run_id     TEXT NOT NULL,
    name       TEXT NOT NULL,
    path       TEXT NOT NULL,
    sha256     TEXT,
    size_bytes BIGINT NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, run_id, name)
);

CREATE TABLE IF NOT EXISTS hitl_requests (
    id          BIGSERIAL PRIMARY KEY,
    tenant_id   TEXT NOT NULL,
    run_id      TEXT NOT NULL,
    request_id  TEXT NOT NULL,
    node        TEXT,
    reason      TEXT,
    status      TEXT NOT NULL DEFAULT 'pending',
    decision    TEXT,
    patch_json  JSONB,
    decided_by  TEXT,
    decided_at  TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, run_id, request_id)
);

CREATE TABLE IF NOT EXISTS run_quota (
    tenant_id   TEXT NOT NULL,
    hour_bucket TEXT NOT NULL,
    count       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, hour_bucket)
);

-- ─────────────────────────── 事件权威日志 ───────────────────────────
-- run_events 是权威日志；Redis Stream 只是可选主投递通道（MAXLEN 裁剪不触发 410）。
-- (run_id, event_id) 联合主键；event_id 在单 run 内严格连续单调。
CREATE TABLE IF NOT EXISTS run_events (
    run_id       TEXT NOT NULL,
    event_id     BIGINT NOT NULL,
    event_id_end BIGINT,           -- r3 批压缩末帧 id；NULL 表示未压缩（一帧一行）
    type         TEXT NOT NULL,
    node         TEXT,
    ts           TIMESTAMPTZ NOT NULL,
    payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    trace_id     TEXT,
    PRIMARY KEY (run_id, event_id)
);
CREATE INDEX IF NOT EXISTS idx_events_run_ts ON run_events (run_id, ts);

CREATE TABLE IF NOT EXISTS event_cursors (
    tenant_id     TEXT NOT NULL,
    consumer      TEXT NOT NULL,
    run_id        TEXT NOT NULL,
    last_event_id BIGINT NOT NULL DEFAULT 0,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, consumer, run_id)
);

CREATE TABLE IF NOT EXISTS event_keys (
    run_id    TEXT NOT NULL,
    event_key TEXT NOT NULL,
    event_id  BIGINT NOT NULL,
    PRIMARY KEY (run_id, event_key)
);

-- ─────────────────────────── 审计 ───────────────────────────
-- DoD 必覆盖：task.reassign / role.elevate / hitl.approve
CREATE TABLE IF NOT EXISTS audit_logs (
    id          BIGSERIAL PRIMARY KEY,
    tenant_id   TEXT NOT NULL,
    action      TEXT NOT NULL,
    actor       TEXT NOT NULL,
    target      TEXT,
    detail_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    trace_id    TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_logs (tenant_id, action, created_at);

-- ─────────────────────────── 任务服务 ───────────────────────────
-- ★ 与真实 A9 dispatch.md / models.py 对齐的编排域列（api.md §11.3）
CREATE TABLE IF NOT EXISTS tasks (
    id                BIGSERIAL PRIMARY KEY,
    task_uid          TEXT NOT NULL UNIQUE,
    tenant_id         TEXT NOT NULL,
    run_id            TEXT,
    type              TEXT NOT NULL,
    payload_json      JSONB NOT NULL DEFAULT '{}'::jsonb,
    depends_on_json   JSONB NOT NULL DEFAULT '[]'::jsonb,
    state             TEXT NOT NULL DEFAULT 'pending',
    version           INTEGER NOT NULL DEFAULT 1,   -- 乐观锁 CAS
    attempt           INTEGER NOT NULL DEFAULT 0,
    max_attempts      INTEGER NOT NULL DEFAULT 3,
    priority          INTEGER NOT NULL DEFAULT 0,
    worker_id         TEXT,
    lease_token       TEXT,
    lease_until       TIMESTAMPTZ,
    result_json       JSONB,
    error_json        JSONB,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at       TIMESTAMPTZ,
    root_id           TEXT,
    parent_id         TEXT,
    rq                TEXT,
    title             TEXT,
    description       TEXT,
    assignee          TEXT,
    budget_json       JSONB NOT NULL DEFAULT '{}'::jsonb,
    artifacts_json    JSONB NOT NULL DEFAULT '[]'::jsonb,
    trace_json        JSONB NOT NULL DEFAULT '[]'::jsonb,
    blocked_reason    TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_tasks_claim ON tasks (tenant_id, state, priority, id);
-- reap 只扫过期租约，partial index 避免全表扫描
CREATE INDEX IF NOT EXISTS idx_tasks_lease_expired
    ON tasks (lease_until) WHERE state = 'running';

CREATE TABLE IF NOT EXISTS task_deps (
    tenant_id      TEXT NOT NULL,
    task_uid       TEXT NOT NULL,
    depends_on_uid TEXT NOT NULL,
    PRIMARY KEY (tenant_id, task_uid, depends_on_uid)
);

CREATE TABLE IF NOT EXISTS task_attempts (
    id          BIGSERIAL PRIMARY KEY,
    tenant_id   TEXT NOT NULL,
    task_uid    TEXT NOT NULL,
    worker_id   TEXT NOT NULL,
    started_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    ended_at    TIMESTAMPTZ,
    outcome     TEXT,
    error_json  JSONB
);

CREATE TABLE IF NOT EXISTS idem_tasks (
    tenant_id  TEXT NOT NULL,
    idem_key   TEXT NOT NULL,
    task_uid   TEXT NOT NULL,
    body_hash  TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, idem_key)
);

-- ─────────────────────────── 作业队列 ───────────────────────────
-- job_cursor_json 是作业续跑游标，与 LangGraph checkpoints 明确区分（A1 建议项 4）
CREATE TABLE IF NOT EXISTS jobs (
    id                BIGSERIAL PRIMARY KEY,
    job_uid           TEXT NOT NULL UNIQUE,
    tenant_id         TEXT NOT NULL,
    run_id            TEXT,
    kind              TEXT NOT NULL,
    state             TEXT NOT NULL DEFAULT 'queued',
    params_json       JSONB NOT NULL DEFAULT '{}'::jsonb,
    progress          DOUBLE PRECISION NOT NULL DEFAULT 0.0,  -- 0..1
    stage             TEXT,
    message           TEXT,
    job_cursor_json   JSONB,
    input_hash        TEXT,
    cancel_requested  INTEGER NOT NULL DEFAULT 0,
    worker_id         TEXT,
    attempt           INTEGER NOT NULL DEFAULT 0,
    max_attempts      INTEGER NOT NULL DEFAULT 3,
    result_json       JSONB,
    error_json        JSONB,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at       TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs (tenant_id, state, id);

CREATE TABLE IF NOT EXISTS dead_letters (
    id           BIGSERIAL PRIMARY KEY,
    tenant_id    TEXT NOT NULL,
    ref_type     TEXT NOT NULL,       -- job | task
    ref_id       TEXT NOT NULL,
    payload_json JSONB NOT NULL,
    error        TEXT,
    attempts     INTEGER NOT NULL DEFAULT 0,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    replayed_at  TIMESTAMPTZ,
    replayed_by  TEXT
);

CREATE TABLE IF NOT EXISTS workers (
    worker_id  TEXT PRIMARY KEY,
    tenant_id  TEXT NOT NULL,
    kind       TEXT NOT NULL DEFAULT 'job',
    last_seen  TIMESTAMPTZ NOT NULL DEFAULT now(),
    active     INTEGER NOT NULL DEFAULT 0,
    active_ref TEXT
);

COMMIT;
