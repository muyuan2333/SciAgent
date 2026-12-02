"""文献服务：works / sources，DOI 归一去重、合并、撤稿标记。

红线（契约 §5.2）：
- 不接受手工自由文本条目：add_work 必须提供 canonical_url 或 source。
- doi_norm 归一为小写去空白；同一 (tenant_id, doi_norm) 重复返回既有记录。
  取舍：doi_norm 为空时无法按 DOI 判重，改按 (tenant_id, canonical_url)
  判重，避免把所有「无 DOI」条目误合并成一条。
- 译文不入库为引用源（引用渲染见 citation.py）。
- mark_retracted 供 RQ-06 检索结果降级使用。
"""
from __future__ import annotations

import json
from typing import Any

from .schema import _decode


def _norm_doi(doi: Any) -> str:
    return ("" if doi is None else str(doi)).strip().lower()


def _norm_year(year: Any) -> int | None:
    if year is None or year == "":
        return None
    try:
        return int(year)
    except (TypeError, ValueError):
        return None


def _source_as_dict(source: Any) -> dict:
    if isinstance(source, dict):
        return dict(source)
    if isinstance(source, str) and source.strip():
        return {
            "source_id": source.strip(),
            "source_url": source.strip(),
            "canonical_url": source.strip(),
        }
    return {}


class LiteratureService:
    def __init__(self, db):
        self.db = db

    def _now(self) -> str:
        return self.db.now()

    def _insert(self, sql: str, params: tuple, table: str, tenant_id: str) -> int:
        rid = self.db.execute(sql, params)
        if not isinstance(rid, int) or rid <= 0:
            rid = self.db.scalar(
                "SELECT MAX(id) FROM " + table + " WHERE tenant_id=?", (tenant_id,)
            )
        return int(rid)

    def _work_or_raise(self, tenant_id: str, work_id: int) -> dict:
        work = self.get_work(tenant_id, work_id)
        if work is None:
            raise PermissionError("work not found or belongs to another tenant")
        return work

    def add_work(
        self,
        tenant_id: str,
        doi_norm: str,
        title: str,
        authors: list | None = None,
        year: int | None = None,
        venue: str | None = None,
        license: str | None = None,
        canonical_url: str | None = None,
        retracted: bool = False,
        source: Any = None,
    ) -> dict:
        doi = _norm_doi(doi_norm)
        src = _source_as_dict(source)
        eff_canon = canonical_url or src.get("canonical_url")
        if not canonical_url and not source:
            raise ValueError(
                "canonical_url or source is required: free-text works are forbidden"
            )

        # 去重：有 DOI 按 DOI，无 DOI 按 canonical_url（见模块 docstring 取舍）
        if doi:
            existing = self.db.query(
                "SELECT * FROM works WHERE tenant_id=? AND doi_norm=?",
                (tenant_id, doi),
            )
        else:
            existing = self.db.query(
                "SELECT * FROM works WHERE tenant_id=? AND canonical_url=? "
                "AND (doi_norm='' OR doi_norm IS NULL)",
                (tenant_id, eff_canon),
            )
        if existing:
            return _decode(existing[0])

        ts = self._now()
        with self.db.transaction():
            wid = self._insert(
                "INSERT INTO works "
                "(tenant_id,doi_norm,title,authors_json,year,venue,retracted,"
                "license,canonical_url,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    tenant_id, doi, title,
                    json.dumps(authors or [], ensure_ascii=False),
                    _norm_year(year), venue, 1 if retracted else 0,
                    license, eff_canon, ts,
                ),
                "works",
                tenant_id,
            )
            # 登记来源溯源（connector 记录），不写自由文本条目
            if src or eff_canon:
                self.db.execute(
                    "INSERT INTO sources "
                    "(tenant_id,work_id,source_id,source_url,license,fetched_at,canonical_url) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (
                        tenant_id, wid,
                        src.get("source_id") or src.get("canonical_url") or "",
                        src.get("source_url") or src.get("canonical_url") or eff_canon or "",
                        src.get("license") or license,
                        ts,
                        src.get("canonical_url") or eff_canon,
                    ),
                )
        return self.get_work(tenant_id, wid)

    def get_work(self, tenant_id: str, work_id: int) -> dict | None:
        rows = self.db.query(
            "SELECT * FROM works WHERE id=? AND tenant_id=?",
            (work_id, tenant_id),
        )
        return _decode(rows[0]) if rows else None

    def get_works_for_render(self, tenant_id: str, work_ids: list[int]) -> list[dict]:
        """渲染的只读入口：按 id 列表取 works，缺 id 或跨租户直接返回 []（不抛）。"""
        ids = [int(i) for i in (work_ids or []) if str(i).strip()]
        if not ids:
            return []
        marks = ",".join("?" for _ in ids)
        rows = self.db.query(
            "SELECT * FROM works WHERE tenant_id=? AND id IN (" + marks + ")",
            (tenant_id, *ids),
        )
        return [_decode(r) for r in rows]


    def merge_works(self, tenant_id: str, keep_id: int, merge_id: int) -> dict:
        """DOI 归一后的版本合并：把 sources 指向 keep，删除被合并 work。
        doi_norm 不同的两条记录不允许合并。"""
        keep = self._work_or_raise(tenant_id, keep_id)
        merge = self._work_or_raise(tenant_id, merge_id)
        if keep_id == merge_id:
            return {
                "keep_id": keep_id, "merged_id": merge_id,
                "doi_norm": keep["doi_norm"], "sources_moved": 0,
                "status": "noop",
            }
        if (keep.get("doi_norm") or "") != (merge.get("doi_norm") or ""):
            raise ValueError("cannot merge works with different doi_norm")
        with self.db.transaction():
            moved = self.db.execute(
                "UPDATE sources SET work_id=? "
                "WHERE tenant_id=? AND work_id=?",
                (keep_id, tenant_id, merge_id),
            )
            if not isinstance(moved, int):
                moved = 0
            self.db.execute(
                "DELETE FROM works WHERE id=? AND tenant_id=?",
                (merge_id, tenant_id),
            )
        return {
            "keep_id": keep_id,
            "merged_id": merge_id,
            "doi_norm": keep["doi_norm"],
            "sources_moved": int(moved),
            "status": "merged",
        }

    def add_source(
        self,
        tenant_id: str,
        work_id: int,
        source_id: str,
        source_url: str,
        license: str,
        canonical_url: str,
    ) -> dict:
        self._work_or_raise(tenant_id, work_id)
        ts = self._now()
        sid = self._insert(
            "INSERT INTO sources "
            "(tenant_id,work_id,source_id,source_url,license,fetched_at,canonical_url) "
            "VALUES (?,?,?,?,?,?,?)",
            (tenant_id, work_id, source_id, source_url, license, ts, canonical_url),
            "sources",
            tenant_id,
        )
        rows = self.db.query(
            "SELECT * FROM sources WHERE id=? AND tenant_id=?", (sid, tenant_id)
        )
        return _decode(rows[0])

    def list_sources(self, tenant_id: str, work_id: int) -> list[dict]:
        if self.get_work(tenant_id, work_id) is None:
            return []
        rows = self.db.query(
            "SELECT * FROM sources WHERE tenant_id=? AND work_id=? ORDER BY id ASC",
            (tenant_id, work_id),
        )
        return [_decode(r) for r in rows]

    def mark_retracted(
        self, tenant_id: str, work_id: int, retracted: bool = True
    ) -> dict:
        self._work_or_raise(tenant_id, work_id)
        self.db.execute(
            "UPDATE works SET retracted=? WHERE id=? AND tenant_id=?",
            (1 if retracted else 0, work_id, tenant_id),
        )
        return self.get_work(tenant_id, work_id)
