"""工具代理测试：发现工具、按路径读取、模型自选调用、资料注入、失败降级。

用假插件运行时，不起真实 MCP 进程（真实接入见 test_mcp.py）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("SCILOOP_ENV", "ci")
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from apps.api.orchestration.tools import (ToolBroker, build_material,  # noqa: E402
                                         decide_and_run, extract_paths,
                                         list_directory, read_local_file,
                                         split_targets)


class FakePlugins:
    """最小插件运行时替身：只需要 list_plugins / invoke。"""

    def __init__(self, tools=None, payload=None, fail=None):
        self.tools = tools if tools is not None else [
            {"name": "read_text_file",
             "description": "读取文本文件",
             "input_schema": {"properties": {"path": {"type": "string"}}}},
            {"name": "list_directory",
             "description": "列出目录",
             "input_schema": {"properties": {"path": {"type": "string"}}}},
        ]
        self.payload = payload if payload is not None else "文件内容：a,b,c"
        self.fail = fail
        self.calls: list[tuple[str, str, dict]] = []
        #: 记录 broker 传下来的工作空间根目录（路径围栏的入参）
        self.roots: list[str] = []

    def list_plugins(self, tenant_id):
        return [{
            "plugin_id": "mcp.fs", "name": "文件系统", "enabled": True,
            "entry_type": "mcp",
            "tools": [t["name"] for t in self.tools],
            "tool_meta": self.tools,
        }]

    def invoke(self, tenant_id, plugin_id, tool, params, workspace_root=""):
        self.calls.append((plugin_id, tool, dict(params)))
        self.roots.append(workspace_root)
        if self.fail:
            return {"error": self.fail, "message": self.fail}
        if self.payload is None:
            return {"error": "NOT_FOUND", "message": "文件不存在"}
        return {"text": self.payload, "is_error": False, "raw": {}}


class FakeLLM:
    available = True

    def __init__(self, decisions):
        self.decisions = list(decisions)
        self.seen: list[str] = []

    def chat(self, messages, max_tokens=300, attempts=3):
        self.seen.append(messages[-1]["content"])
        if self.decisions:
            return json.dumps(self.decisions.pop(0), ensure_ascii=False)
        return json.dumps({"done": True})


class ExtractPathsTest(unittest.TestCase):
    def test_finds_existing_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False,
                                         encoding="utf-8") as fh:
            fh.write("a,b\n1,2\n")
            path = fh.name
        try:
            self.assertIn(path, extract_paths(f"读一下 {path} 里有什么"))
        finally:
            os.unlink(path)

    def test_ignores_nonexistent(self):
        self.assertEqual(extract_paths(r"分析 D:\nope\missing.csv"), [])

    def test_ignores_version_like(self):
        self.assertEqual(extract_paths("分析 GPT-4.1 的表现"), [])

    def test_split_files_and_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            f = d / "a.csv"
            f.write_text("x", encoding="utf-8")
            sub = d / "sub"
            sub.mkdir()
            files, dirs = split_targets(f"{d} 分析 {f} 与 {sub}")
            self.assertIn(str(f), files)
            self.assertIn(str(sub), dirs)
            self.assertNotIn(str(sub), files)


class BrokerTest(unittest.TestCase):
    def test_specs_from_tool_meta(self):
        b = ToolBroker(FakePlugins(), "t")
        specs = b.specs()
        self.assertEqual([s.tool for s in specs], ["read_text_file", "list_directory"])
        self.assertIn("path", specs[0].signature())

    def test_read_local_file(self):
        b = ToolBroker(FakePlugins(payload="hello"), "t")
        text, ref, err = read_local_file(b, "/tmp/x.txt")
        self.assertEqual(text, "hello")
        self.assertEqual(err, "")
        self.assertIn("read_text_file", ref)

    def test_no_read_tool_returns_error(self):
        b = ToolBroker(FakePlugins(tools=[{"name": "list_directory"}]), "t")
        text, ref, err = read_local_file(b, "/tmp/x.txt")
        self.assertEqual(text, "")
        self.assertIn("没有可用", err)

    def test_invoke_error_is_reported(self):
        b = ToolBroker(FakePlugins(fail="boom"), "t")
        out = b.invoke(b.specs()[0], {"path": "x"})
        self.assertFalse(out["ok"])
        self.assertIn("boom", out["error"])

    def test_workspace_root_is_forwarded(self):
        """工作空间绑定目录后，根目录必须一路传到 invoke——断了围栏就是摆设。"""
        plugins = FakePlugins(payload="ok")
        b = ToolBroker(plugins, "t", workspace_root="/lab/perovskite")
        b.invoke(b.specs()[0], {"path": "/lab/perovskite/a.md"})
        self.assertEqual(plugins.roots, ["/lab/perovskite"])

    def test_no_workspace_root_means_unrestricted(self):
        plugins = FakePlugins(payload="ok")
        b = ToolBroker(plugins, "t")
        b.invoke(b.specs()[0], {"path": "/etc/passwd"})
        self.assertEqual(plugins.roots, [""])

    def test_events_published(self):
        events = []
        b = ToolBroker(FakePlugins(payload="hi"), "t",
                       publish=lambda e, n, p, k: events.append((e, p)))
        b.invoke(b.specs()[0], {"path": "x"})
        types = [e for e, _ in events]
        self.assertEqual(types, ["tool.call", "tool.result"])
        self.assertTrue(events[1][1]["ok"])

    def test_broker_without_runtime_is_inert(self):
        b = ToolBroker(None, "t")
        self.assertEqual(b.specs(), [])
        self.assertFalse(b.enabled)


class MaterialTest(unittest.TestCase):
    def test_build_and_truncate(self):
        blocks = [("a.txt", "x" * 100), ("b.txt", "y" * 100)]
        out = build_material(blocks, limit=120)
        self.assertIn("a.txt", out)
        self.assertLessEqual(len(out), 140)
        self.assertNotIn("y" * 100, out)

    def test_empty_blocks(self):
        self.assertEqual(build_material([]), "")
        self.assertEqual(build_material([("a", "")]), "")


class DecideTest(unittest.TestCase):
    def test_model_picks_tool_then_done(self):
        plugins = FakePlugins(payload="设备编号,温度\nA1,36.5")
        llm = FakeLLM([
            {"tool": "mcp.fs:read_text_file", "args": {"path": "D:\\data.csv"}},
            {"done": True},
        ])
        broker = ToolBroker(plugins, "t")
        out = decide_and_run(broker, llm, "分析我的实验数据")
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0]["ok"])
        self.assertIn("温度", out[0]["text"])
        self.assertEqual(plugins.calls[0][1], "read_text_file")

    def test_unknown_tool_is_skipped(self):
        llm = FakeLLM([{"tool": "nope:whatever", "args": {}}, {"done": True}])
        broker = ToolBroker(FakePlugins(), "t")
        self.assertEqual(decide_and_run(broker, llm, "x"), [])

    def test_no_llm_returns_empty(self):
        self.assertEqual(decide_and_run(ToolBroker(FakePlugins(), "t"), None, "x"), [])

    def test_no_tools_returns_empty(self):
        self.assertEqual(decide_and_run(ToolBroker(None, "t"), FakeLLM([]), "x"), [])


class EchoLLM:
    """把读到的资料回显进正文，用来断言「资料确实进了提示词」。"""

    available = True

    def __init__(self):
        self.user_messages: list[str] = []

    def chat(self, messages, max_tokens=2000, attempts=3):
        self.user_messages.append(messages[-1]["content"])
        content = messages[-1]["content"]
        if "MARKER-12345" in content:
            return "# 数据分析报告\n\n读到关键数据：MARKER-12345\n- 温度 36.5"
        return "# 数据分析报告\n\n没有读到资料"


class ExecutorIntegrationTest(unittest.TestCase):
    """端到端：目标里带本地路径 → 经工具读取 → 资料进入生成内容。"""

    def setUp(self):
        from apps.api.audit import AuditLog
        from apps.api.db import SqliteDatabase
        from apps.api.events import EventBus
        from apps.api.schema import initialize_all
        from apps.api.services.runs import RunService

        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "tools.db"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.runs = RunService(self.db, self.bus, self.audit)
        self.llm = EchoLLM()

    def tearDown(self):
        try:
            self.db.close()
        finally:
            self.tmp.cleanup()

    def _executor(self, plugins):
        from apps.api.orchestration.executor import OrchestratorExecutor
        return OrchestratorExecutor(
            self.db, self.bus, self.runs, env="ci",
            llm_factory=lambda: self.llm, hitl_enabled=False, plugins=plugins)

    def test_action_channel_reads_file_via_tool(self):
        src = Path(self.tmp.name) / "data.csv"
        src.write_text("设备编号,温度\nA1,36.5\n", encoding="utf-8")
        outdir = Path(self.tmp.name) / "out"
        outdir.mkdir()

        plugins = FakePlugins(payload="设备编号,温度\nA1,36.5\nMARKER-12345")
        goal = f"{outdir} 分析 {src} 的数据并生成一份报告文档"
        rid = self.runs.create(_principal(), goal, {}, None, None, 0, None)["run_id"]

        self._executor(plugins)._execute(rid, "t-tool", goal, "{}")

        rows = self.db.query("SELECT status FROM runs WHERE run_uid=?", (rid,))
        self.assertEqual(rows[0]["status"], "completed")
        docx_files = list(outdir.glob("*.docx"))
        self.assertEqual(len(docx_files), 1, docx_files)

        from docx import Document
        text = "\n".join(p.text for p in Document(str(docx_files[0])).paragraphs)
        self.assertIn("MARKER-12345", text)         # 资料确实进了提示词
        self.assertTrue(any("MARKER-12345" in m for m in self.llm.user_messages))

        evs = self.db.query(
            "SELECT type, node FROM run_events WHERE run_id=? AND type IN "
            "('tool.call','tool.result')", (rid,))
        self.assertTrue(evs, "应发出 tool.call / tool.result 事件")

    def test_literature_intake_seeds_evidence(self):
        from apps.api.orchestration.context import RunContext
        src = Path(self.tmp.name) / "notes.md"
        src.write_text("实验结论：温度升高时活性下降。", encoding="utf-8")

        ctx = RunContext(run_id="r-intake", tenant_id="t-tool", goal=f"分析 {src} 的结论")
        ex = self._executor(FakePlugins(payload="实验结论：温度升高时活性下降。"))
        emitted: list[str] = []
        orig = ex._emit
        ex._emit = lambda rid, etype, node, payload, event_key=None: (
            emitted.append(etype), orig(rid, etype, node, payload, event_key))
        ex._intake_local_paths("r-intake", "t-tool", ctx)

        self.assertEqual(len(ctx.evidence), 1)
        self.assertEqual(ctx.evidence[0]["source"], "mcp")
        self.assertIn("温度升高", ctx.evidence[0]["abstract"])
        self.assertIn("tool.result", emitted)

    def test_directory_only_uses_list_tool(self):
        outdir = Path(self.tmp.name) / "onlydir"
        outdir.mkdir()
        plugins = FakePlugins(payload="[FILE] a.txt\n[DIR] sub")
        ex = self._executor(plugins)
        material = ex._gather_material("r-dir", "t-tool", f"{outdir} 看看目录里有什么", 
                                       ex._broker("r-dir", "t-tool"))
        self.assertIn("a.txt", material)
        self.assertEqual(plugins.calls[0][1], "list_directory")

    def test_literature_intake_without_tool_is_honest(self):
        from apps.api.orchestration.context import RunContext
        src = Path(self.tmp.name) / "notes.md"
        src.write_text("x", encoding="utf-8")
        ctx = RunContext(run_id="r-x", tenant_id="t-tool", goal=f"分析 {src}")
        self._executor(FakePlugins(tools=[]))._intake_local_paths("r-x", "t-tool", ctx)
        self.assertEqual(ctx.evidence, [])
        self.assertTrue(any("未接入文件读取工具" in n for n in ctx.notes))


def _principal():
    from apps.api.security import Principal
    return Principal(tenant_id="t-tool", user_id="u", roles=("user",))


if __name__ == "__main__":
    unittest.main()
