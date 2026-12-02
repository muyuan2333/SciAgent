"""KB 服务：分科目集合、条目、版本快照、权限与库间隔离。

租户隔离（硬要求）：
- 所有 SELECT / UPDATE / DELETE 均带 tenant_id 条件。
- 跨租户读取返回 None / False / []；跨租户写入抛 PermissionError。
- list_items 的 collection_ids 为空时返回空列表，绝不回退到「返回全部」。

版本：
- create_item 写 version=1 并落一条 kb_item_versions 快照。
- update_item / restore_version 用乐观锁 CAS，每次生成单调递增新版本 + 快照，
  历史版本永不覆盖。版本不匹配抛 ValueError("version conflict")。
"""
from __future__ import annotations

import json
from typing import Any

from .schema import _decode, _jloads

# 角色等级：viewer < reader < writer < owner
ROLE_RANK = {"viewer": 1, "reader": 2, "writer": 3, "owner": 4}
_COLLECTION_UPDATABLE = ("name", "field", "project_id", "visibility")


def _bump_limit(limit: Any) -> int:
    try:
        n = int(limit)
    except (TypeError, ValueError):
        return 50
    return n if n > 0 else 50


class KBService:
    def __init__(self, db):
        self.db = db

    # ------------------------------------------------------------------
    # 内部小工具
    # ------------------------------------------------------------------
    def _now(self) -> str:
        return self.db.now()

    def _insert(self, sql: str, params: tuple, table: str, tenant_id: str) -> int:
        """执行 INSERT 并取回主键。db.execute 契约返回 lastrowid；
        若某些实现返回 rowcount/None，则用 MAX(id) 兜底（表名为代码内常量）。"""
        rid = self.db.execute(sql, params)
        if not isinstance(rid, int) or rid <= 0:
            rid = self.db.scalar(
                "SELECT MAX(id) FROM " + table + " WHERE tenant_id=?", (tenant_id,)
            )
        return int(rid)

    def _collection_or_raise(self, tenant_id: str, collection_id: int) -> dict:
        coll = self.get_collection(tenant_id, collection_id)
        if coll is None:
            raise PermissionError("collection not found or belongs to another tenant")
        return coll

    # ------------------------------------------------------------------
    # 集合
    # ------------------------------------------------------------------
    def create_collection(
        self,
        tenant_id: str,
        name: str,
        field: str,
        project_id: str | None = None,
        visibility: str = "private",
    ) -> dict:
        ts = self._now()
        cid = self._insert(
            "INSERT INTO kb_collections "
            "(tenant_id,project_id,name,field,visibility,created_at,updated_at,version) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (tenant_id, project_id, name, field, visibility, ts, ts, 1),
            "kb_collections",
            tenant_id,
        )
        return self.get_collection(tenant_id, cid)

    def get_collection(self, tenant_id: str, collection_id: int) -> dict | None:
        rows = self.db.query(
            "SELECT * FROM kb_collections WHERE id=? AND tenant_id=?",
            (collection_id, tenant_id),
        )
        return _decode(rows[0]) if rows else None

    def list_collections(
        self,
        tenant_id: str,
        project_id: str | None = None,
        limit: int = 50,
        cursor: int = 0,
    ) -> dict:
        lim = _bump_limit(limit)
        where = "tenant_id=? AND id>?"
        params: list[Any] = [tenant_id, cursor]
        if project_id is not None:
            where += " AND project_id=?"
            params.append(project_id)
        params.append(lim)
        rows = self.db.query(
            "SELECT * FROM kb_collections WHERE " + where +
            " ORDER BY id ASC LIMIT ?",
            tuple(params),
        )
        items = [_decode(r) for r in rows]
        next_cursor = items[-1]["id"] if len(items) == lim else None
        return {"items": items, "next_cursor": next_cursor}

    def update_collection(self, tenant_id: str, collection_id: int, **fields) -> dict:
        """乐观锁更新。调用方须在 fields 里带 version（或 expected_version）
        作为期望版本；不带或与当前版本不符均抛 ValueError("version conflict")。"""
        fields = dict(fields)
        expected = fields.pop("version", None)
        if expected is None:
            expected = fields.pop("expected_version", None)
        if expected is None:
            raise ValueError("version conflict")

        current = self._collection_or_raise(tenant_id, collection_id)
        if int(current["version"]) != int(expected):
            raise ValueError("version conflict")

        sets, params = [], []
        for col in _COLLECTION_UPDATABLE:
            if col in fields:
                sets.append(col + "=?")
                params.append(fields[col])
        new_version = int(current["version"]) + 1
        ts = self._now()
        sets += ["version=?", "updated_at=?"]
        params += [new_version, ts, collection_id, tenant_id, expected]
        rc = self.db.execute(
            "UPDATE kb_collections SET " + ", ".join(sets) +
            " WHERE id=? AND tenant_id=? AND version=?",
            tuple(params),
        )
        if not rc:
            raise ValueError("version conflict")
        return self.get_collection(tenant_id, collection_id)

    def delete_collection(self, tenant_id: str, collection_id: int) -> bool:
        if self.get_collection(tenant_id, collection_id) is None:
            return False
        with self.db.transaction():
            item_rows = self.db.query(
                "SELECT id FROM kb_items WHERE tenant_id=? AND collection_id=?",
                (tenant_id, collection_id),
            )
            item_ids = [r["id"] for r in item_rows]
            if item_ids:
                marks = ",".join("?" for _ in item_ids)
                self.db.execute(
                    "DELETE FROM kb_item_versions WHERE tenant_id=? AND item_id IN (" +
                    marks + ")",
                    (tenant_id, *item_ids),
                )
            self.db.execute(
                "DELETE FROM kb_items WHERE tenant_id=? AND collection_id=?",
                (tenant_id, collection_id),
            )
            self.db.execute(
                "DELETE FROM kb_permissions WHERE tenant_id=? AND collection_id=?",
                (tenant_id, collection_id),
            )
            self.db.execute(
                "DELETE FROM kb_collections WHERE id=? AND tenant_id=?",
                (collection_id, tenant_id),
            )
        return True

    # ------------------------------------------------------------------
    # 条目
    # ------------------------------------------------------------------
    def create_item(
        self,
        tenant_id: str,
        collection_id: int,
        kind: str,
        title: str,
        content: dict,
        source_ref: str | None = None,
        subject_tags: list | None = None,
        changed_by: str = "system",
    ) -> dict:
        if not isinstance(content, dict):
            raise ValueError("content must be a dict")
        self._collection_or_raise(tenant_id, collection_id)
        ts = self._now()
        cj = json.dumps(content, ensure_ascii=False, sort_keys=True)
        with self.db.transaction():
            iid = self._insert(
                "INSERT INTO kb_items "
                "(tenant_id,collection_id,kind,title,content_json,source_ref,"
                "subject_tags,version,deleted_at,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    tenant_id, collection_id, kind, title, cj, source_ref,
                    json.dumps(subject_tags or [], ensure_ascii=False), 1,
                    None, ts, ts,
                ),
                "kb_items",
                tenant_id,
            )
            self.db.execute(
                "INSERT INTO kb_item_versions "
                "(tenant_id,item_id,version,content_json,change_note,changed_by,created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (tenant_id, iid, 1, cj, "created", changed_by, ts),
            )
        return self.get_item(tenant_id, iid)

    def get_item(self, tenant_id: str, item_id: int) -> dict | None:
        rows = self.db.query(
            "SELECT * FROM kb_items WHERE id=? AND tenant_id=?",
            (item_id, tenant_id),
        )
        return _decode(rows[0]) if rows else None

    def update_item(
        self,
        tenant_id: str,
        item_id: int,
        content: dict,
        expected_version: int,
        change_note: str = "",
        changed_by: str = "system",
    ) -> dict:
        if not isinstance(content, dict):
            raise ValueError("content must be a dict")
        current = self.get_item(tenant_id, item_id)
        if current is None:
            raise PermissionError("item not found or belongs to another tenant")
        if int(current["version"]) != int(expected_version):
            raise ValueError("version conflict")
        new_version = int(current["version"]) + 1
        ts = self._now()
        cj = json.dumps(content, ensure_ascii=False, sort_keys=True)
        with self.db.transaction():
            rc = self.db.execute(
                "UPDATE kb_items SET content_json=?, version=?, updated_at=? "
                "WHERE id=? AND tenant_id=? AND version=?",
                (cj, new_version, ts, item_id, tenant_id, expected_version),
            )
            if not rc:
                raise ValueError("version conflict")
            self.db.execute(
                "INSERT INTO kb_item_versions "
                "(tenant_id,item_id,version,content_json,change_note,changed_by,created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (tenant_id, item_id, new_version, cj, change_note, changed_by, ts),
            )
        return self.get_item(tenant_id, item_id)

    def delete_item(self, tenant_id: str, item_id: int) -> bool:
        if self.get_item(tenant_id, item_id) is None:
            return False
        ts = self._now()
        rc = self.db.execute(
            "UPDATE kb_items SET deleted_at=?, updated_at=? "
            "WHERE id=? AND tenant_id=? AND deleted_at IS NULL",
            (ts, ts, item_id, tenant_id),
        )
        return bool(rc)

    def list_items(
        self,
        tenant_id: str,
        collection_ids: list[int],
        limit: int = 50,
        cursor: int = 0,
    ) -> dict:
        """库间隔离：collection_ids 为空 -> 直接返回空列表；显式传了才跨库。
        WHERE tenant_id=? 保证即便传入其它租户的 collection_id 也查不到数据。"""
        ids = list(collection_ids or [])
        if not ids:
            return {"items": [], "next_cursor": None}
        lim = _bump_limit(limit)
        marks = ",".join("?" for _ in ids)
        params: tuple = (
            tenant_id, *ids, cursor, lim,
        )
        rows = self.db.query(
            "SELECT * FROM kb_items WHERE tenant_id=? AND collection_id IN (" +
            marks + ") AND id>? AND deleted_at IS NULL ORDER BY id ASC LIMIT ?",
            params,
        )
        items = [_decode(r) for r in rows]
        next_cursor = items[-1]["id"] if len(items) == lim else None
        return {"items": items, "next_cursor": next_cursor}

    def list_versions(self, tenant_id: str, item_id: int) -> list[dict]:
        if self.get_item(tenant_id, item_id) is None:
            return []
        rows = self.db.query(
            "SELECT * FROM kb_item_versions WHERE item_id=? AND tenant_id=? "
            "ORDER BY version ASC",
            (item_id, tenant_id),
        )
        return [_decode(r) for r in rows]

    def restore_version(
        self, tenant_id: str, item_id: int, version: int, changed_by: str
    ) -> dict:
        """恢复会生成新版本（当前 version+1），不覆盖任何历史快照。"""
        current = self.get_item(tenant_id, item_id)
        if current is None:
            raise PermissionError("item not found or belongs to another tenant")
        snap = self.db.query(
            "SELECT * FROM kb_item_versions "
            "WHERE item_id=? AND tenant_id=? AND version=?",
            (item_id, tenant_id, version),
        )
        if not snap:
            raise ValueError("version not found")
        content = _jloads(snap[0]["content_json"], {})
        cj = json.dumps(content, ensure_ascii=False, sort_keys=True)
        new_version = int(current["version"]) + 1
        ts = self._now()
        with self.db.transaction():
            rc = self.db.execute(
                "UPDATE kb_items SET content_json=?, version=?, updated_at=? "
                "WHERE id=? AND tenant_id=? AND version=?",
                (cj, new_version, ts, item_id, tenant_id, current["version"]),
            )
            if not rc:
                raise ValueError("version conflict")
            self.db.execute(
                "INSERT INTO kb_item_versions "
                "(tenant_id,item_id,version,content_json,change_note,changed_by,created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    tenant_id, item_id, new_version, cj,
                    "restore v" + str(version), changed_by, ts,
                ),
            )
        return self.get_item(tenant_id, item_id)

    # ------------------------------------------------------------------
    # 权限
    # ------------------------------------------------------------------
    def set_permission(
        self,
        tenant_id: str,
        collection_id: int,
        subject_id: str,
        role: str,
        granted_by: str,
    ) -> dict:
        if role not in ROLE_RANK:
            raise ValueError("invalid role")
        self._collection_or_raise(tenant_id, collection_id)
        ts = self._now()
        existing = self.db.query(
            "SELECT id FROM kb_permissions "
            "WHERE tenant_id=? AND collection_id=? AND subject_id=?",
            (tenant_id, collection_id, subject_id),
        )
        if existing:
            pid = existing[0]["id"]
            self.db.execute(
                "UPDATE kb_permissions SET role=?, granted_by=?, created_at=? "
                "WHERE id=? AND tenant_id=?",
                (role, granted_by, ts, pid, tenant_id),
            )
        else:
            pid = self._insert(
                "INSERT INTO kb_permissions "
                "(tenant_id,collection_id,subject_id,role,granted_by,created_at) "
                "VALUES (?,?,?,?,?,?)",
                (tenant_id, collection_id, subject_id, role, granted_by, ts),
                "kb_permissions",
                tenant_id,
            )
        rows = self.db.query(
            "SELECT * FROM kb_permissions WHERE id=? AND tenant_id=?",
            (pid, tenant_id),
        )
        return _decode(rows[0])

    def check_permission(
        self,
        tenant_id: str,
        collection_id: int,
        subject_id: str,
        required_role: str = "reader",
    ) -> bool:
        req = ROLE_RANK.get(required_role)
        if req is None:
            raise ValueError("invalid role")
        if self.get_collection(tenant_id, collection_id) is None:
            return False
        rows = self.db.query(
            "SELECT role FROM kb_permissions "
            "WHERE tenant_id=? AND collection_id=? AND subject_id=?",
            (tenant_id, collection_id, subject_id),
        )
        if not rows:
            return False
        return ROLE_RANK.get(rows[0]["role"], 0) >= req
