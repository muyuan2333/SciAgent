"""KB / 文献 / 引用 / 导出 四组建表 SQL。

约定（与 A3 契约 docs/contracts/api.md §7 一致）：
- 仅用 SQLite 与 Postgres 都兼容的类型：INTEGER / TEXT。
  JSON 存 TEXT、时间戳存 TEXT、布尔存 INTEGER。
- 主键 INTEGER PRIMARY KEY（不使用 AUTOINCREMENT）。
- 每个表都带 tenant_id 列（租户隔离为硬要求），必要的组合索引一并给出。
- SQL 占位符统一 ?，由 db 层转换为目标方言。
- 每个常量是 list[str]，一条 DDL 一个元素，全部带 IF NOT EXISTS。
"""
from __future__ import annotations

import json
from typing import Any

# ---------------------------------------------------------------------------
# KB：分科目集合 / 条目 / 版本快照 / 权限
# ---------------------------------------------------------------------------
KB_SCHEMA_SQL = [
    """CREATE TABLE IF NOT EXISTS kb_collections (
        id INTEGER PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        project_id TEXT,
        name TEXT NOT NULL,
        field TEXT,
        visibility TEXT NOT NULL DEFAULT 'private',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 1
    )""",
    "CREATE INDEX IF NOT EXISTS idx_kb_collections_tenant_project "
    "ON kb_collections (tenant_id, project_id)",
    """CREATE TABLE IF NOT EXISTS kb_items (
        id INTEGER PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        collection_id INTEGER NOT NULL,
        kind TEXT,
        title TEXT,
        content_json TEXT,
        source_ref TEXT,
        subject_tags TEXT,
        version INTEGER NOT NULL DEFAULT 1,
        deleted_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_kb_items_tenant_collection "
    "ON kb_items (tenant_id, collection_id)",
    """CREATE TABLE IF NOT EXISTS kb_item_versions (
        id INTEGER PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        item_id INTEGER NOT NULL,
        version INTEGER NOT NULL,
        content_json TEXT,
        change_note TEXT,
        changed_by TEXT,
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_kb_item_versions_tenant_item "
    "ON kb_item_versions (tenant_id, item_id, version)",
    """CREATE TABLE IF NOT EXISTS kb_permissions (
        id INTEGER PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        collection_id INTEGER NOT NULL,
        subject_id TEXT NOT NULL,
        role TEXT NOT NULL,
        granted_by TEXT,
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_kb_permissions_tenant_collection_subject "
    "ON kb_permissions (tenant_id, collection_id, subject_id)",
]

# ---------------------------------------------------------------------------
# 文献：works（从 connector 入库） / sources（来源溯源）
# ---------------------------------------------------------------------------
LITERATURE_SCHEMA_SQL = [
    """CREATE TABLE IF NOT EXISTS works (
        id INTEGER PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        doi_norm TEXT,
        title TEXT,
        authors_json TEXT,
        year INTEGER,
        venue TEXT,
        retracted INTEGER NOT NULL DEFAULT 0,
        license TEXT,
        canonical_url TEXT,
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_works_tenant_doi "
    "ON works (tenant_id, doi_norm)",
    """CREATE TABLE IF NOT EXISTS sources (
        id INTEGER PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        work_id INTEGER NOT NULL,
        source_id TEXT,
        source_url TEXT,
        license TEXT,
        fetched_at TEXT,
        canonical_url TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_sources_tenant_work "
    "ON sources (tenant_id, work_id)",
]

# ---------------------------------------------------------------------------
# 引用：渲染结果落库（original_text 只存原文，译文绝不入引用）
# ---------------------------------------------------------------------------
CITATION_SCHEMA_SQL = [
    """CREATE TABLE IF NOT EXISTS citations (
        id INTEGER PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        run_id TEXT,
        work_id INTEGER,
        style TEXT,
        rendered TEXT,
        original_text TEXT,
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_citations_tenant_run "
    "ON citations (tenant_id, run_id)",
]

# ---------------------------------------------------------------------------
# 导出：异步作业句柄
# ---------------------------------------------------------------------------
EXPORT_SCHEMA_SQL = [
    """CREATE TABLE IF NOT EXISTS exports (
        id INTEGER PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        job_id TEXT NOT NULL,
        format TEXT NOT NULL,
        target_json TEXT,
        status TEXT NOT NULL,
        result_path TEXT,
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_exports_tenant_job "
    "ON exports (tenant_id, job_id)",
]


# ---------------------------------------------------------------------------
# 供本包各服务共用的轻量编解码助手（列名带 _json / _tags 的列原地还原为对象）
# ---------------------------------------------------------------------------
_JSON_COLS = {
    "content_json": dict,
    "subject_tags": list,
    "authors_json": list,
    "target_json": dict,
    "value_json": dict,
}


def _jloads(s: Any, default: Any) -> Any:
    if not isinstance(s, str):
        return default
    try:
        return json.loads(s)
    except (ValueError, TypeError):
        return default


def _decode(row: dict | None) -> dict | None:
    """把 db.query 返回的行 dict 中的 JSON 文本列还原为 Python 对象，列名不变。"""
    if row is None:
        return None
    out = dict(row)
    for col, factory in _JSON_COLS.items():
        if col in out:
            out[col] = _jloads(out[col], factory())
    return out
