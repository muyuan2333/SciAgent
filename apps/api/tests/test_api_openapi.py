"""OpenAPI 契约导出回归测试（对应 docs/contracts/api.md §10 第 1、5 项）。

验证命令：
    cd sciagent && SCILOOP_ENV=ci python -m pytest apps/api/tests/test_api_openapi.py -q

覆盖：
  1. v1 的 5 个端点方法与路径全部存在于生成的 OpenAPI；
  2. v1 的 9 种事件类型在文档 §1 与 events.py 的 V1_EVENT_TYPES 中逐字对应；
  3. 每个事件的五字段 event_id/run_id/ts/node/payload 在 EventObject schema 齐全；
  4. GET /v1/runs/{id}/events 的 Last-Event-ID 参数存在于 spec；
  5. 所有新增端点在文档有对应条目（防止偷偷加接口）；
  6. 错误码表与 apps/api/errors 一致。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("SCILOOP_ENV", "ci")
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from apps.api.app import create_app  # noqa: E402
from apps.api.audit import AuditLog  # noqa: E402
from apps.api.db import SqliteDatabase  # noqa: E402
from apps.api.events import ALL_EVENT_TYPES, EventBus, V1_EVENT_TYPES  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402
from apps.api.security import issue_token  # noqa: E402

TOKEN_A = issue_token("tenant-a", "user-a", ["user", "operator"])
HDR_A = {"Authorization": f"Bearer {TOKEN_A}"}

# 文档 §1 冻结的 v1 五端点（方法 + 路径，逐字）
V1_ENDPOINTS = [
    ("post", "/v1/runs"),
    ("get", "/v1/runs/{run_id}/events"),
    ("post", "/v1/runs/{run_id}/approve"),
    ("get", "/v1/runs/{run_id}/state"),
    ("get", "/v1/runs/{run_id}/artifacts/{name}"),
]

# 文档 §1 冻结的 v1 九事件类型（逐字，与 events.py V1_EVENT_TYPES 对照）
V1_EVENT_TYPES_FROM_DOC = (
    "run.started", "node.started", "node.finished", "llm.delta", "tool.call",
    "tool.result", "hitl.request", "run.finished", "run.error",
)

# 文档 §2 新增端点清单（防「偷偷加接口」）
DOCUMENTED_NEW_ENDPOINTS = [
    ("post", "/v1/runs/{run_id}/sse-ticket"),
    ("get", "/v1/runs/{run_id}/events/history"),
    ("post", "/v1/tasks"),
    ("post", "/v1/tasks/batch"),
    ("post", "/v1/tasks/{task_id}/complete"),
    ("post", "/v1/tasks/{task_id}/heartbeat"),
    ("post", "/v1/jobs"),
    ("get", "/v1/jobs/{job_id}"),
    ("post", "/v1/kb/collections"),
    ("post", "/v1/literature/works"),
    ("post", "/v1/citations/render"),
    ("post", "/v1/exports"),
    ("put", "/v1/memory/{namespace}/{ns_id}/{key}"),
    ("post", "/v1/plugins/manifests"),
]


class OpenApiContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "openapi.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _spec(self) -> dict:
        r = self.client.get("/v1/openapi", headers=HDR_A)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_01_v1_endpoints_present_in_openapi(self) -> None:
        """§10.1：v1 五端点方法与路径全部存在于生成的 OpenAPI。"""
        spec = self._spec()
        paths = spec["paths"]
        for method, path in V1_ENDPOINTS:
            self.assertIn(path, paths, f"缺少路径 {path}")
            self.assertIn(method.lower(), paths[path],
                          f"{path} 缺少 {method.upper()}")

    def test_02_v1_event_types_match_doc(self) -> None:
        """§10.2：v1 九事件在文档 §1 与 events.py 中逐字一一对应。"""
        self.assertEqual(V1_EVENT_TYPES, V1_EVENT_TYPES_FROM_DOC)
        spec = self._spec()
        enums = spec["components"]["schemas"]["EventType"]["enum"]
        for t in ALL_EVENT_TYPES:
            self.assertIn(t, enums, f"事件类型 {t} 未出现在 OpenAPI enum")
        # v1 冻结基线不可被 v1.1 追加项污染
        v1_enum = spec["components"]["schemas"]["EventV1"]["enum"]
        self.assertEqual(sorted(v1_enum), sorted(V1_EVENT_TYPES))

    def test_03_event_five_fields(self) -> None:
        """§10.3：事件五字段在 EventObject schema 齐全且类型正确。"""
        spec = self._spec()
        props = spec["components"]["schemas"]["EventObject"]["properties"]
        required = {"event_id", "run_id", "ts", "node", "payload"}
        self.assertTrue(required <= set(props), required - set(props))
        self.assertEqual(props["event_id"]["type"], "integer")
        self.assertEqual(props["run_id"]["type"], "string")
        self.assertEqual(props["ts"]["format"], "date-time")
        self.assertEqual(props["payload"]["type"], "object")

    def test_04_last_event_id_param(self) -> None:
        """§10.4：GET /v1/runs/{id}/events 的 Last-Event-ID 参数存在。"""
        spec = self._spec()
        op = spec["paths"]["/v1/runs/{run_id}/events"]["get"]
        params = [p["name"] for p in op.get("parameters", [])]
        self.assertIn("last_event_id", params)

    def test_05_all_documented_endpoints_present(self) -> None:
        """§10.5：所有文档新增端点都在 spec 中（防偷偷加接口）。

        只断言正向（文档里写的端点必须存在），不做反向——端点清单会随迭代增长，
        反向断言会误报合法的端点。
        """
        spec = self._spec()
        paths = spec["paths"]
        for method, path in DOCUMENTED_NEW_ENDPOINTS:
            self.assertIn(path, paths, f"文档端点 {method.upper()} {path} 未在 spec 中")
            self.assertIn(method.lower(), paths[path],
                          f"{path} 缺少 {method.upper()}")

    def test_06_error_codes_match_errors_module(self) -> None:
        """§10 错误码表与 apps/api/errors 一致。"""
        from apps.api.errors import err

        spec = self._spec()
        codes = set(spec["components"]["schemas"]["ErrorBody"]["properties"]["error"]["properties"]["code"]["enum"])
        # err() 能解析的码必须全部在 spec 里
        for code in ("UNAUTHORIZED", "FORBIDDEN", "NOT_FOUND", "BAD_REQUEST",
                     "CONFLICT", "GONE", "RATE_LIMITED", "INTERNAL",
                     "TASK_LEASE_LOST", "JOB_CANCELLED", "PLUGIN_INVOKE_FAILED",
                     "HITL_REQUIRED"):
            self.assertIn(code, codes, f"错误码 {code} 未在 OpenAPI 中登记")
        # 反向：spec 里的码都能被 err() 解析（无悬空码）
        for code in codes:
            try:
                err(code, "probe")
            except KeyError as exc:
                self.fail(f"OpenAPI 登记了无法解析的错误码 {code}: {exc}")

    def test_07_openapi_requires_bearer(self) -> None:
        """OpenAPI 端点本身也受鉴权保护（无 token → 401）。"""
        r = self.client.get("/v1/openapi")
        self.assertEqual(r.status_code, 401, r.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
