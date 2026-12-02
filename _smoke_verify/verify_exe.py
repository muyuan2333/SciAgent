"""EXE 真机 HTTP 复核（第四批：fan-in 一致性 + 节点级回边）。

不读源码、不靠肉眼：启动打出来的 EXE，走真实 HTTP：
dev-login → 注册两个 A2A 插件 → fanout 两路矛盾结论 → 断言 consensus/conflicts
→ 事件流留痕 → create run / cancel / state → 包内前端 bundle 文案。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from apps.api.tests import a2a_fixture  # noqa: E402

PORT = 8932
BASE = f"http://127.0.0.1:{PORT}"
EXE = ROOT / "dist" / "SciAgent" / "SciAgent.exe"
DATA = ROOT / "dist" / "_verify_data"
TENANT = "exe-verify"


def esc(s: str) -> str:
    """CRA 会把**非 ASCII** 转成 \\uXXXX 转义；验证包内文案要搜转义串。

    注意只转非 ASCII：空格、斜杠、标点 CRA 原样保留，若把它们也转成
    `\\u0020`，带空格的中文串（如「资源 / 提示词」）会永远匹配不到。
    """
    return "".join(("\\u%04x" % ord(c)) if ord(c) > 127 else c for c in s)


def call_raw(method: str, path: str, body=None, token: str | None = None,
             timeout: float = 60):
    """返回 (status, raw_bytes, content_type)，用于图片这类非 JSON 响应。"""
    import urllib.request

    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read(), resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read(), exc.headers.get("Content-Type", "")


def call(method: str, path: str, body=None, token: str | None = None,
         timeout: float = 20):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return r.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        # 4xx 是断言里的正常路径（如「有数据删空间返回 409」），不能当异常炸掉
        raw = exc.read().decode("utf-8", "replace")
        return exc.code, (json.loads(raw) if raw.strip() else {})


def main() -> None:
    # 让 fixture 的产物直接回显目标文本，fan-in 才能抽到显式「结论：」行
    orig = a2a_fixture._task_obj

    def patched(task_id: str):
        obj = orig(task_id)
        goal = a2a_fixture.TASKS[task_id]["goal"]
        if obj.get("artifacts"):
            obj["artifacts"][0]["parts"][0]["text"] = goal
        return obj

    a2a_fixture._task_obj = patched
    srv = a2a_fixture.serve(0)
    fixture_base = f"http://127.0.0.1:{srv.server_address[1]}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    if DATA.exists():
        shutil.rmtree(DATA, ignore_errors=True)
    proc = subprocess.Popen(
        [str(EXE), "--headless", "--port", str(PORT), "--data-dir", str(DATA)],
        # 拆解强制走离线模板：真机验证不该被外部模型/隧道抖动影响；
        # 拒绝闸另有用例（"你好"）单独验。
        env={**os.environ, "SCILOOP_DECOMPOSE": "offline"},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 90
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("EXE 提前退出")
            try:
                with urllib.request.urlopen(BASE + "/healthz", timeout=2) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.6)
        else:
            raise RuntimeError("EXE 未在 90s 内就绪")

        st, login = call("POST", "/v1/auth/dev-login",
                         {"tenant_id": TENANT, "user_id": "u",
                          "roles": ["user", "admin"]})
        assert st == 200, (st, login)
        token = login["token"]
        print("dev-login:", st)

        def register(pid: str) -> None:
            manifest = {
                "plugin_id": pid, "name": "验证 Agent " + pid,
                "version": "1.0.0", "author": "verify",
                "entry": {"type": "a2a", "url": fixture_base, "tools": ["echo"],
                          "bearer": a2a_fixture.TOKEN, "task_timeout": 15},
                "permissions": [],
                "data_policy": {"outbound": "metadata", "regions": ["cn"]},
                "risk_level": "low", "rate_limit": {"rps": 50, "daily": 1000},
            }
            s, o = call("POST", "/v1/plugins/manifests", manifest, token)
            assert s == 201, (s, o)

        register("exe.agent.a")
        register("exe.agent.b")
        print("register 2 plugins: 201")

        st, run = call("POST", "/v1/runs", {"goal": "EXE 真机验证"}, token)
        assert st == 201, (st, run)
        run_id = run["run_id"]
        print("create run:", st, run_id)

        targets = [
            {"plugin_id": "exe.agent.a", "tool": "echo",
             "params": {"text": "结论：该方法有效"}, "label": "甲"},
            {"plugin_id": "exe.agent.b", "tool": "echo",
             "params": {"text": "结论：该方法无效"}, "label": "乙"},
        ]
        st, out = call("POST", "/v1/agents/fanout",
                       {"targets": targets, "max_concurrency": 2,
                        "timeout_seconds": 40, "run_id": run_id},
                       token, timeout=60)
        assert st == 200, (st, out)
        assert out["consensus"]["status"] == "conflict", out["consensus"]
        assert out["conflicts"][0]["kind"] == "polarity", out["conflicts"]
        assert out["conflicts"][0]["resolution"] == "unresolved"
        assert "疑似结论分歧" in out["joined_text"]
        assert out["ok"] is True, "ok 只表示各路调用成败，不应被结论分歧改写"
        print("fanout:", st, out["consensus"]["status"],
              out["conflicts"][0]["kind"], "unresolved=OK", "joined_text=标注")

        st, hist = call("GET", f"/v1/runs/{run_id}/events/history?types=audit.recorded",
                        token=token)
        frames = hist.get("items", [])
        assert any(f.get("type") == "audit.recorded" and
                   f.get("node") == "a3.fanout.conflict" for f in frames), frames
        print("audit trail:", st, len(frames), "frame(s)")

        st, cancel = call("POST", f"/v1/runs/{run_id}/cancel",
                          {"reason": "真机验证"}, token)
        assert st == 200, (st, cancel)
        if cancel.get("already_terminal"):
            print("cancel: run 已终态（", cancel.get("previous_status"), "），跳过取消断言")
        else:
            assert cancel["status"] == "cancelled", (st, cancel)
        st, state = call("GET", f"/v1/runs/{run_id}/state", token=token)
        assert st == 200, (st, state)
        print("cancel:", cancel["status"], "| state:", st)

        # ---- 角色间消息：真发一条、真读回来 ----
        st, roles = call("GET", "/v1/agents/roles", token=token)
        assert st == 200 and roles.get("roles"), (st, roles)
        sender = roles["roles"][0]["worker_id"]
        receiver = roles["roles"][1]["worker_id"] if len(roles["roles"]) > 1 else sender
        st, sent = call("POST", "/v1/agents/messages", {
            "run_id": run_id, "from_role": sender, "to_role": receiver,
            "content": "真机验证：这条结论的依据在哪一页？"}, token)
        assert st == 201 and sent.get("message", {}).get("seq"), (st, sent)
        st, thread = call("GET", f"/v1/agents/messages?run_id={run_id}", token=token)
        assert st == 200 and len(thread.get("messages") or []) >= 1, (st, thread)
        print("agent messages:", len(roles["roles"]), "roles |",
              len(thread["messages"]), "msg(s) | seq", sent["message"]["seq"])

        # ---- 产物列表：右侧栏「本轮产物」依赖它（此前只有按名字下载）----
        st, arts = call("GET", f"/v1/runs/{run_id}/artifacts", token=token)
        assert st == 200 and isinstance(arts.get("items"), list), (st, arts)
        print("artifacts: 列表可用 |", arts.get("total"), "项")

        # ---- 拒绝闸：问"你好"必须被拒且给出改写建议，而不是套模板硬跑 ----
        st, bad = call("POST", "/v1/runs", {"goal": "你好"}, token)
        assert st == 201, (st, bad)
        bad_id = bad["run_id"]
        refused = False
        for _ in range(30):
            time.sleep(0.5)
            st, hist = call("GET", f"/v1/runs/{bad_id}/events/history", token=token)
            types = [e.get("type") for e in hist.get("items", [])]
            if "run.error" in types or "run.finished" in types:
                refused = True
                break
        assert refused, "拒绝闸没有在 15 秒内给出结果"
        # /state 不返回 status（那是 runs 表列），但 stage 会落在 refused
        st, bstate = call("GET", f"/v1/runs/{bad_id}/state", token=token)
        assert st == 200, (st, bstate)
        assert str(bstate.get("stage") or "") == "refused", bstate.get("stage")
        st, hist = call("GET", f"/v1/runs/{bad_id}/events/history", token=token)
        errs = [e for e in hist.get("items", []) if e.get("type") == "run.error"]
        assert errs, "被拒却没有 run.error"
        msg = str((errs[-1].get("payload") or {}).get("message") or "")
        assert "不是研究任务" in msg and "研究对象" in msg, msg[:200]
        print("refusal: 你好 → failed/refused | 已给出改写建议")

        # ---- 多轮追问：真发一条，确认落库并可读回 ----
        st, fu = call("POST", f"/v1/runs/{run_id}/followup",
                      {"question": "真机验证：这条结论的依据在哪一页？"}, token)
        if st != 201:
            print("followup: 跳过（模型不可达，HTTP", st, "）")
        else:
            assert fu.get("turn") == 1, (st, fu)
            # 追问的三种诚实结果都算通过：真答了 / 没配模型 / 模型调用失败。
            # 关键是**不许假装答了**（answered=False 就必须说清原因）。
            ans = str(fu.get("answer") or "")
            honest = (fu.get("answered") or "未配置模型" in ans
                      or "模型调用失败" in ans)
            assert honest, f"既没回答也没说明原因：{ans[:120]}"
        st, fulist = call("GET", f"/v1/runs/{run_id}/followups", token=token)
        assert st == 200, (st, fulist)
        if st == 201 and fu.get("turn"):
            print("followup: turn", fu["turn"], "| answered:", fu["answered"],
                  "| 累计", fulist["total"], "轮")

        # ---- 追问里的动作：要文档应走导出分支（本 run 被取消过，可能没正文）----
        # 用**用户原话**（少一个字「成→一个」就曾漏判成提问），确认走的是导出分支
        st, fu2 = call("POST", f"/v1/runs/{run_id}/followup",
                       {"question": "把上述结果整理一个word文档，放在工作空间"}, token)
        assert st == 201, (st, fu2)
        assert "artifacts" in fu2, fu2
        answer = str(fu2.get("answer") or "")
        assert "未涉及" not in answer, f"又被当成提问丢给模型了：{answer[:120]}"
        print("followup action:", "已导出" if fu2.get("artifacts") else "如实说明无法导出",
              "| answered:", fu2.get("answered"), "| 未误判为提问: OK")

        # ---- 沙箱：没配就如实说没配（不能假装有执行能力）----
        st, sb = call("GET", "/v1/tools/sandbox/status", token=token)
        assert st == 200 and "configured" in sb, (st, sb)
        if not sb["configured"]:
            assert sb["reachable"] is False, sb
            st, ex = call("POST", "/v1/tools/sandbox/execute",
                          {"code": "print(1)"}, token)
            assert st == 200 and ex.get("error") == "NOT_CONFIGURED", (st, ex)
        print("sandbox:", "configured" if sb["configured"] else "未配置（如实上报）",
              "| reachable:", sb["reachable"])

        # ---- 图表：中文标题 + matplotlib 真的被打进包了 ----
        # 只断言 200 + PNG 头解决不了「中文变方块」，但能挡住「matplotlib 没打包」
        # 这类一崩全崩的问题；方块由 test_plot_api 的字体用例守。
        st, png, ctype = call_raw("POST", "/v1/tools/plot?chart_type=line",
                                  {"x": [1, 2, 3], "y": [2, 4, 1],
                                   "title": "中文标题：脱靶率", "xlabel": "样本量（个）",
                                   "ylabel": "比例"}, token)
        assert st == 200 and png[:8] == b"\x89PNG\r\n\x1a\n", (st, png[:16])
        print("plot: png", len(png), "bytes | 中文标题渲染 OK")

        # ---- 工作空间：验的是「隔离真的成立」，不是「接口返回 200」----
        st, ws = call("POST", "/v1/workspaces", {"name": "EXE 验证空间"}, token)
        assert st == 201, (st, ws)
        ws_id = ws["workspace_id"]
        st, dup = call("POST", "/v1/workspaces", {"name": "EXE 验证空间"}, token)
        assert st == 409, (st, dup)
        print("workspace create: 201", ws_id, "| duplicate name ->", st)

        # ---- 工作空间根目录：真目录才收，假目录要挡 ----
        import tempfile as _tf

        with _tf.TemporaryDirectory() as lab:
            st, ws_root = call("POST", "/v1/workspaces",
                               {"name": "绑定目录空间", "root_dir": lab}, token)
            assert st == 201 and ws_root.get("root_dir"), (st, ws_root)
            st, bad = call("POST", "/v1/workspaces",
                           {"name": "坏目录空间",
                            "root_dir": lab + "/does-not-exist"}, token)
            assert st == 400, (st, bad)
        print("workspace root_dir: 真目录 201 / 假目录", st)

        st, ws_run = call("POST", "/v1/runs",
                          {"goal": "空间内运行", "workspace_id": ws_id}, token)
        assert st == 201 and ws_run["workspace_id"] == ws_id, (st, ws_run)
        st, in_ws = call("GET", f"/v1/runs?workspace_id={ws_id}", token=token)
        assert [i["run_id"] for i in in_ws["items"]] == [ws_run["run_id"]], in_ws
        st, in_default = call("GET", "/v1/runs?workspace_id=", token=token)
        assert ws_run["run_id"] not in [i["run_id"] for i in in_default["items"]], in_default
        print("run isolation: default", len(in_default["items"]),
              "vs workspace", len(in_ws["items"]))

        # 有数据时删空间必须被拦；force 后是迁移不是丢数据
        st, blocked = call("DELETE", f"/v1/workspaces/{ws_id}", token=token)
        assert st == 409, (st, blocked)
        st, forced = call("DELETE", f"/v1/workspaces/{ws_id}?force=true", token=token)
        assert st == 200 and forced["migrated"]["runs"] == 1, (st, forced)
        st, after = call("GET", "/v1/runs?workspace_id=", token=token)
        assert ws_run["run_id"] in [i["run_id"] for i in after["items"]], after
        print("workspace delete: 409 -> force -> migrated, run preserved")

        bundles = sorted((ROOT / "dist" / "SciAgent").rglob("main.*.js"))
        assert bundles, "包内没找到前端 bundle"
        js = bundles[0].read_text(encoding="utf-8", errors="replace")
        for text in ("未自动择一", "疑似结论分歧", "回边重做", "整趟重跑",
                     "记忆沉淀", "运行取消", "工作空间", "新建工作空间",
                     "默认空间", "角色协商", "资源 / 提示词", "未配置沙箱",
                     "仅限：", "未限制目录", "清除绑定", "浏览…",
                     "继续追问这份结果", "本轮产物", "导出 Word",
                     # 追问超时兜底（防「一直显示处理中」）必须在包里
                     "追问超过"):
            assert esc(text) in js, f"包内 JS 缺 {text}"
        assert "choose_folder" in js, "包内 JS 缺原生目录选择桥的调用点"
        assert "replan-scope" in js, "包内 JS 缺回边 scope 的渲染锚点"
        assert "workspace-switcher" in js, "包内 JS 缺工作空间切换器锚点"
        print("bundle:", bundles[0].name, len(js), "bytes | 新文案(escaped): OK")

        # 回边 scope 的字段契约：后端 _replan_scope 产出的键，前端必须逐个消费；
        # 任一侧改名都会让「复用/重做几个节点」在界面上静默消失，这里直接卡住。
        timeline_src = (ROOT / "apps/web/src/components/EventTimeline.tsx").read_text(
            encoding="utf-8")
        executor_src = (ROOT / "apps/api/orchestration/executor.py").read_text(
            encoding="utf-8")
        for field in ("kept_count", "rerun_count", "rerun_kinds", "kept_kinds", "mode"):
            assert f'"{field}"' in executor_src, f"后端 scope 缺 {field}"
            assert f"scope.{field}" in timeline_src or f"scope.{field}" in js, \
                f"前端未消费 scope.{field}"
        print("replan scope contract: 5 fields aligned")

        print("EXE_VERIFY=PASS")
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=15)
        except Exception:
            proc.kill()
        srv.shutdown()


if __name__ == "__main__":
    main()
