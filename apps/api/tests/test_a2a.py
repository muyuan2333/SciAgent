"""A2A 协议测试：AgentCard 结构、JSON-RPC 错误码、任务生命周期、HITL 映射、SSE 分帧。

不依赖真实执行器：用 FakeRuns 顶替 RunService，只插 runs 行并手动改状态，
这样测的是「协议投影是否正确」，不是「DAG 跑得对不对」（后者在 test_orchestration）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

os.environ.setdefault("SCILOOP_ENV", "ci")
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from apps.api import a2a as a2a_mod  # noqa: E402
from apps.api.a2a import (A2AService, decide_from_text, map_run_state,  # noqa: E402
                          message_text)
from apps.api.app import create_app  # noqa: E402
from apps.api.audit import AuditLog  # noqa: E402
from apps.api.db import SqliteDatabase  # noqa: E402
from apps.api.events import EventBus  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402
from apps.api.security import issue_token  # noqa: E402

HDR_A = {"Authorization": f"Bearer {issue_token('tenant-a2a-a', 'u-a', ['user'])}"}
HDR_B = {"Authorization": f"Bearer {issue_token('tenant-a2a-b', 'u-b', ['user'])}"}


def _now() -> str:
    return "2026-11-09T00:00:00.000Z"


class FakeRuns:
    """只做 RunService 里 A2A 用到的那两件事：create / approve。"""

    def __init__(self, db, initial_status: str = "running") -> None:
        self.db = db
        self.initial_status = initial_status
        self.created: list[dict] = []

    def create(self, principal, goal, brief=None, constraints=None, kb_ids=None,
               priority=0, idem_key=None) -> dict:
        uid = "run_" + uuid.uuid4().hex[:12]
        ts = _now()
        self.db.execute(
            "INSERT INTO runs(run_uid,tenant_id,user_id,goal,status,state_json,version,"
            "brief_json,kb_ids_json,stage,gates_passed_json,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (uid, principal.tenant_id, principal.user_id, goal, self.initial_status,
             json.dumps({"goal": goal}), 1, json.dumps(brief or {}), "[]", "intake", "{}",
             ts, ts))
        self.created.append({"run_id": uid, "goal": goal, "brief": brief or {}})
        return {"run_id": uid, "status": self.initial_status}

    def approve(self, principal, run_uid, decision, request_id, reason="",
                patch=None) -> dict:
        self.db.execute(
            "INSERT INTO hitl_requests(tenant_id,run_id,request_id,node,reason,status,"
            "decision,patch_json,decided_by,decided_at,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (principal.tenant_id, run_uid, request_id, "hitl_gate", reason, "decided",
             decision, None, principal.user_id, _now(), _now()))
        # 真实 RunService 裁决后 run 会回到 running；这里同样复位，才有意义
        self.db.execute("UPDATE runs SET status='running' WHERE run_uid=?", (run_uid,))
        return {"run_id": run_uid, "request_id": request_id, "decision": decision}

    def set_status(self, run_id: str, status: str) -> None:
        self.db.execute("UPDATE runs SET status=? WHERE run_uid=?", (status, run_id))


# ============================================================ 纯函数
class MappingTest(unittest.TestCase):
    def test_run_state_mapping(self):
        cases = {
            "queued": "submitted", "running": "working", "waiting_hitl": "input-required",
            "done": "completed", "completed": "completed", "failed": "failed",
            "cancelled": "canceled", "canceled": "canceled", "rejected": "rejected",
        }
        for run_state, expect in cases.items():
            self.assertEqual(map_run_state(run_state), expect, run_state)

    def test_unknown_state_is_not_terminal(self):
        self.assertEqual(map_run_state("weird"), "unknown")
        self.assertNotIn("unknown", a2a_mod.TERMINAL_STATES)

    def test_message_text_prefers_text_parts(self):
        msg = {"parts": [{"kind": "text", "text": " 主题 A "},
                         {"kind": "file", "file": {"uri": "x"}},
                         {"kind": "text", "text": "角度 B"}]}
        self.assertEqual(message_text(msg), "主题 A\n角度 B")

    def test_message_text_accepts_data_part(self):
        msg = {"parts": [{"kind": "data", "data": {"goal": "做综述"}}]}
        self.assertEqual(message_text(msg), "做综述")

    def test_decide_reject_wins_over_approve_words(self):
        self.assertEqual(decide_from_text("拒绝，虽然我同意一部分"), "reject")
        self.assertEqual(decide_from_text("驳回：预算太高"), "reject")

    def test_decide_unclear_returns_empty(self):
        for text in ("我再想想", "not sure yet", ""):
            self.assertEqual(decide_from_text(text), "", text)

    def test_decide_approve_variants(self):
        for text in ("approve", "ok 继续", "通过", "continue please"):
            self.assertEqual(decide_from_text(text), "approve", text)


# ============================================================ AgentCard
class AgentCardTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "a2a.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_card_public_and_well_formed(self):
        resp = self.client.get("/.well-known/agent-card.json")   # 无认证
        self.assertEqual(resp.status_code, 200)
        card = resp.json()
        self.assertEqual(card["protocolVersion"], "0.3.0")
        self.assertEqual(card["preferredTransport"], "JSONRPC")
        self.assertTrue(card["url"].endswith("/a2a"))
        self.assertIn("platform.research", [s["id"] for s in card["skills"]])
        self.assertTrue(card["capabilities"]["streaming"])
        self.assertFalse(card["capabilities"]["pushNotifications"])
        self.assertIn("bearer", card["securitySchemes"])

    def test_card_skills_cover_builtin(self):
        card = self.client.get("/.well-known/agent-card.json").json()
        ids = {s["id"] for s in card["skills"]}
        from apps.api.skills import BUILTIN_SKILLS
        for skill in BUILTIN_SKILLS:
            self.assertIn(skill["id"], ids)
        # 每个 skill 必须有 id/name/description/tags（0.3 的必填项）
        for s in card["skills"]:
            for key in ("id", "name", "description", "tags"):
                self.assertTrue(s.get(key), f"{s.get('id')} 缺 {key}")

    def test_health_probe(self):
        resp = self.client.get("/a2a/health")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["protocol_version"], "0.3.0")


# ============================================================ JSON-RPC 错误路径
class RpcErrorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "a2a.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.fake = FakeRuns(self.db)
        self.app.state.a2a = A2AService(self.db, self.bus, self.fake)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def rpc(self, method: str, params: dict | None = None, hdr=HDR_A, rid="1"):
        body = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}
        return self.client.post("/a2a", json=body, headers=hdr)

    def test_missing_bearer_returns_401_with_rpc_error(self):
        body = {"jsonrpc": "2.0", "id": "1", "method": "tasks/get", "params": {"id": "x"}}
        resp = self.client.post("/a2a", json=body)
        self.assertEqual(resp.status_code, 401)
        self.assertIn("error", resp.json())

    def test_unknown_method(self):
        resp = self.rpc("no/such")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["error"]["code"], -32601)

    def test_bad_jsonrpc_version(self):
        resp = self.client.post("/a2a", json={"jsonrpc": "1.0", "id": 1,
                                              "method": "tasks/get"}, headers=HDR_A)
        self.assertEqual(resp.json()["error"]["code"], -32600)

    def test_missing_message(self):
        resp = self.rpc("message/send", {})
        self.assertEqual(resp.json()["error"]["code"], -32602)

    def test_empty_parts(self):
        resp = self.rpc("message/send", {"message": {"parts": []}})
        self.assertEqual(resp.json()["error"]["code"], -32602)

    def test_file_only_part_rejected_as_unsupported_content(self):
        resp = self.rpc("message/send", {"message": {"parts": [
            {"kind": "file", "file": {"uri": "file:///x.pdf"}}]}})
        self.assertEqual(resp.json()["error"]["code"], -32005)

    def test_task_not_found(self):
        resp = self.rpc("tasks/get", {"id": "task_nope"})
        self.assertEqual(resp.json()["error"]["code"], -32001)

    def test_push_notification_unsupported(self):
        resp = self.rpc("tasks/pushNotificationConfig/set", {"id": "x"})
        self.assertEqual(resp.json()["error"]["code"], -32003)

    def test_stream_method_dispatch_rejected(self):
        """不走路由时（直接调 service）流式方法必须明确报错，不能静默挂住。

        HTTP 上 ``message/stream`` 由路由分流成 SSE，永远到不了这里；
        这条守的是「有人误用 dispatch 直调」的路径。
        """
        from apps.api.security import Principal
        svc = self.app.state.a2a
        out = svc.dispatch(Principal("tenant-a2a-a", "u-a"), {
            "jsonrpc": "2.0", "id": "x", "method": "message/stream",
            "params": {"message": {"parts": [{"kind": "text", "text": "x"}]}}})
        self.assertEqual(out["error"]["code"], -32004)


# ============================================================ 生命周期
class LifecycleTest(unittest.TestCase):
    def setUp(self) -> None:
        self._old_poll = a2a_mod.POLL_SECONDS
        self._old_timeout = a2a_mod.TASK_TIMEOUT_SECONDS
        a2a_mod.POLL_SECONDS = 0.05
        a2a_mod.TASK_TIMEOUT_SECONDS = 5.0

        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "a2a.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.fake = FakeRuns(self.db)
        self.app.state.a2a = A2AService(self.db, self.bus, self.fake)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        a2a_mod.POLL_SECONDS = self._old_poll
        a2a_mod.TASK_TIMEOUT_SECONDS = self._old_timeout
        self.db.close()
        self.tmp.cleanup()

    def wait_run(self, timeout: float = 5.0) -> dict:
        """等后台线程把 run 建出来（create 发生在线程里，不是 send 的返回值）。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.fake.created:
                return self.fake.created[0]
            time.sleep(0.02)
        self.fail("后台线程未创建 run")

    # ---- 工具
    def send(self, text: str, hdr=HDR_A, metadata: dict | None = None,
             task_id: str = "") -> dict:
        message = {"kind": "message", "role": "user", "messageId": uuid.uuid4().hex,
                   "parts": [{"kind": "text", "text": text}]}
        if metadata:
            message["metadata"] = metadata
        if task_id:
            message["taskId"] = task_id
        resp = self.client.post("/a2a", json={
            "jsonrpc": "2.0", "id": "1", "method": "message/send",
            "params": {"message": message}}, headers=hdr)
        body = resp.json()
        self.assertNotIn("error", body, f"发起任务失败：{body.get('error')}")
        self.wait_run()
        return body["result"]

    def get(self, task_id: str, hdr=HDR_A) -> dict:
        resp = self.client.post("/a2a", json={
            "jsonrpc": "2.0", "id": "2", "method": "tasks/get",
            "params": {"id": task_id}}, headers=hdr)
        return resp.json()

    def wait_state(self, task_id: str, expect: str, timeout: float = 5.0) -> dict:
        deadline = time.time() + timeout
        last = {}
        while time.time() < deadline:
            last = self.get(task_id)
            state = (last.get("result") or {}).get("status", {}).get("state")
            if state == expect:
                return last["result"]
            time.sleep(0.05)
        self.fail(f"等 {expect} 超时，当前：{json.dumps(last, ensure_ascii=False)[:400]}")

    def push_hitl_event(self, run_id: str, request_id: str, reason: str = "需确认预算") -> None:
        self.bus.append(run_id, "hitl.request", "a9.compute",
                        {"request_id": request_id, "status": "pending", "reason": reason,
                         "stage": "compute"}, tenant_id="tenant-a2a-a",
                        event_key=f"hitl:{request_id}:pending")

    # ---- 用例
    def test_send_creates_run_and_completes(self):
        task = self.send("写一篇 CRISPR 脱靶检测的综述")
        self.assertEqual(task["kind"], "task")
        self.assertTrue(task["id"].startswith("task_"))
        self.assertTrue(task["contextId"])

        run_id = self.fake.created[0]["run_id"]
        self.assertEqual(task["metadata"]["runId"] or run_id, run_id)

        # 产物：文本内联成 text part
        path = os.path.join(self.tmp.name, "review.md")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("# 综述正文\n\n证据 3 条。")
        self.db.execute(
            "INSERT INTO artifacts(tenant_id,run_id,name,path,sha256,size_bytes,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            ("tenant-a2a-a", run_id, "review.md", path, "abc", 42, _now()))
        self.fake.set_status(run_id, "done")

        final = self.wait_state(task["id"], "completed")
        self.assertEqual(len(final["artifacts"]), 1)
        art = final["artifacts"][0]
        self.assertEqual(art["artifactId"], "review.md")
        self.assertEqual(art["parts"][0]["kind"], "text")
        self.assertIn("综述正文", art["parts"][0]["text"])

    def test_binary_artifact_uses_data_part(self):
        task = self.send("出一份 Word")
        run_id = self.fake.created[0]["run_id"]
        self.db.execute(
            "INSERT INTO artifacts(tenant_id,run_id,name,path,sha256,size_bytes,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            ("tenant-a2a-a", run_id, "report.docx", "/nope/report.docx", "def", 1024, _now()))
        self.fake.set_status(run_id, "done")
        final = self.wait_state(task["id"], "completed")
        part = final["artifacts"][0]["parts"][0]
        self.assertEqual(part["kind"], "data")
        self.assertEqual(part["data"]["sizeBytes"], 1024)

    def test_hitl_becomes_input_required_then_resumes(self):
        task = self.send("统计证据并出图")
        run_id = self.fake.created[0]["run_id"]
        self.push_hitl_event(run_id, "hitl_req_1")
        self.fake.set_status(run_id, "waiting_hitl")

        waiting = self.wait_state(task["id"], "input-required")
        self.assertIn("approve", waiting["status"]["message"]["parts"][0]["text"])

        # 明确批准 → 回 working，且真写了 hitl_requests
        resp = self.client.post("/a2a", json={
            "jsonrpc": "2.0", "id": "3", "method": "message/send",
            "params": {"message": {"kind": "message", "role": "user",
                                   "taskId": task["id"],
                                   "parts": [{"kind": "text", "text": "approve"}]}}},
            headers=HDR_A).json()
        self.assertNotIn("error", resp)
        self.assertIn(resp["result"]["status"]["state"], ("working", "input-required"))
        row = self.db.query("SELECT decision FROM hitl_requests WHERE request_id=?",
                            ("hitl_req_1",))
        self.assertEqual(row[0]["decision"], "approve")

    def test_unclear_reply_keeps_input_required(self):
        task = self.send("统计证据并出图")
        run_id = self.fake.created[0]["run_id"]
        self.push_hitl_event(run_id, "hitl_req_2")
        self.fake.set_status(run_id, "waiting_hitl")
        self.wait_state(task["id"], "input-required")

        resp = self.client.post("/a2a", json={
            "jsonrpc": "2.0", "id": "4", "method": "message/send",
            "params": {"message": {"kind": "message", "role": "user",
                                   "taskId": task["id"],
                                   "parts": [{"kind": "text", "text": "我再想想"}]}}},
            headers=HDR_A).json()
        self.assertNotIn("error", resp)
        # 判不出来就不放行：仍是 input-required，并追加了一条追问
        self.assertEqual(resp["result"]["status"]["state"], "input-required")
        self.assertEqual(len(self.db.query("SELECT 1 FROM hitl_requests")), 0)

    def test_skill_metadata_renders_prompt(self):
        task = self.send("", metadata={"skillId": "builtin.office-weekly",
                                       "skillParams": {"project": "SciAgent 平台"}})
        goal = self.fake.created[0]["goal"]
        self.assertIn("SciAgent 平台", goal)
        self.assertIn("周报", goal)
        self.assertEqual(self.fake.created[0]["brief"]["skill_id"], "builtin.office-weekly")
        self.assertEqual(task["metadata"]["skillId"], "builtin.office-weekly")

    def test_unknown_skill_rejected(self):
        resp = self.client.post("/a2a", json={
            "jsonrpc": "2.0", "id": "5", "method": "message/send",
            "params": {"message": {"parts": [{"kind": "text", "text": "x"}],
                                   "metadata": {"skillId": "nope"}}}}, headers=HDR_A)
        self.assertEqual(resp.json()["error"]["code"], -32602)

    def test_goal_text_backfills_missing_skill_param(self):
        """远端只知道目标、不知道参数名：缺参时用目标文本兜底填第一个必填参数。"""
        task = self.send("阿尔茨海默病早期生物标志物",
                         metadata={"skillId": "builtin.lit-map"})
        goal = self.fake.created[0]["goal"]
        self.assertIn("阿尔茨海默病早期生物标志物", goal)
        self.assertIn("研究现状", goal)
        self.assertEqual(task["metadata"]["skillId"], "builtin.lit-map")

    def test_missing_skill_param_rejected(self):
        # lit-compare 有 a/b 两个必填：文本只能兜底填 a，仍缺 b → 必须如实报缺
        resp = self.client.post("/a2a", json={
            "jsonrpc": "2.0", "id": "6", "method": "message/send",
            "params": {"message": {"parts": [{"kind": "text", "text": "CRISPR-Cas9"}],
                                   "metadata": {"skillId": "builtin.lit-compare",
                                                "skillParams": {}}}}}, headers=HDR_A)
        body = resp.json()
        self.assertEqual(body["error"]["code"], -32602)
        self.assertIn("b", body["error"]["data"]["missing"])

    def test_tenant_isolation(self):
        task = self.send("写综述")
        resp = self.get(task["id"], hdr=HDR_B)
        self.assertEqual(resp["error"]["code"], -32001)

    def test_cancel_marks_run_cancelled(self):
        task = self.send("跑一个很长的任务")
        run_id = self.fake.created[0]["run_id"]
        resp = self.client.post("/a2a", json={
            "jsonrpc": "2.0", "id": "7", "method": "tasks/cancel",
            "params": {"id": task["id"]}}, headers=HDR_A).json()
        self.assertNotIn("error", resp)
        self.assertEqual(resp["result"]["status"]["state"], "canceled")
        status = self.db.query("SELECT status FROM runs WHERE run_uid=?", (run_id,))
        self.assertEqual(status[0]["status"], "cancelled")

    def test_cancel_writes_frozen_terminal_event(self):
        """以前 A2A cancel 写的是 "run.cancelled"——不在冻结事件表里，
        validate_event 抛错后被 except 吞掉，那帧终态其实从未落库。
        现在复用 run.finished（status=cancelled），SSE 才会真正收尾。"""
        task = self.send("跑一个很长的任务")
        run_id = self.fake.created[0]["run_id"]
        resp = self.client.post("/a2a", json={
            "jsonrpc": "2.0", "id": "7b", "method": "tasks/cancel",
            "params": {"id": task["id"]}}, headers=HDR_A).json()
        self.assertNotIn("error", resp)
        frames = [r for r in self.db.query(
            "SELECT type,payload_json FROM run_events WHERE run_id=?", (run_id,))
            if r["type"] == "run.finished"]
        self.assertEqual(len(frames), 1, "取消必须留下恰好一帧终态事件")
        self.assertEqual(json.loads(frames[0]["payload_json"])["status"], "cancelled")

    def test_cancel_terminal_task_rejected(self):
        task = self.send("写综述")
        run_id = self.fake.created[0]["run_id"]
        self.fake.set_status(run_id, "done")
        self.wait_state(task["id"], "completed")
        resp = self.client.post("/a2a", json={
            "jsonrpc": "2.0", "id": "8", "method": "tasks/cancel",
            "params": {"id": task["id"]}}, headers=HDR_A).json()
        self.assertEqual(resp["error"]["code"], -32002)

    def test_message_after_terminal_rejected(self):
        task = self.send("写综述")
        self.fake.set_status(self.fake.created[0]["run_id"], "done")
        self.wait_state(task["id"], "completed")
        resp = self.client.post("/a2a", json={
            "jsonrpc": "2.0", "id": "9", "method": "message/send",
            "params": {"message": {"taskId": task["id"],
                                   "parts": [{"kind": "text", "text": "再加一段"}]}}},
            headers=HDR_A).json()
        self.assertEqual(resp["error"]["code"], -32004)

    def test_history_length_zero_drops_history(self):
        task = self.send("写综述")
        full = self.get(task["id"])["result"]
        self.assertTrue(full["history"])
        trimmed = self.client.post("/a2a", json={
            "jsonrpc": "2.0", "id": "10", "method": "tasks/get",
            "params": {"id": task["id"], "historyLength": 0}}, headers=HDR_A).json()
        self.assertEqual(trimmed["result"]["history"], [])

    def test_stream_puts_artifacts_before_final_frame(self):
        """顺序红线：产物帧必须在 final=true 之前，否则客户端收到 final 就断开、漏产物。"""
        task = self.send("出报告")
        run_id = self.fake.created[0]["run_id"]
        frames: list[dict] = []

        def consume() -> None:
            body = {"jsonrpc": "2.0", "id": "r1", "method": "tasks/resubscribe",
                    "params": {"id": task["id"]}}
            with self.client.stream("POST", "/a2a", json=body, headers=HDR_A) as resp:
                for raw in resp.iter_lines():
                    line = raw.decode("utf-8") if isinstance(raw, bytes) else raw
                    if line.startswith("data: "):
                        frames.append(json.loads(line[6:]))

        worker = threading.Thread(target=consume, daemon=True)
        worker.start()
        time.sleep(0.3)                                   # 等首帧 Task 落地
        path = os.path.join(self.tmp.name, "review.md")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("# 正文\n\n结果在这里。")
        self.db.execute(
            "INSERT INTO artifacts(tenant_id,run_id,name,path,sha256,size_bytes,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            ("tenant-a2a-a", run_id, "review.md", path, "abc", 20, _now()))
        self.fake.set_status(run_id, "done")
        worker.join(timeout=10)

        kinds = [f["result"]["kind"] for f in frames]
        self.assertIn("artifact-update", kinds, kinds)
        self.assertTrue(frames[-1]["result"]["final"], kinds)
        self.assertLess(kinds.index("artifact-update"), len(kinds) - 1, kinds)


# ============================================================ SSE
class StreamTest(unittest.TestCase):
    def setUp(self) -> None:
        self._old_poll = a2a_mod.POLL_SECONDS
        a2a_mod.POLL_SECONDS = 0.05

        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "a2a.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        # 任务一创建 run 就是 done → 流能立刻收敛，测试不会挂
        self.fake = FakeRuns(self.db, initial_status="done")
        self.app.state.a2a = A2AService(self.db, self.bus, self.fake)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        a2a_mod.POLL_SECONDS = self._old_poll
        self.db.close()
        self.tmp.cleanup()

    @staticmethod
    def _frames(lines) -> list[dict]:
        out = []
        for raw in lines:
            line = raw.decode("utf-8") if isinstance(raw, bytes) else raw
            if line.startswith("data: "):
                out.append(json.loads(line[6:]))
        return out

    def test_message_stream_frames(self):
        body = {"jsonrpc": "2.0", "id": "s1", "method": "message/stream",
                "params": {"message": {"kind": "message", "role": "user",
                                       "parts": [{"kind": "text", "text": "跑一下"}]}}}
        with self.client.stream("POST", "/a2a", json=body, headers=HDR_A) as resp:
            self.assertEqual(resp.status_code, 200)
            self.assertIn("text/event-stream", resp.headers["content-type"])
            frames = self._frames(resp.iter_lines())

        self.assertTrue(frames)
        for f in frames:
            self.assertEqual(f["jsonrpc"], "2.0")
            self.assertEqual(f["id"], "s1")
            self.assertIn("kind", f["result"])
        # 首帧是 Task 快照
        self.assertEqual(frames[0]["result"]["kind"], "task")
        # 末帧是 final=True 的 status-update
        last = frames[-1]["result"]
        self.assertEqual(last["kind"], "status-update")
        self.assertTrue(last["final"])
        self.assertEqual(last["status"]["state"], "completed")
        # 顺序：产物帧必须排在终态帧之前（否则客户端收到 final 就断开，会漏产物）
        kinds = [f["result"]["kind"] for f in frames]
        if "artifact-update" in kinds:
            self.assertLess(kinds.index("artifact-update"), len(kinds) - 1)

    def test_task_not_found_stream_returns_error_frame(self):
        body = {"jsonrpc": "2.0", "id": "s2", "method": "tasks/resubscribe",
                "params": {"id": "task_missing"}}
        with self.client.stream("POST", "/a2a", json=body, headers=HDR_A) as resp:
            frames = self._frames(resp.iter_lines())
        self.assertTrue(frames)
        self.assertIn("error", frames[-1])
        self.assertEqual(frames[-1]["error"]["code"], -32001)


if __name__ == "__main__":
    unittest.main()
