"""A7 记忆适配器自测（内存 sqlite3，纯标准库，无外部依赖）。

运行：``python kb/memory/_selftest_context.py``

用内存 sqlite3 造 db + 建 memory_items 表（按 memory.md §1 的 16 业务列），
插入 5 类数据：正常 finding、consent missing 的受试数据(restricted=1)、
已过期条目、superseded 条目、expires_at NULL 的长期记忆。验证：

1. ``iter_candidates`` 只返回「正常 + 长期记忆」，排除 受限 / 过期 / superseded；
2. ``filter_for_context`` 二次过滤拦掉受限条目且 audit 被调用（含 A3 漏标兜底）；
3. ``assert_not_restricted`` 对受限条目抛 PermissionError；
4. ``normalize_hash`` 对 key 顺序不同的等价 JSON 产生同一 hash。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

try:  # 让中文输出在 Windows 控制台/捕获管道下稳定为 UTF-8
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, ValueError):
    pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import context_filter as ma

TENANT = "tenant-alpha"


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class DuckDB:
    """鸭子类型 db，接口同 A3 ``apps/api/db.py``：``query(sql, params)`` / ``now()``。"""

    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE memory_items (
                id INTEGER PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                namespace TEXT NOT NULL,
                ns_id TEXT NOT NULL,
                key TEXT NOT NULL,
                memory_type TEXT NOT NULL,
                status TEXT NOT NULL,
                value_json TEXT,
                content_hash TEXT,
                source_run_id TEXT,
                sensitivity TEXT NOT NULL DEFAULT 'internal',
                ethics_approval_id TEXT,
                consent_status TEXT NOT NULL DEFAULT 'not_required',
                restricted INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                expires_at TEXT,
                UNIQUE (tenant_id, namespace, ns_id, key)
            );
            """
        )

    def query(self, sql: str, params: tuple | list = ()) -> list[dict]:
        cur = self.conn.execute(sql, tuple(params))
        return [dict(r) for r in cur.fetchall()]

    def now(self) -> str:
        return iso(datetime.now(timezone.utc))

    def insert(self, **row: object) -> None:
        # 列名来自内部构造的 row 字典（非外部输入），值全部参数化。
        cols = ", ".join(row.keys())
        placeholders = ", ".join("?" for _ in row)
        self.conn.execute(
            f"INSERT INTO memory_items ({cols}) VALUES ({placeholders})",
            tuple(row.values()),
        )
        self.conn.commit()


def build_rows(now: datetime) -> list[dict]:
    future = iso(now + timedelta(days=1))
    past = iso(now - timedelta(days=1))
    created = iso(now - timedelta(days=2))
    base = dict(
        tenant_id=TENANT,
        created_at=created,
        updated_at=created,
        sensitivity="internal",
        ethics_approval_id=None,
        consent_status="not_required",
        restricted=0,
        content_hash="placeholder",
        source_run_id="run-0001",
        expires_at=None,
    )
    rows: list[dict] = []

    # 1) 正常 finding（thread 级，短 TTL 未过期）
    rows.append(dict(
        base,
        namespace="thread", ns_id="run-0001", key="finding/arrhenius",
        memory_type="finding", status="verified",
        value_json=json.dumps({
            "claim": "活化能随温度线性上升",
            "evidence_ids": ["E1", "E2"],
            "verdict": "supports", "confidence": 0.91,
            "source_refs": ["doi:10.1000/abc"],
        }, ensure_ascii=False),
        expires_at=future,
    ))

    # 2) consent missing 的受试数据（强制 restricted=1，value 命中 subject/interview 键）
    rows.append(dict(
        base,
        namespace="project", ns_id="proj-9", key="subject/interview_p03",
        memory_type="finding", status="verified",
        value_json=json.dumps({
            "claim": "受访者 P03 同意度低",
            "subject_id": "P03",
            "interview_transcript": "（原始访谈记录）",
            "evidence_ids": [], "verdict": "unrelated",
            "confidence": 0.8, "source_refs": [],
        }, ensure_ascii=False),
        consent_status="missing", ethics_approval_id=None, restricted=1,
    ))

    # 3) 已过期条目
    rows.append(dict(
        base,
        namespace="thread", ns_id="run-0001", key="constraint/budget",
        memory_type="constraint", status="verified",
        value_json=json.dumps({
            "key": "budget", "value": 100, "unit": "CNY",
            "applies_to_stages": ["compute"], "hard": True,
        }, ensure_ascii=False),
        expires_at=past,
    ))

    # 4) superseded 条目
    rows.append(dict(
        base,
        namespace="thread", ns_id="run-0001", key="preference/plot_style",
        memory_type="preference", status="superseded",
        value_json=json.dumps({
            "preferred": "seaborn", "alternatives": ["ggplot"],
            "strength": 0.6, "domain": "plot",
        }, ensure_ascii=False),
    ))

    # 5) expires_at NULL 的长期记忆（user 级，默认不过期）
    rows.append(dict(
        base,
        namespace="user", ns_id="user-7", key="preference/citation_style",
        memory_type="preference", status="verified",
        value_json=json.dumps({
            "preferred": "GB/T 7714-2015", "alternatives": ["APA7"],
            "strength": 0.95, "domain": "citation",
        }, ensure_ascii=False),
    ))
    return rows


def main() -> int:
    now = datetime.now(timezone.utc)
    db = DuckDB()
    rows = build_rows(now)
    for r in rows:
        r["content_hash"] = ma.normalize_hash(r["value_json"])
        db.insert(**r)

    print("=" * 72)
    print("A7 · _selftest_memory.py  (db=sqlite3 :memory:, 鸭子类型同 A3)")
    print("=" * 72)
    print(f"插入 {len(rows)} 条：正常finding / 受试数据(restricted=1) / 过期 / superseded / 长期记忆")
    print()

    ok = True

    def check(name: str, cond: bool, detail: str = "") -> bool:
        nonlocal ok
        ok = ok and bool(cond)
        suffix = f" -> {detail}" if detail else ""
        print(f"  [{'PASS' if cond else 'FAIL'}] {name}{suffix}")
        return bool(cond)

    namespaces = ["user", "project", "thread"]
    ns_ids = ["user-7", "proj-9", "run-0001"]

    # ---- 1) iter_candidates ----
    print("[1] iter_candidates 过滤（restricted=0 / 未过期 / status 合法）")
    cands = ma.iter_candidates(db, TENANT, namespaces, ns_ids)
    keys = sorted(c["key"] for c in cands)
    print(f"    返回 {len(cands)} 条: {keys}")
    check("只返回 正常finding + 长期记忆（2 条）", len(cands) == 2, f"count={len(cands)}")
    check("含 finding/arrhenius（thread 短 TTL 未过期）", "finding/arrhenius" in keys)
    check("含 preference/citation_style（expires_at NULL 长期记忆）", "preference/citation_style" in keys)
    check("不含受限 subject/interview_p03", "subject/interview_p03" not in keys)
    check("不含过期 constraint/budget", "constraint/budget" not in keys)
    check("不含 superseded preference/plot_style", "preference/plot_style" not in keys)
    print()

    # ---- 2) filter_for_context（模拟 A3 iter_for_context 漏过 restricted）----
    print("[2] filter_for_context 二次过滤（模拟 A3 漏过受限条目）")
    leaked = db.query("SELECT * FROM memory_items WHERE tenant_id=?", (TENANT,))  # 故意不过滤
    audit_calls: list[tuple] = []

    def audit(tenant_id, action, detail):
        audit_calls.append((tenant_id, action, detail))

    safe = ma.filter_for_context(leaked, audit=audit)
    safe_keys = sorted(c["key"] for c in safe)
    print(f"    输入 {len(leaked)} 条（含 A3 漏过的受限条目）-> 输出 {len(safe)} 条")
    print(f"    audit 被调用 {len(audit_calls)} 次")
    check("受限条目被移除", "subject/interview_p03" not in safe_keys)
    check("audit 至少被调用 1 次", len(audit_calls) >= 1)
    check("audit action == memory.restricted_blocked",
          len(audit_calls) >= 1 and all(c[1] == "memory.restricted_blocked" for c in audit_calls))
    check("audit tenant_id 正确", len(audit_calls) >= 1 and all(c[0] == TENANT for c in audit_calls))
    check("审计 detail 不含 value_json 原文（防受试数据二次泄露）",
          len(audit_calls) >= 1 and all("value_json" not in c[2] for c in audit_calls))

    # 兜底：A3 漏标 restricted=0，但 value 命中受试键 + 无伦理批件 -> 仍须拦
    mislabeled = dict(
        tenant_id=TENANT, namespace="project", ns_id="proj-9",
        key="subject/mislabeled", memory_type="finding", status="verified",
        value_json=json.dumps({
            "claim": "田野访谈原始记录",
            "field_interview_notes": "（未登记批件）",
            "subject_id": "P09",
        }, ensure_ascii=False),
        consent_status="not_required", ethics_approval_id=None, restricted=0,
    )
    audit_calls2: list[tuple] = []
    safe2 = ma.filter_for_context([mislabeled],
                                  audit=lambda t, a, d: audit_calls2.append((t, a, d)))
    check("A3 漏标(restricted=0)但命中红线仍被拦", len(safe2) == 0)
    check("漏标兜底同样触发审计", len(audit_calls2) == 1)

    # 二次过滤对已过滤结果幂等（无副作用）
    safe_again = ma.filter_for_context(cands, audit=audit)
    check("对 iter_candidates 结果再次过滤幂等（无副作用）", len(safe_again) == len(cands))
    print()

    # ---- 3) assert_not_restricted ----
    print("[3] assert_not_restricted 显式断言（导出/写作链路）")
    restricted_row = next(r for r in leaked if r["key"] == "subject/interview_p03")
    try:
        ma.assert_not_restricted(restricted_row)
        check("受限条目抛 PermissionError", False, "未抛异常")
    except PermissionError as e:
        check("受限条目抛 PermissionError", True, str(e)[:56] + "...")
    normal_row = next(r for r in leaked if r["key"] == "finding/arrhenius")
    try:
        ma.assert_not_restricted(normal_row)
        check("正常条目不抛异常", True)
    except PermissionError:
        check("正常条目不抛异常", False)
    print()

    # ---- 4) normalize_hash ----
    print("[4] normalize_hash 规范化（sort_keys + 紧凑分隔）")
    a = '{"b": 2, "a": 1, "nested": {"z": 3, "y": 4}}'
    b = '{"nested": {"y": 4, "z": 3}, "a": 1, "b": 2}'
    c = '{"b": 2, "a": 999, "nested": {"z": 3, "y": 4}}'
    ha, hb, hc = ma.normalize_hash(a), ma.normalize_hash(b), ma.normalize_hash(c)
    print(f"    hash(a)={ha[:16]}...  hash(b)={hb[:16]}...  hash(c)={hc[:16]}...")
    check("key 顺序不同的等价 JSON -> 同一 hash", ha == hb)
    check("内容不同 -> 不同 hash", ha != hc)
    check("hash 为 64 位 sha256 hex",
          len(ha) == 64 and all(ch in "0123456789abcdef" for ch in ha))
    print()

    print("=" * 72)
    print("结果：ALL PASS" if ok else "结果：FAILED")
    print("=" * 72)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
