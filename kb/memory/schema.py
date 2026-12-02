"""记忆模块建表 SQL（A3 侧实现草案，待真实 A7 会签）。

**字段集来源**：`docs/contracts/memory.md`（A3 侧工作草案，**非 A7 已签契约**）。
真实 A7 的 `docs/contracts/retrieval.md` 是检索契约（Record/Work/Doc/KB/Context），
不含 `memory_items` 表；本表字段须由真实 A7 会签后方可冻结。
A3 负责存储 / API / 脱敏 / 过滤实现，不重新定义 value_json 语义。

列语义（A3 草案，待 A7 会签）：
- memory_type: preference | constraint | rejected | finding
- status:      candidate | verified | rejected | superseded
- consent_status: not_required | obtained | partial | missing | waived
- sensitivity: public | internal | sensitive（仅用于脱敏）
- restricted:  1 = 全出口过滤，不得检索进稿件
- expires_at:  nullable；thread 级默认短 TTL，user / project 级默认 NULL 不过期
- source_run_id: 产生该记忆的 run（溯源），区别于 ns_id（thread 时 = run_id，归属）
- content_hash: value_json 规范化 JSON 的 sha256（A7 S3 查重/冲突依据）
"""
from __future__ import annotations

MEMORY_SCHEMA_SQL = [
    """CREATE TABLE IF NOT EXISTS memory_items (
        id INTEGER PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        namespace TEXT NOT NULL,
        ns_id TEXT NOT NULL,
        key TEXT NOT NULL,
        memory_type TEXT NOT NULL,
        status TEXT NOT NULL,
        value_json TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        source_run_id TEXT NOT NULL,
        sensitivity TEXT NOT NULL,
        ethics_approval_id TEXT,
        consent_status TEXT NOT NULL,
        restricted INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        expires_at TEXT
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_memory_items_key "
    "ON memory_items (tenant_id, namespace, ns_id, key)",
    "CREATE INDEX IF NOT EXISTS idx_memory_items_tenant_ns_expires "
    "ON memory_items (tenant_id, namespace, ns_id, expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_memory_items_type_restricted "
    "ON memory_items (tenant_id, memory_type, restricted)",
]
