"""KB / 文献 / 引用 / 导出 / 记忆 模块自测（内存 sqlite3，无需任何第三方包）。

运行：
    cd D:/workbuddy2/2026-11-05-23-51-36/sciagent
    python kb/service/_selftest.py

说明：脚本中的文献条目均为 **fixture 示例数据**（非真实文献），仅用于验证
渲染 / 去重 / 撤稿 / 解析逻辑；代码不联网、不伪造真实文献数据。
"""
from __future__ import annotations

import os
import sys
from contextlib import contextmanager
from datetime import datetime, timezone

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
# 脚本目录里有 kb.py，若留在 sys.path 会与 kb 命名空间包冲突，必须移除
while _HERE in sys.path:
    sys.path.remove(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, ValueError):
    pass

import sqlite3

from kb.service import (
    KB_SCHEMA_SQL, LITERATURE_SCHEMA_SQL, CITATION_SCHEMA_SQL, EXPORT_SCHEMA_SQL,
    KBService, LiteratureService, CitationService, ExportService,
)
from kb.memory import MEMORY_SCHEMA_SQL, MemoryService
from kb.memory.store import scrub

PASS = 0
FAIL = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print("[PASS] " + label)
    else:
        FAIL += 1
        print("[FAIL] " + label + (" | " + str(detail) if detail else ""))


class MemoryDB:
    """满足 A3 db 鸭子接口的极简内存 sqlite3 实现。"""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.conn.row_factory = sqlite3.Row

    def query(self, sql, params=()):
        cur = self.conn.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]

    def execute(self, sql, params=()):
        cur = self.conn.execute(sql, params)
        if sql.lstrip().upper().startswith("INSERT"):
            return cur.lastrowid
        return cur.rowcount

    def scalar(self, sql, params=()):
        cur = self.conn.execute(sql, params)
        row = cur.fetchone()
        return row[0] if row else None

    @contextmanager
    def transaction(self):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def now(self):
        return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def main() -> int:
    db = MemoryDB()
    ddl = (
        KB_SCHEMA_SQL + LITERATURE_SCHEMA_SQL + CITATION_SCHEMA_SQL
        + EXPORT_SCHEMA_SQL + MEMORY_SCHEMA_SQL
    )
    for stmt in ddl:
        db.execute(stmt, ())
    tables = [
        r["name"] for r in db.query(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
    ]
    print("=== 0. 建表 ===")
    print("tables =", tables)
    check("建表数量 = 9", len(tables) == 9, str(len(tables)))

    T1, T2 = "tenant-A", "tenant-B"

    # ------------------------------------------------------------------
    print("\n=== 1. KB：集合 / 版本乐观锁 / 快照 / 库间隔离 / 权限 ===")
    kb = KBService(db)
    c1 = kb.create_collection(T1, "物理文献库", "physics", project_id="p1")
    c2 = kb.create_collection(T1, "化学文献库", "chemistry")
    print("collection c1 =", {k: c1[k] for k in ("id", "name", "field", "visibility", "version")})
    check("跨租户 get_collection 返回 None", kb.get_collection(T2, c1["id"]) is None)

    up = kb.update_collection(T1, c1["id"], name="物理文献库v2", version=c1["version"])
    check("集合乐观锁 version 递增到 2", up["version"] == 2, str(up["version"]))
    try:
        kb.update_collection(T1, c1["id"], name="x", version=c1["version"])
        check("集合旧版本写入抛 version conflict", False)
    except ValueError as e:
        check("集合旧版本写入抛 version conflict", str(e) == "version conflict", str(e))

    it = kb.create_item(
        T1, c1["id"], "note", "量子纠缠笔记",
        {"claim": "实验结果汇总", "n": 1}, subject_tags=["quantum", "note"],
    )
    check("create_item version = 1", it["version"] == 1, str(it["version"]))
    it2 = kb.update_item(
        T1, it["id"], {"claim": "修订后的结论", "n": 2},
        expected_version=1, change_note="修订", changed_by="alice",
    )
    check("update_item version = 2", it2["version"] == 2, str(it2["version"]))
    try:
        kb.update_item(T1, it["id"], {"x": 3}, 1)
        check("条目版本冲突抛 version conflict", False)
    except ValueError as e:
        check("条目版本冲突抛 version conflict", str(e) == "version conflict", str(e))
    vers = kb.list_versions(T1, it["id"])
    check("版本快照数 = 2", len(vers) == 2, str(len(vers)))
    restored = kb.restore_version(T1, it["id"], 1, changed_by="bob")
    check("restore 生成新版本 v3", restored["version"] == 3, str(restored["version"]))
    check("restore 不覆盖历史（快照变 3 条）", len(kb.list_versions(T1, it["id"])) == 3)
    check("restore 内容还原为 v1", restored["content_json"] == {"claim": "实验结果汇总", "n": 1})

    empty = kb.list_items(T1, [])
    check("空 collection_ids 返回空列表", empty["items"] == [] and empty["next_cursor"] is None)
    check("显式传 collection_ids 才返回条目", len(kb.list_items(T1, [c1["id"]])["items"]) == 1)
    check("跨租户 list_items 为空", kb.list_items(T2, [c1["id"]])["items"] == [])

    kb.set_permission(T1, c1["id"], "u1", "writer", "admin")
    check("check_permission(reader) = True", kb.check_permission(T1, c1["id"], "u1", "reader") is True)
    check("check_permission(owner) = False", kb.check_permission(T1, c1["id"], "u1", "owner") is False)
    check("未授权 subject = False", kb.check_permission(T1, c1["id"], "u2") is False)
    check("delete_item 软删 = True", kb.delete_item(T1, it["id"]) is True)
    check("软删后列表为空", kb.list_items(T1, [c1["id"]])["items"] == [])
    check("跨租户 delete_item = False", kb.delete_item(T2, it["id"]) is False)
    check("delete_collection = True", kb.delete_collection(T1, c2["id"]) is True)

    # ------------------------------------------------------------------
    print("\n=== 2. 文献：DOI 归一去重 / 红线 / 撤稿 / 合并 / 来源 ===")
    lit = LiteratureService(db)
    w1 = lit.add_work(
        T1, "10.48550/arXiv.1706.03762", "Attention Is All You Need",
        authors=["Ashish Vaswani", "Noam Shazeer", "Niki Parmar", "Jakob Uszkoreit"],
        year=2017, venue="NeurIPS",
        canonical_url="https://arxiv.org/abs/1706.03762",
        source={"source_id": "arxiv", "source_url": "https://arxiv.org/abs/1706.03762",
                "canonical_url": "https://arxiv.org/abs/1706.03762", "license": "arXiv"},
    )
    w2 = lit.add_work(
        T1, " 10.48550/ARXIV.1706.03762 ", "同名重复",
        canonical_url="https://arxiv.org/abs/1706.03762",
    )
    check("DOI 归一去重返回既有记录", w1["id"] == w2["id"], f"{w1['id']} vs {w2['id']}")
    try:
        lit.add_work(T1, "10.9999/no-source", "自由文本条目")
        check("无 canonical_url/source 抛 ValueError", False)
    except ValueError as e:
        check("无 canonical_url/source 抛 ValueError", True, str(e))
    r = lit.mark_retracted(T1, w1["id"], True)
    check("撤稿标记 retracted = 1", int(r["retracted"]) == 1, str(r["retracted"]))
    check("来源登记 >= 1", len(lit.list_sources(T1, w1["id"])) >= 1)

    m1 = lit.add_work(
        T1, "", "No DOI Work 1", canonical_url="https://example.org/m1",
        source={"source_id": "conn-m1", "source_url": "https://example.org/m1",
                "canonical_url": "https://example.org/m1"},
    )
    m2 = lit.add_work(
        T1, "", "No DOI Work 2", canonical_url="https://example.org/m2",
        source={"source_id": "conn-m2", "source_url": "https://example.org/m2",
                "canonical_url": "https://example.org/m2"},
    )
    check("无 DOI 两条不同 id", m1["id"] != m2["id"])
    mres = lit.merge_works(T1, m1["id"], m2["id"])
    print("merge result =", mres)
    check("merge status = merged", mres["status"] == "merged")
    check("merge 后 get_work(merge_id) = None", lit.get_work(T1, m2["id"]) is None)
    check("merge sources_moved >= 1", mres["sources_moved"] >= 1)
    d1 = lit.add_work(T1, "10.1111/aaa", "A", canonical_url="https://e.org/a", source="s")
    d2 = lit.add_work(T1, "10.2222/bbb", "B", canonical_url="https://e.org/b", source="s")
    try:
        lit.merge_works(T1, d1["id"], d2["id"])
        check("不同 doi_norm 合并抛 ValueError", False)
    except ValueError as e:
        check("不同 doi_norm 合并抛 ValueError", True, str(e))

    # ------------------------------------------------------------------
    print("\n=== 3. 引用：8 种样式（以下均为 fixture 示例数据，非真实文献）===")
    cit = CitationService(db)
    WORK_FIX = {
        "title": "Attention Is All You Need",
        "authors": ["Ashish Vaswani", "Noam Shazeer", "Niki Parmar", "Jakob Uszkoreit"],
        "year": 2017,
        "venue": "Advances in Neural Information Processing Systems",
        "volume": "30", "issue": "12", "pages": "5998-6008",
        "doi_norm": "10.48550/arxiv.1706.03762",
        "retracted": False,
    }
    styles = list(CitationService.available_styles())
    print("available_styles =", len(styles), "种")
    check("available_styles >= 8", len(styles) >= 8)
    rendered_all = []
    for s in styles:
        line = cit.render(s["id"], [WORK_FIX])[0]
        rendered_all.append(line)
        print(f"  [{s['id']}] {line}")
    check("8 种样式渲染互不相同", len(set(rendered_all)) == len(styles), str(len(set(rendered_all))))

    ret = dict(WORK_FIX, retracted=True)
    check("撤稿 work 追加 [撤稿]", "[撤稿]" in cit.render("gb7714-2015", [ret])[0])
    check("英文 locale 追加 [RETRACTED]", "[RETRACTED]" in cit.render("apa7", [ret], locale="en-US")[0])
    many = dict(WORK_FIX, authors=[f"Author {i} Last{i}" for i in range(1, 9)])
    check("GB 作者截断：前 3 名 + 等", "等" in cit.render("gb7714-2015", [many])[0])
    check("APA 作者截断：>6 名 + et al.", "et al." in cit.render("apa7", [many])[0])
    try:
        cit.render("gb7714-2015", ["这是自由文本，不是结构化 work"])
        check("自由文本条目被拒", False)
    except ValueError:
        check("自由文本条目被拒", True)

    cands = cit.resolve(db, T1, "Vaswani 2017 Attention")
    print("resolve('Vaswani 2017 Attention') ->", [(c["id"], c["confidence"], c["match_reasons"]) for c in cands])
    check("resolve 返回带 confidence 的候选", len(cands) >= 1 and 0 < cands[0]["confidence"] <= 1)
    check("resolve 无结果返回 []", cit.resolve(db, T1, "zzzz-no-match-xyz") == [])
    doi_cands = cit.resolve(db, T1, "10.48550/arxiv.1706.03762")
    check("DOI 线索命中候选", len(doi_cands) >= 1)
    check("撤稿候选带可解释降权原因",
          any("retracted_downweighted" in c["match_reasons"] for c in doi_cands))
    saved = cit.render_and_save(db, T1, "run-1", [w1["id"], d1["id"]], "gb7714-2015")
    check("render_and_save 写 2 条", len(saved) == 2, str(len(saved)))
    check("original_text 保存原文题名", saved[0]["original_text"] == w1["title"])
    check("撤稿条目 rendered 含 [撤稿]", "[撤稿]" in saved[0]["rendered"])
    cit_rows = db.query("SELECT * FROM citations WHERE tenant_id=? AND run_id=?", (T1, "run-1"))
    check("citations 表落库 2 条", len(cit_rows) == 2, str(len(cit_rows)))

    # ------------------------------------------------------------------
    print("\n=== 4. 导出：一律异步 queued ===")
    exp = ExportService(db)
    r = exp.submit(T1, "docx", {"run_id": "run-1", "sections": ["intro"]})
    print("submit ->", r)
    check("submit 返回 {job_id, status:queued}", r["status"] == "queued" and r["job_id"].startswith("exp_"))
    g = exp.get(T1, r["job_id"])
    check("get 查得到且 format 正确", g is not None and g["format"] == "docx")
    check("跨租户 get 返回 None", exp.get(T2, r["job_id"]) is None)
    try:
        exp.submit(T1, "exe", {})
        check("不支持格式抛 ValueError", False)
    except ValueError:
        check("不支持格式抛 ValueError", True)
    calls = []

    def fake_submit(kind, params):
        calls.append((kind, params))
        return "job-from-queue-001"

    r2 = ExportService(db, submit_job=fake_submit).submit(T1, "pdf", {"x": 1})
    check("注入 submit_job 使用其返回的 job_id", r2["job_id"] == "job-from-queue-001")
    check("submit_job kind = export", calls and calls[0][0] == "export", str(calls))

    # ------------------------------------------------------------------
    print("\n=== 5. 记忆（A7 最终字段集）：合规拦截 / 查重冲突 / TTL / 脱敏 ===")
    audit_calls = []

    def audit_cb(tenant_id, action, actor, target_type, target_id, reason):
        audit_calls.append((tenant_id, action, actor, target_type, target_id, reason))

    mem = MemoryService(audit=audit_cb)
    RUN = "run-selftest-1"

    m1 = mem.put(db, T1, "user", "u-1", "pref", {"theme": "dark", "lang": "zh"},
                 memory_type="preference", status="verified", source_run_id=RUN)
    check("put/get 正常", mem.get(db, T1, "user", "u-1", "pref")["value"]["theme"] == "dark")
    check("put 返回含 restricted 布尔", m1["restricted"] is False)
    check("user 级默认 expires_at 为 NULL", m1["expires_at"] is None)
    check("content_hash 为 64 位 sha256", len(m1["content_hash"]) == 64)
    check("memory_type/status/consent_status 落库",
          m1["memory_type"] == "preference" and m1["status"] == "verified"
          and m1["consent_status"] == "not_required")
    check("source_run_id 落库", m1["source_run_id"] == RUN)

    idem = mem.put(db, T1, "user", "u-1", "pref", {"theme": "dark", "lang": "zh"},
                   memory_type="preference", status="verified", source_run_id=RUN)
    check("同 content_hash 幂等返回既有（不更新 updated_at）",
          idem["id"] == m1["id"] and idem["updated_at"] == m1["updated_at"])
    try:
        mem.put(db, T1, "user", "u-1", "pref", {"theme": "light"}, source_run_id=RUN)
        check("不同内容二次 put 抛 content conflict", False)
    except ValueError as e:
        check("不同内容二次 put 抛 content conflict", str(e) == "content conflict", str(e))
    try:
        mem.put(db, T1, "user", "u-1", "bad", "string-not-dict", source_run_id=RUN)
        check("非 dict value 抛 ValueError", False)
    except ValueError:
        check("非 dict value 抛 ValueError", True)
    try:
        mem.put(db, T1, "global", "x", "k", {}, source_run_id=RUN)
        check("非法 namespace 抛 ValueError", False)
    except ValueError:
        check("非法 namespace 抛 ValueError", True)
    try:
        mem.put(db, T1, "user", "u-1", "no-run", {"x": 1})
        check("缺 source_run_id 被拒（签名强制）", False)
    except TypeError:
        check("缺 source_run_id 被拒（签名强制）", True)

    pii = {
        "email": "alice@example.com", "phone": "13800000000",
        "api_key": "sk-xxx", "nested": {"password": "p", "note": "ok"},
    }
    mem.put(db, T1, "user", "u-1", "pii", pii, sensitivity="sensitive", source_run_id=RUN)
    check("scrub 不修改入参", pii["email"] == "alice@example.com")
    got = mem.get(db, T1, "user", "u-1", "pii")
    check("读取 sensitive 脱敏 email/phone",
          got["value"]["email"] == "***REDACTED***" and got["value"]["phone"] == "***REDACTED***")
    check("保留键名与嵌套非敏感值",
          got["value"]["nested"]["note"] == "ok" and got["value"]["nested"]["password"] == "***REDACTED***")
    extra = {"subject_name": "张三", "subject_id": "S-001", "geo_lat": 31.2,
             "site_coordinate": "E121/N31", "full_name": "王五", "note": "ok"}
    sx = scrub(extra)
    check("A7 新增科研敏感键脱敏",
          sx["subject_name"] == "***REDACTED***" and sx["subject_id"] == "***REDACTED***"
          and sx["geo_lat"] == "***REDACTED***" and sx["site_coordinate"] == "***REDACTED***"
          and sx["full_name"] == "***REDACTED***" and sx["note"] == "ok")
    check("scrub 不改入参（科研键）", extra["subject_name"] == "张三")

    # 合规红线 5：人类受试 + consent=missing + 无 ethics -> 强制 restricted
    human_val = {"subject_name": "张三", "interview_note": "田野记录", "score": 5}
    hm = mem.put(db, T1, "project", "p1", "trial", human_val,
                 memory_type="finding", status="verified",
                 source_run_id="run-9", consent_status="missing", actor="alice")
    check("人类受试 consent=missing 强制 restricted=1", hm["restricted"] is True)
    check("restricted 由规则强制（put 无该入参）", hm["sensitivity"] == "internal")
    check("restricted get 返回 None", mem.get(db, T1, "project", "p1", "trial") is None)
    ns_p1 = mem.list_namespace(db, T1, "project", "p1")
    check("restricted 不出现在 list_namespace", all(x["key"] != "trial" for x in ns_p1))
    ctx = mem.iter_for_context(db, T1, namespace="project", ns_id="p1")
    check("restricted 不出现在 iter_for_context", all(x["key"] != "trial" for x in ctx))
    check("audit 收到 memory.restricted_blocked",
          any(c[1] == "memory.restricted_blocked" for c in audit_calls))
    print("audit 回调样例 =", audit_calls[0] if audit_calls else None)
    hs2 = mem.put(db, T1, "project", "p1", "trial2", {"subject_id": "S2", "score": 7},
                  memory_type="finding", source_run_id="run-9",
                  consent_status="obtained", ethics_approval_id="IRB-2026-001")
    check("consent=obtained + ethics批件齐全 -> 不强制 restricted", hs2["restricted"] is False)

    mem.put(db, T1, "thread", "th-1", "tmp", {"v": 1}, source_run_id=RUN, ttl_seconds=0)
    check("TTL=0 立即过期 -> get 返回 None", mem.get(db, T1, "thread", "th-1", "tmp") is None)
    th = mem.put(db, T1, "thread", "th-1", "keep", {"v": 2}, source_run_id=RUN)
    check("thread 级默认短 TTL（expires_at 非空）", th["expires_at"] is not None)
    check("TTL 未过期可 get", mem.get(db, T1, "thread", "th-1", "keep") is not None)
    check("跨租户 get 记忆 = None", mem.get(db, T2, "user", "u-1", "pref") is None)

    ns = mem.list_namespace(db, T1, "user", "u-1")
    print("list_namespace(user,u-1) keys =", [(x["key"], x.get("redacted", False)) for x in ns])
    sens_meta = [x for x in ns if x["key"] == "pii"][0]
    check("list_namespace 敏感项不返回 value",
          "value" not in sens_meta and "value_json" not in sens_meta and sens_meta.get("redacted") is True)
    check("list_namespace 未过期项可见", any(x["key"] == "pref" for x in ns))
    typed = mem.list_namespace(db, T1, "user", "u-1", memory_type="preference")
    check("list_namespace memory_type 过滤", all(x["memory_type"] == "preference" for x in typed))

    sup = mem.supersede(db, T1, "user", "u-1", "pref", {"theme": "light", "lang": "zh"},
                        memory_type="preference", status="verified", source_run_id="run-2")
    check("supersede 后原 key 指向新内容",
          mem.get(db, T1, "user", "u-1", "pref")["value"]["theme"] == "light")
    arch = db.query("SELECT * FROM memory_items WHERE tenant_id=? AND status='superseded'", (T1,))
    check("supersede 后旧条仍在且 status=superseded",
          len(arch) == 1 and arch[0]["status"] == "superseded" and "dark" in arch[0]["value_json"])
    check("superseded 旧条被 list_namespace 过滤",
          all(x["key"] != arch[0]["key"] for x in mem.list_namespace(db, T1, "user", "u-1")))
    print("supersede 返回留痕 =", {"superseded_id": sup["superseded_id"], "superseded_key": sup["superseded_key"]})

    mem.put(db, T1, "thread", "th-2", "e1", {"a": 1}, source_run_id=RUN, ttl_seconds=0)
    mem.put(db, T1, "thread", "th-2", "e2", {"a": 2}, source_run_id=RUN, ttl_seconds=0)
    mem.put(db, T2, "thread", "th-2", "e3", {"a": 3}, source_run_id=RUN, ttl_seconds=0)
    n = mem.cleanup_expired(db)
    print("cleanup_expired ->", n, "行")
    check("cleanup_expired 删除过期行 >= 3", n >= 3, "删除数=" + str(n))
    check("expires_at=NULL 的 user 级记忆不被误删",
          mem.get(db, T1, "user", "u-1", "pref") is not None)
    check("delete 返回 True", mem.delete(db, T1, "user", "u-1", "pref") is True)
    check("delete 后 get = None", mem.get(db, T1, "user", "u-1", "pref") is None)

    print("\n=== 汇总 ===")
    print(f"PASS={PASS} FAIL={FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
