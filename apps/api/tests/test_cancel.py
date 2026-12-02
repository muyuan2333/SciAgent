"""运行取消链路测试：API 幂等 / 租户隔离 / 节点边界抢占 / HITL 唤醒 / 终态保护。

取消是**协作式**的：DB 的 runs.status 是唯一真相源，执行线程不能也不该被强杀，
只能在节点（阶段）边界自查。这组测试覆盖「标志怎么置」与「标志怎么被读到」两端。

验证命令：
    cd sciagent && SCILOOP_ENV=ci python -m pytest apps/api/tests/test_cancel.py -q
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("SCILOOP_ENV", "ci")
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from apps.api.app import create_app  # noqa: E402
from apps.api.audit import AuditLog  # noqa: E402
from apps.api.db import SqliteDatabase  # noqa: E402
from apps.api.events import ALL_EVENT_TYPES, EventBus  # noqa: E402
from apps.api.orchestration.context import NodeResult, RunContext  # noqa: E402
from apps.api.orchestration.executor import OrchestratorExecutor  # noqa: E402
from apps.api.orchestration.graph import TaskGraph  # noqa: E402
from apps.api.orchestration.vendor import Task, TaskKind, TaskStatus  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402
from apps.api.security import issue_token  # noqa: E402
from apps.api.services.runs import RunService  # noqa: E402

TOKEN_A = issue_token("tenant-cancel-a", "u-a", ["user", "operator"])
TOKEN_B = issue_token("tenant-cancel-b", "u-b", ["user"])
HDR_A = {"Authorization": f"Bearer {TOKEN_A}"}
HDR_B = {"Authorization": f"Bearer {TOKEN_B}"}


def _ok(task: Task, ctx: RunContext) -> NodeResult:
    return NodeResult(summary="ok", data={"task_id": task.task_id})


class _Result:
    def __init__(self, status: str = "cancelled") -> None:
        self.status = status
        self.executed = []
        self.failed = {}
        self.blocked = {}
        self.skipped = []
        self.artifacts = []
        self.note = ""


# ============================================================ API 层
class CancelApiTest(unittest.TestCase):
    def setUp(self) -> None:
        # 显式关掉两个执行器：全量跑时若前面有测试把 SCILOOP_DEMO_EXECUTOR
        # 留在进程环境里，create_app 会启动后台线程把 queued run 抢跑，
        # 取消用例的状态断言就会随机失败。这里隔离掉，测的是 API 本身。
        self._saved_exec = {k: os.environ.get(k)
                            for k in ("SCILOOP_DEMO_EXECUTOR", "SCILOOP_ORCHESTRATOR")}
        os.environ["SCILOOP_DEMO_EXECUTOR"] = "0"
        os.environ["SCILOOP_ORCHESTRATOR"] = "0"
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "cancel.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()
        for key, value in self._saved_exec.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _create(self, goal: str = "研究钙钛矿稳定性") -> dict:
        r = self.client.post("/v1/runs", json={"goal": goal}, headers=HDR_A)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def _events(self, run_id: str) -> list[dict]:
        return [dict(r) for r in self.db.query(
            "SELECT * FROM run_events WHERE run_id=? ORDER BY event_id", (run_id,))]

    def test_01_cancel_queued_run_writes_status_event_and_audit(self) -> None:
        run = self._create()
        rid = run["run_id"]
        resp = self.client.post(f"/v1/runs/{rid}/cancel",
                                json={"reason": "预算太高，先停"}, headers=HDR_A)
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["cancelled"])
        self.assertEqual(body["status"], "cancelled")
        self.assertEqual(body["previous_status"], "queued")

        status = self.db.scalar("SELECT status FROM runs WHERE run_uid=?", (rid,))
        self.assertEqual(status, "cancelled")

        # 终态帧必须复用冻结事件类型（零新增），且 status 明确为 cancelled
        frames = [e for e in self._events(rid) if e["type"] == "run.finished"]
        self.assertEqual(len(frames), 1)
        payload = json.loads(frames[0]["payload_json"])
        self.assertEqual(payload["status"], "cancelled")
        self.assertEqual(payload["reason"], "预算太高，先停")

        logs = self.db.query(
            "SELECT action, reason FROM audit_logs WHERE target_id=? AND action='run.cancel'",
            (rid,))
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["reason"], "预算太高，先停")

    def test_02_cancel_is_tenant_scoped(self) -> None:
        rid = self._create()["run_id"]
        resp = self.client.post(f"/v1/runs/{rid}/cancel", json={}, headers=HDR_B)
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self.db.scalar(
            "SELECT status FROM runs WHERE run_uid=?", (rid,)), "queued")

    def test_03_unknown_run_returns_404(self) -> None:
        resp = self.client.post("/v1/runs/run_nope/cancel", json={}, headers=HDR_A)
        self.assertEqual(resp.status_code, 404)

    def test_04_cancel_terminal_run_is_idempotent_without_second_frame(self) -> None:
        rid = self._create()["run_id"]
        self.db.execute("UPDATE runs SET status='completed' WHERE run_uid=?", (rid,))
        before = len(self._events(rid))

        resp = self.client.post(f"/v1/runs/{rid}/cancel", json={}, headers=HDR_A)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["cancelled"])
        self.assertTrue(resp.json()["already_terminal"])
        self.assertEqual(resp.json()["status"], "completed")
        self.assertEqual(self.db.scalar(
            "SELECT status FROM runs WHERE run_uid=?", (rid,)), "completed")
        # 已完成的 run 不能被伪造成 cancelled，也不能多发一帧终态
        self.assertEqual(len(self._events(rid)), before)

    def test_05_second_cancel_is_idempotent(self) -> None:
        rid = self._create()["run_id"]
        first = self.client.post(f"/v1/runs/{rid}/cancel", json={}, headers=HDR_A)
        second = self.client.post(f"/v1/runs/{rid}/cancel", json={}, headers=HDR_A)
        self.assertTrue(first.json()["cancelled"])
        self.assertFalse(second.json()["cancelled"])
        self.assertEqual(len([e for e in self._events(rid)
                              if e["type"] == "run.finished"]), 1)

    def test_06_cancel_marks_active_tasks_cancelled(self) -> None:
        rid = self._create()["run_id"]
        self.db.execute(
            "INSERT INTO tasks(task_uid,tenant_id,run_id,type,payload_json,depends_on_json,"
            "state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("task_x", "tenant-cancel-a", rid, "search", "{}", "[]", "running",
             "2026-01-01T00:00:00.000Z", "2026-01-01T00:00:00.000Z"))
        self.db.execute(
            "INSERT INTO tasks(task_uid,tenant_id,run_id,type,payload_json,depends_on_json,"
            "state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("task_done", "tenant-cancel-a", rid, "search", "{}", "[]", "done",
             "2026-01-01T00:00:00.000Z", "2026-01-01T00:00:00.000Z"))
        self.client.post(f"/v1/runs/{rid}/cancel", json={}, headers=HDR_A)
        states = {r["task_uid"]: r["state"] for r in self.db.query(
            "SELECT task_uid,state FROM tasks WHERE run_id=?", (rid,))}
        self.assertEqual(states, {"task_x": "cancelled", "task_done": "done"})

    def test_07_cancel_uses_only_frozen_event_types(self) -> None:
        self.assertNotIn("run.cancelled", ALL_EVENT_TYPES)
        rid = self._create()["run_id"]
        self.client.post(f"/v1/runs/{rid}/cancel", json={}, headers=HDR_A)
        types = {e["type"] for e in self._events(rid)}
        self.assertTrue(types.issubset(set(ALL_EVENT_TYPES)))

    def test_08_is_cancelled_helper(self) -> None:
        rid = self._create()["run_id"]
        svc: RunService = self.app.state.runs
        self.assertFalse(svc.is_cancelled(rid))
        self.client.post(f"/v1/runs/{rid}/cancel", json={}, headers=HDR_A)
        self.assertTrue(svc.is_cancelled(rid))

    def test_09_running_and_waiting_hitl_are_cancellable(self) -> None:
        for status in ("running", "waiting_hitl"):
            rid = self._create()["run_id"]
            self.db.execute("UPDATE runs SET status=? WHERE run_uid=?", (status, rid))
            resp = self.client.post(f"/v1/runs/{rid}/cancel", json={}, headers=HDR_A)
            self.assertTrue(resp.json()["cancelled"], status)
            self.assertEqual(resp.json()["previous_status"], status)


# ============================================================ DAG 节点边界
class GraphCancelTest(unittest.TestCase):
    def _ctx(self) -> tuple[RunContext, list]:
        events: list = []
        ctx = RunContext(
            run_id="run_gc", tenant_id="t-gc", goal="测试取消",
            emit=lambda etype, node, payload, event_key=None: events.append(
                (etype, node, payload, event_key)))
        return ctx, events

    def test_01_cancel_at_node_boundary_stops_remaining_tasks(self) -> None:
        ctx, events = self._ctx()
        a = Task(kind=TaskKind.PLAN, title="plan")
        b = Task(kind=TaskKind.SEARCH, title="search", depends_on=[a.task_id])
        c = Task(kind=TaskKind.WRITE, title="write", depends_on=[b.task_id])

        executed: list[str] = []

        def node(task, c):
            executed.append(task.task_id)
            return NodeResult(summary="ok")

        # 第一个节点跑完就「用户点了停止」
        graph = TaskGraph(
            [a, b, c], ctx,
            nodes={k.value: node for k in (TaskKind.PLAN, TaskKind.SEARCH, TaskKind.WRITE)},
            cancel_check=lambda: len(executed) >= 1)
        result = graph.run()

        self.assertEqual(result.status, "cancelled")
        self.assertEqual(result.executed, [a.task_id])
        self.assertEqual(executed, [a.task_id])
        self.assertIn("用户取消", result.note)
        self.assertEqual(b.status, TaskStatus.CANCELLED)
        self.assertEqual(c.status, TaskStatus.CANCELLED)
        self.assertTrue(any(e[0] == "stage.changed" and e[1] == "a9.cancel"
                            for e in events))
        # 后续任务全部有 cancelled 事件，且不谎报成「失败」
        self.assertFalse(any("failed" in str(e[2].get("state", "")) for e in events))

    def test_02_no_cancel_check_keeps_original_behaviour(self) -> None:
        ctx, _ = self._ctx()
        a = Task(kind=TaskKind.PLAN, title="plan")
        b = Task(kind=TaskKind.WRITE, title="write", depends_on=[a.task_id])
        graph = TaskGraph([a, b], ctx, nodes={"plan": _ok, "write": _ok})
        result = graph.run()
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.executed, [a.task_id, b.task_id])

    def test_03_cancel_before_first_node_executes_nothing(self) -> None:
        ctx, events = self._ctx()
        a = Task(kind=TaskKind.PLAN, title="plan")
        graph = TaskGraph([a], ctx, nodes={"plan": _ok}, cancel_check=lambda: True)
        result = graph.run()
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(result.executed, [])
        self.assertEqual(a.status, TaskStatus.CANCELLED)
        self.assertTrue(any(e[1] == "a9.cancel" for e in events))

    def test_04_hitl_gate_cancelled_is_not_reported_as_rejection(self) -> None:
        ctx, events = self._ctx()
        t = Task(kind=TaskKind.COMPUTE, title="compute")
        flag = {"cancelled": False}

        def gate(kind, task, c):
            flag["cancelled"] = True       # 闸门等待期间用户取消
            return False

        graph = TaskGraph(
            [t], ctx, nodes={"compute": _ok},
            hitl_gate=gate, hitl_kinds=frozenset({"compute"}),
            cancel_check=lambda: flag["cancelled"])
        result = graph.run()
        self.assertEqual(result.status, "cancelled")
        self.assertNotIn("驳回", result.note)
        self.assertEqual(t.status, TaskStatus.CANCELLED)
        self.assertFalse(any("rejected" in str(e) for e in events))

    def test_05_hitl_rejection_still_rejected(self) -> None:
        """回归保护：闸门被人工驳回不能因为新增取消逻辑而改判。"""
        ctx, _ = self._ctx()
        t = Task(kind=TaskKind.COMPUTE, title="compute")
        graph = TaskGraph(
            [t], ctx, nodes={"compute": _ok},
            hitl_gate=lambda k, task, c: False,
            hitl_kinds=frozenset({"compute"}),
            cancel_check=lambda: False)
        result = graph.run()
        self.assertEqual(result.status, "rejected")
        self.assertIn("驳回", result.note)


# ============================================================ 执行器终态保护
class ExecutorCancelTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "ex.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.runs = RunService(self.db, self.bus, self.audit)
        self.events: list = []

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _executor(self, **kw) -> OrchestratorExecutor:
        bus = kw.pop("bus", _RecordingBus(self.bus, self.events))
        return OrchestratorExecutor(self.db, bus, self.runs, "ci", **kw)

    def _insert_run(self, status: str = "running") -> str:
        rid = "run_ex_1"
        self.db.execute(
            "INSERT INTO runs(run_uid,tenant_id,user_id,goal,status,state_json,version,"
            "brief_json,kb_ids_json,stage,gates_passed_json,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, "t-ex", "u-ex", "目标", status, "{}", 1, "{}", "[]",
             "plan", "{}", "2026-01-01T00:00:00.000Z", "2026-01-01T00:00:00.000Z"))
        return rid

    def test_01_set_status_never_overwrites_cancelled(self) -> None:
        rid = self._insert_run()
        self._executor()._set_status(rid, "t-ex", "running", "plan")
        self.db.execute("UPDATE runs SET status='cancelled' WHERE run_uid=?", (rid,))
        ex = self._executor()
        for status in ("running", "completed", "failed", "waiting_hitl"):
            ex._set_status(rid, "t-ex", status, "plan")
        self.assertEqual(self.db.scalar(
            "SELECT status FROM runs WHERE run_uid=?", (rid,)), "cancelled")

    def test_02_finalize_cancelled_emits_no_second_terminal_frame(self) -> None:
        rid = self._insert_run("cancelled")
        ex = self._executor()
        ctx = RunContext(run_id=rid, tenant_id="t-ex", goal="目标")
        ex._finalize(rid, "t-ex", "目标", ctx, _Result())
        types = [e["type"] for e in self.events]
        self.assertNotIn("run.finished", types)
        self.assertIn("stage.changed", types)
        self.assertTrue(any(e["node"] == "a9.cancel" for e in self.events))
        self.assertEqual(self.db.scalar(
            "SELECT status FROM runs WHERE run_uid=?", (rid,)), "cancelled")

    def test_03_hitl_gate_wakes_immediately_on_cancel(self) -> None:
        rid = self._insert_run("waiting_hitl")
        ex = self._executor(hitl_timeout=5.0)
        self.db.execute("UPDATE runs SET status='cancelled' WHERE run_uid=?", (rid,))
        task = Task(kind=TaskKind.COMPUTE, title="compute")
        gate = ex._make_hitl_gate(rid, "t-ex", 1)
        started = time.monotonic()
        approved = gate("compute", task, RunContext(run_id=rid, tenant_id="t-ex", goal="g"))
        elapsed = time.monotonic() - started
        self.assertFalse(approved)
        self.assertLess(elapsed, 1.0, "取消后闸门应立即返回，不能陪睡到超时")
        self.assertTrue(any(e["payload"].get("status") == "cancelled"
                            for e in self.events))

    def test_04_cancelled_flag_read_from_db(self) -> None:
        rid = self._insert_run()
        ex = self._executor()
        self.assertFalse(ex._cancelled(rid))
        self.db.execute("UPDATE runs SET status='cancelled' WHERE run_uid=?", (rid,))
        self.assertTrue(ex._cancelled(rid))


class _RecordingBus:
    """转发到真实 EventBus，同时把帧记下来供断言（不绕过事件校验）。"""

    def __init__(self, inner: EventBus, sink: list) -> None:
        self.inner = inner
        self.sink = sink

    def append(self, run_id, etype, node, payload, **kw):
        self.sink.append({"type": etype, "node": node, "payload": payload})
        return self.inner.append(run_id, etype, node, payload, **kw)


if __name__ == "__main__":
    unittest.main()
