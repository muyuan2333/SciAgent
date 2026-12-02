"""RQ-14 插件模块离线自测（无需网络、无需真实 Postgres）。

用内存 sqlite3 造极简 db（鸭子接口 query/execute/scalar/transaction/now），
覆盖：合法/非法 manifest 校验（含违规域名被拒）、OpenAPI 导入与风险分级、
热插拔、high 风险 HITL 拦截、限流、熔断降级、出网白名单、插件异常隔离。

运行：在 sciagent/ 目录下 ``python -m plugins._selftest``（或直接
``python plugins/_selftest.py``，脚本顶部已做 sys.path 兜底）。
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from plugins import (  # noqa: E402
    PluginManifest, validate_manifest, PLUGIN_SCHEMA_SQL,
    import_openapi, classify_risk, PluginRuntime, TOOL_RISK_LEVELS,
)

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    ok = bool(cond)
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    return ok


def expect_value_error(fn, contains: str | None = None):
    try:
        fn()
        return False, "未抛异常"
    except ValueError as e:
        msg = str(e)
        if contains and contains not in msg:
            return False, f"消息不含 '{contains}': {msg}"
        return True, msg
    except Exception as e:  # noqa: BLE001
        return False, f"抛了非 ValueError: {type(e).__name__}: {e}"


# --------------------------------------------------------------------------- db
class MemoryDB:
    """极简内存 sqlite3，模拟 A3 的 db 鸭子接口（不 import apps.api）。"""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row

    def query(self, sql, params=()):
        cur = self.conn.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]

    def execute(self, sql, params=()):
        cur = self.conn.execute(sql, params)
        self.conn.commit()
        return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

    def scalar(self, sql, params=()):
        rows = self.query(sql, params)
        return next(iter(rows[0].values())) if rows else None

    @contextmanager
    def transaction(self):
        with self.conn:
            yield self

    def now(self):
        return datetime.now(timezone.utc).isoformat()


def base_manifest(**overrides):
    m = {
        "id": "demo.search",
        "name": "Demo Search",
        "version": "1.0.0",
        "author": "a3-backend",
        "entry": {"type": "openapi", "url": "https://api.example.org/v1/search"},
        "permissions": ["read:web", "network:domains[api.example.org]"],
        "data_policy": {"outbound": "metadata", "regions": ["cn"]},
        "risk_level": "low",
        "rate_limit": {"rps": 10, "daily": 1000},
    }
    m.update(overrides)
    return m


def new_runtime(hitl_gate=None, emit=None):
    db = MemoryDB()
    return db, PluginRuntime(db, emit=emit, hitl_gate=hitl_gate)


# --------------------------------------------------------------------------- A
def test_manifest():
    print("\n=== A. manifest 校验（含合规红线） ===")
    norm = validate_manifest(base_manifest())
    check("A1 合法 manifest 通过 + 补全默认值",
          norm["hitl_required"] is False
          and norm["data_policy"]["regions"] == ["cn"]
          and norm["enabled"] is True
          and norm["entry"]["type"] == "openapi",
          f"regions={norm['data_policy']['regions']}, enabled={norm['enabled']}")

    row = PluginManifest(**norm).to_db_row("t1")
    parsed = json.loads(row["manifest_json"])
    check("A2 to_db_row 产出正确列",
          row["tenant_id"] == "t1" and row["plugin_id"] == "demo.search"
          and row["version"] == "1.0.0" and row["enabled"] == 1
          and parsed["id"] == "demo.search",
          f"columns={sorted(row.keys())}")

    check("A3 PLUGIN_SCHEMA_SQL 为非空 list[str]",
          isinstance(PLUGIN_SCHEMA_SQL, list) and len(PLUGIN_SCHEMA_SQL) >= 3
          and all(isinstance(s, str) for s in PLUGIN_SCHEMA_SQL),
          f"{len(PLUGIN_SCHEMA_SQL)} 条语句")

    cases = [
        ("缺必填字段", lambda: validate_manifest({"id": "x"}), "缺少必填字段"),
        ("permissions 非 list", lambda: validate_manifest(base_manifest(permissions="read:web")), "列表"),
        ("entry.type 非法", lambda: validate_manifest(base_manifest(entry={"type": "grpc"})), "entry.type"),
        ("risk_level 非法", lambda: validate_manifest(base_manifest(risk_level="critical")), "risk_level"),
        ("outbound 非法", lambda: validate_manifest(base_manifest(data_policy={"outbound": "all", "regions": ["cn"]})), "outbound"),
        ("rate_limit.rps 非正", lambda: validate_manifest(base_manifest(rate_limit={"rps": 0, "daily": 10})), "正数"),
        ("high 未声明 hitl", lambda: validate_manifest(base_manifest(risk_level="high")), "hitl_required"),
        ("违规域名 Google Scholar", lambda: validate_manifest(base_manifest(permissions=["network:domains[scholar.google.com]"])), "forbidden domain"),
        ("违规域名 CNKI", lambda: validate_manifest(base_manifest(permissions=["network:domains[cnki.net]"])), "forbidden domain"),
        ("违规域名 万方", lambda: validate_manifest(base_manifest(permissions=[{"network:domains": ["wanfangdata.com.cn"]}])), "forbidden domain"),
        ("违规域名 WoS", lambda: validate_manifest(base_manifest(permissions=["network:domains[webofscience.com]"])), "forbidden domain"),
        ("域名通配符 *", lambda: validate_manifest(base_manifest(permissions=["network:domains[*.example.org]"])), "forbidden domain"),
        ("域名 IP 直写", lambda: validate_manifest(base_manifest(permissions=["network:domains[10.0.0.1]"])), "forbidden domain"),
    ]
    for name, fn, contains in cases:
        ok, msg = expect_value_error(fn, contains)
        check(f"A4 {name} 被拒", ok, msg)


# --------------------------------------------------------------------------- B
def test_openapi():
    print("\n=== B. OpenAPI 自动适配 + 风险分级 ===")
    spec = {
        "openapi": "3.0.3",
        "servers": [{"url": "https://api.example.org/v1"}],
        "components": {"securitySchemes": {
            "apiKeyAuth": {"type": "apiKey", "in": "header",
                           "name": "X-API-Key", "x-example": "sk-SECRET-DO-NOT-LEAK"},
        }},
        "security": [{"apiKeyAuth": []}],
        "paths": {
            "/papers": {
                "get": {"operationId": "listPapers", "summary": "列出论文",
                        "parameters": [
                            {"name": "q", "in": "query", "required": True, "schema": {"type": "string"}},
                            {"name": "limit", "in": "query", "schema": {"type": "integer"}},
                        ]},
                "post": {"operationId": "createPaper", "summary": "新建论文记录",
                         "requestBody": {"required": True, "content": {"application/json": {
                             "schema": {"type": "object",
                                        "properties": {"title": {"type": "string"}},
                                        "required": ["title"]}}}}},
            },
            "/papers/{id}": {
                "parameters": [{"name": "id", "in": "path", "required": True,
                                "schema": {"type": "string"}}],
                "get": {"operationId": "getPaper", "summary": "获取论文详情"},
                "delete": {"operationId": "deletePaper", "summary": "删除论文"},
            },
            "/payments": {
                "post": {"operationId": "submitPayment", "summary": "提交付款",
                         "requestBody": {"content": {"application/json": {
                             "schema": {"type": "object",
                                        "properties": {"amount": {"type": "number"}}}}}}},
            },
            "/upload": {
                "post": {"operationId": "uploadFile", "summary": "上传文件",
                         "requestBody": {"content": {
                             "application/xml": {"schema": {"type": "string"}},
                             "text/plain": {"schema": {"type": "string"}},
                         }}},
            },
        },
    }
    tools, warnings = import_openapi(spec, "t1")
    by = {t["name"]: t for t in tools}
    check("B1 生成 6 个工具（返回二元组）",
          isinstance(tools, list) and isinstance(warnings, list) and len(tools) == 6,
          f"names={[t['name'] for t in tools]}")
    check("B2 classify_risk GET → low", classify_risk("GET", "/papers", {}) == "low")
    check("B3 classify_risk POST → medium", classify_risk("POST", "/papers", {}) == "medium")
    check("B4 classify_risk DELETE → high", classify_risk("DELETE", "/papers/{id}", {}) == "high")
    check("B5 付款 POST → high（RISK_KEYWORDS/中文）",
          by.get("submit_payment", {}).get("risk_level") == "high",
          f"risk={by.get('submit_payment', {}).get('risk_level')}")
    check("B6 普通 POST → medium", by.get("create_paper", {}).get("risk_level") == "medium")
    check("B7 GET 工具 → low", by.get("list_papers", {}).get("risk_level") == "low")
    check("B8 DELETE 工具 → high", by.get("delete_paper", {}).get("risk_level") == "high")
    check("B9 path 级参数合并（get_paper 含 id）",
          "id" in by.get("get_paper", {}).get("parameters", {}).get("properties", {}),
          f"props={list(by.get('get_paper', {}).get('parameters', {}).get('properties', {}).keys())}")
    check("B10 requestBody required 合并（title）",
          "title" in by.get("create_paper", {}).get("parameters", {}).get("required", []))
    check("B11 不支持的 content type 计入 warnings",
          any("application/xml" in w for w in warnings) and any("text/plain" in w for w in warnings),
          f"warnings={warnings}")
    check("B12 工具名仅小写字母/数字/下划线且 <=64",
          all(re.fullmatch(r"[a-z0-9_]+", t["name"]) and len(t["name"]) <= 64 for t in tools))
    check("B13 auth 提取为提示字段（required / type）",
          by["list_papers"]["auth"]["required"] is True
          and by["list_papers"]["auth"]["schemes"][0]["type"] == "apiKey")
    check("B14 绝不把密钥写进输出",
          "sk-SECRET-DO-NOT-LEAK" not in json.dumps(tools, ensure_ascii=False)
          and "X-API-Key" not in json.dumps(tools, ensure_ascii=False))
    check("B15 description 写出风险级与边界",
          "风险级别" in by["list_papers"]["description"] and "边界" in by["list_papers"]["description"])
    check("B16 server = servers[0].url", all(t["server"] == "https://api.example.org/v1" for t in tools))

    swagger2 = {
        "swagger": "2.0", "host": "api.example.org", "basePath": "/v2",
        "schemes": ["https"],
        "securityDefinitions": {"apiKeyAuth": {"type": "apiKey", "in": "header", "name": "X-Key"}},
        "paths": {"/items": {
            "get": {"operationId": "listItems", "summary": "列表",
                    "security": [{"apiKeyAuth": []}]},
            "post": {"operationId": "removeItem", "summary": "删除条目",
                     "consumes": ["application/xml"],
                     "parameters": [{"in": "body", "name": "body", "required": True,
                                     "schema": {"type": "object",
                                                "properties": {"id": {"type": "string"}},
                                                "required": ["id"]}}]},
        }},
    }
    t2, w2 = import_openapi(swagger2, "t1")
    by2 = {t["name"]: t for t in t2}
    check("B17 Swagger 2.0 server 解析",
          t2 and t2[0]["server"] == "https://api.example.org/v2",
          t2[0]["server"] if t2 else "empty")
    check("B18 Swagger 2.0 in:body 参数合并", "id" in by2.get("remove_item", {}).get("parameters", {}).get("properties", {}))
    check("B19 Swagger 2.0 remove POST → high", by2.get("remove_item", {}).get("risk_level") == "high")


# --------------------------------------------------------------------------- C
def test_lifecycle():
    print("\n=== C. 注册 / 热插拔 / 租户隔离 ===")
    db, rt = new_runtime()
    s1 = rt.register("t1", base_manifest())
    check("C1 注册成功且摘要不含敏感字段",
          s1["version"] == "1.0.0" and s1["risk_level"] == "low"
          and "manifest_json" not in s1 and "permissions" not in s1,
          str(s1))
    s2 = rt.register("t1", base_manifest(version="2.0.0", name="Demo Search v2"))
    check("C2 热插拔覆盖（同 id 新 version，无需重启）", s2["version"] == "2.0.0")
    check("C3 覆盖后列表只有 1 条", len(rt.list_plugins("t1")) == 1)
    g = rt.get("t1", "demo.search")
    check("C4 get 返回新版本", g["version"] == "2.0.0" and g["name"] == "Demo Search v2")
    check("C5 租户隔离（t2 看不到 t1 的插件）",
          rt.get("t2", "demo.search") is None and rt.list_plugins("t2") == [])
    check("C6 unregister 生效",
          rt.unregister("t1", "demo.search") is True and rt.get("t1", "demo.search") is None)


# --------------------------------------------------------------------------- D
def test_hitl():
    print("\n=== D. high 风险 HITL ===")
    db, rt = new_runtime()  # 故意不注入 hitl_gate
    rt.register("t1", base_manifest(id="hi.risk", risk_level="high",
                                    hitl_required=True,
                                    rate_limit={"rps": 100, "daily": 10000}))
    r = rt.invoke("t1", "hi.risk", "do", {"q": "x"})
    check("D1 high 未经 HITL 被拦截（默认 gate 拒绝）",
          r.get("error") == "HITL_REQUIRED", str(r))
    rows = db.query("SELECT status, hitl_required, trace_id FROM plugin_invocations "
                    "WHERE tenant_id=? AND plugin_id=?", ("t1", "hi.risk"))
    check("D2 写 hitl_required 流水（含 trace_id）",
          len(rows) == 1 and rows[0]["status"] == "hitl_required"
          and rows[0]["hitl_required"] == 1 and bool(rows[0]["trace_id"]),
          str(rows))

    events = []
    db2, rt2 = new_runtime(hitl_gate=lambda p, t, r: True,
                           emit=lambda et, pl: events.append((et, pl)))
    rt2.register("t1", base_manifest(id="hi.risk2", risk_level="high",
                                     hitl_required=True,
                                     rate_limit={"rps": 100, "daily": 10000}))
    rt2.set_handler("openapi", lambda m, t, p, tr: {"ok": True, "result": {"approved": True}})
    r2 = rt2.invoke("t1", "hi.risk2", "do", {}, actor="alice")
    check("D3 HITL 批准后执行", r2.get("approved") is True, str(r2))
    check("D4 emit 审计事件 plugin.invoked",
          any(e[0] == "plugin.invoked" for e in events),
          f"events={[e[0] for e in events]}")
    inv = db2.query("SELECT status, trace_id FROM plugin_invocations WHERE plugin_id=?",
                    ("hi.risk2",))
    check("D5 成功调用写 success 流水", inv and inv[0]["status"] == "success")


# --------------------------------------------------------------------------- E
def test_rate_limit():
    print("\n=== E. 限流（本地滑动窗口） ===")
    db, rt = new_runtime()
    rt.register("t1", base_manifest(id="rate.demo", rate_limit={"rps": 1, "daily": 100}))
    rt.set_handler("openapi", lambda m, t, p, tr: {"ok": True, "result": {"n": 1}})
    r1 = rt.invoke("t1", "rate.demo", "q", {})
    r2 = rt.invoke("t1", "rate.demo", "q", {})
    check("E1 第 1 次通过", r1.get("n") == 1, str(r1))
    check("E2 第 2 次触发 RATE_LIMITED", r2.get("error") == "RATE_LIMITED", str(r2))


# --------------------------------------------------------------------------- F
def test_circuit():
    print("\n=== F. 熔断打开后降级 ===")
    db, rt = new_runtime()
    rt.register("t1", base_manifest(id="circuit.demo",
                                    rate_limit={"rps": 1000, "daily": 100000}))
    rt.set_handler("openapi", lambda m, t, p, tr: {"ok": False, "error": "BOOM"})
    for _ in range(5):
        rt.invoke("t1", "circuit.demo", "q", {})
    st = rt.circuit_state("t1", "circuit.demo")
    check("F1 连续 5 次失败打开熔断",
          st["failures"] >= 5 and st["open"] is True and st["state"] == "open",
          f"failures={st['failures']}, state={st['state']}, cooldown={st['cooldown_remaining_seconds']}s")
    r6 = rt.invoke("t1", "circuit.demo", "q", {})
    check("F2 熔断期间直接降级（不执行、不拖垮主流程）",
          r6.get("degraded") is True and r6.get("reason") == "circuit_open", str(r6))
    rst = rt.reset_circuit("t1", "circuit.demo")
    check("F3 reset_circuit 恢复", rst["open"] is False and rst["failures"] == 0, str(rst))


# --------------------------------------------------------------------------- G
def test_whitelist():
    print("\n=== G. 出网白名单 / 数据出境 ===")
    db, rt = new_runtime()
    rt.register("t1", base_manifest(
        id="domain.demo",
        entry={"type": "openapi", "url": "https://evil.example.net/v1/x"},
        rate_limit={"rps": 100, "daily": 1000}))
    r = rt.invoke("t1", "domain.demo", "q", {})
    check("G1 未知域名被白名单拒绝", r.get("error") == "DOMAIN_NOT_ALLOWED", str(r))

    db2, rt2 = new_runtime()
    rt2.register("t1", base_manifest(
        id="none.demo", data_policy={"outbound": "none", "regions": ["cn"]},
        rate_limit={"rps": 100, "daily": 1000}))
    r2 = rt2.invoke("t1", "none.demo", "q", {})
    check("G2 outbound=none 禁止任何出网", r2.get("error") == "OUTBOUND_FORBIDDEN", str(r2))

    db3, rt3 = new_runtime()
    rt3.register("t1", base_manifest(id="ok.demo", rate_limit={"rps": 100, "daily": 1000}))
    rt3.set_handler("openapi", lambda m, t, p, tr: {"ok": True, "result": {"host": "api.example.org"}})
    r3 = rt3.invoke("t1", "ok.demo", "q", {})
    check("G3 已声明域名正常放行", r3.get("host") == "api.example.org", str(r3))


# --------------------------------------------------------------------------- H
def test_isolation():
    print("\n=== H. 插件异常不抛到主流程 ===")
    db, rt = new_runtime()
    rt.register("t1", base_manifest(id="boom.demo", rate_limit={"rps": 100, "daily": 1000}))

    def exploding(m, t, p, tr):
        raise RuntimeError("kaboom secret-stack-detail")

    rt.set_handler("openapi", exploding)
    threw = False
    try:
        r = rt.invoke("t1", "boom.demo", "q", {})
    except Exception:  # noqa: BLE001
        threw = True
        r = {"error": "THREW"}
    check("H1 invoke 不抛异常到主流程", not threw and isinstance(r, dict), str(r))
    check("H2 返回结构化错误且不含堆栈/内部细节",
          r.get("error") == "EXECUTION_FAILED"
          and "kaboom" not in json.dumps(r)
          and "Traceback" not in json.dumps(r)
          and "RuntimeError" not in json.dumps(r), str(r))

    def bad_emit(event_type, payload):
        raise RuntimeError("emit boom")

    db2, rt2 = new_runtime(emit=bad_emit)
    rt2.register("t1", base_manifest(id="emit.demo", rate_limit={"rps": 100, "daily": 1000}))
    rt2.set_handler("openapi", lambda m, t, p, tr: {"ok": True, "result": {"ok": 1}})
    threw2 = False
    try:
        r2 = rt2.invoke("t1", "emit.demo", "q", {})
    except Exception:  # noqa: BLE001
        threw2 = True
        r2 = {}
    check("H3 emit 异常被吞掉，不影响调用结果", not threw2 and r2.get("ok") == 1, str(r2))

    check("H4 TOOL_RISK_LEVELS 常量", TOOL_RISK_LEVELS == ("low", "medium", "high"))


def main() -> int:
    print("SciLoop RQ-14 插件模块自测 · Python " + sys.version.split()[0])
    test_manifest()
    test_openapi()
    test_lifecycle()
    test_hitl()
    test_rate_limit()
    test_circuit()
    test_whitelist()
    test_isolation()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print("\n=== 汇总 ===")
    print(f"通过 {passed}/{total}")
    for name, ok, detail in RESULTS:
        if not ok:
            print(f"  FAILED: {name} — {detail}")
    print("SELFTEST_RESULT=" + ("PASS" if passed == total else "FAIL"))
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
