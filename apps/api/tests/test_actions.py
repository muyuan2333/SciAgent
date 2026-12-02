"""通用任务通道测试：建文档 / 写程序 / 复制文件必须真的被执行，而不是变成综述。

对应问题：A9 流水线只有「检索 → 写综述」一条路，「在桌面新建一个 Word 文档」
被当成研究主题，命中 0 条后输出一篇「证据不足」的综述。本测试覆盖：
- 意图判定：动作请求 vs 科研请求 vs 带附件分析
- 路径解析：桌面/下载/显式路径，系统目录拒绝写入
- 落盘：docx 真实可打开、不覆盖同名、无模型时不伪造正文
- 执行器接线：action 类 run 不进入 DAG，直接产出产物并终态 completed
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

from apps.api.audit import AuditLog
from apps.api.db import SqliteDatabase
from apps.api.events import EventBus
from apps.api.orchestration.actions import (
    ActionPathError, build_filename, classify_category, classify_intent,
    detect_format, is_blank_request, known_folder, resolve_target_dir,
    run_action, unique_path)
from apps.api.orchestration.executor import OrchestratorExecutor
from apps.api.schema import initialize_all
from apps.api.services.runs import RunService


class FakeLLM:
    available = True

    def __init__(self, text: str = "# 周报\n\n- 完成接口联调\n- 修复 3 个缺陷") -> None:
        self.text = text
        self.calls = 0

    def chat(self, messages, max_tokens=2000, attempts=3):
        self.calls += 1
        return self.text


class TestClassifyCategory(unittest.TestCase):
    def test_three_categories(self):
        cases = {
            "梳理 CRISPR 脱靶检测方法的证据等级与争议点": "literature",
            "在桌面上新建一个Word空文档": "office",
            "生成一份实验数据分析报告": "office",
            "写一个批量重命名的 Python 脚本": "code",
            "帮我修一下这段代码的报错": "code",
            "分析这段代码的性能": "literature",   # 只分析不改代码 → 不归代码开发
        }
        for goal, expected in cases.items():
            cat, reason = classify_category(goal)
            self.assertEqual(cat, expected, f"{goal} → {cat}（{reason}）")

    def test_user_forced_category_wins(self):
        self.assertEqual(
            classify_category("随便写点什么", {"category": "code"})[0], "code")
        self.assertEqual(
            classify_category("写一个 Python 脚本", {"category": "office"})[0], "office")
        self.assertEqual(
            classify_category("写一个 Python 脚本", {"category": "literature"})[0],
            "literature")

    def test_unknown_forced_category_ignored(self):
        cat, reason = classify_category("在桌面新建一个空文档", {"category": "teleport"})
        self.assertEqual(cat, "office")
        self.assertIn("动作", reason)

    def test_category_outcome_file_ext(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = run_action(goal=f"{tmp} 写一个程序", brief={}, llm=None,
                             run_id="r1", category="code")
            self.assertTrue(out.ok, out.message)
            self.assertTrue(out.path.endswith(".py"), out.path)
            self.assertEqual(out.category, "code")


class TestClassifyIntent(unittest.TestCase):
    def test_action_requests(self):
        for goal in (
            "在桌面上新建一个Word空文档",
            "写一个简单的程序",
            "帮我生成一份周报文档",
            "复制一份文件到桌面",
            "在桌面新建一个文件夹叫实验数据",
        ):
            intent, reason = classify_intent(goal)
            self.assertEqual(intent, "action", f"{goal} 应判为动手任务（{reason}）")

    def test_research_requests(self):
        for goal in (
            "写一篇关于深度学习的文献综述",
            "检索阿尔茨海默病早期标志物的研究进展",
            "帮我看一下这份文档讲了什么",
            "分析上传的文档并总结要点",
        ):
            intent, _ = classify_intent(goal)
            self.assertEqual(intent, "research", goal)

    def test_attachment_without_verb_is_research(self):
        intent, reason = classify_intent("这份文档说了什么", {"file_ids": ["f1"]})
        self.assertEqual(intent, "research")
        self.assertIn("附件", reason)

    def test_empty_goal_is_research(self):
        self.assertEqual(classify_intent("")[0], "research")


class TestPathResolution(unittest.TestCase):
    def test_default_is_desktop(self):
        self.assertEqual(resolve_target_dir("新建一个Word空文档").name.lower(),
                         known_folder("desktop").name.lower())

    def test_downloads_keyword(self):
        self.assertEqual(resolve_target_dir("把文档放到下载文件夹"),
                         known_folder("downloads"))

    def test_explicit_windows_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            goal = f"{tmp} 新建一个 txt 文本文件"
            self.assertEqual(str(resolve_target_dir(goal)).replace("/", "\\").lower(),
                             str(Path(tmp)).replace("/", "\\").lower())

    def test_explicit_path_with_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            goal = f"{tmp}\\a.docx 新建一个文档"
            self.assertEqual(str(resolve_target_dir(goal)).lower(),
                             str(Path(tmp)).lower())


class TestFormatAndName(unittest.TestCase):
    def test_detect_format(self):
        self.assertEqual(detect_format("新建一个Word空文档"), "docx")
        self.assertEqual(detect_format("写一个 python 脚本"), "py")
        self.assertEqual(detect_format("生成一份表格 excel"), "xlsx")
        self.assertEqual(detect_format("写一份 markdown 说明"), "md")

    def test_build_filename_quoted(self):
        self.assertEqual(build_filename("新建一个「项目计划」文档", "docx"), "项目计划.docx")

    def test_build_filename_explicit_ext(self):
        self.assertEqual(build_filename("新建 report.md 文档", "docx"), "report.md")

    def test_build_filename_from_topic(self):
        self.assertEqual(build_filename("在桌面上新建一份关于本周项目进展的周报文档", "docx"),
                         "关于本周项目进展的周报.docx")

    def test_quoted_topic_is_not_filename(self):
        # 「SciAgent 平台」是主题不是文件名，别把主题丢了
        self.assertEqual(
            build_filename("在桌面新建一份关于「SciAgent 平台」的周报文档，本周重点包含：接入 Skill 机制。",
                           "docx"),
            "关于SciAgent平台的周报.docx")

    def test_quoted_with_extension_is_filename(self):
        self.assertEqual(build_filename("新建一个「接口文档.docx」", "docx"), "接口文档.docx")

    def test_quoted_after_jiao_is_filename(self):
        self.assertEqual(build_filename("新建一个文件夹叫「实验数据」", "docx"), "实验数据.docx")

    def test_build_filename_blank_falls_back(self):
        self.assertEqual(build_filename("在桌面上新建一个Word空文档", "docx"), "新建文档.docx")

    def test_docx_renders_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            md = "# 周报\n\n| 项目 | 数量 |\n| --- | --- |\n| 已完成 | 3 |\n\n小结段落"
            out = run_action(goal=f"{tmp} 写一份周报文档", brief={},
                             llm=FakeLLM(md), run_id="r1")
            from docx import Document
            doc = Document(out.path)
            self.assertEqual(len(doc.tables), 1)
            self.assertEqual(doc.tables[0].cell(1, 0).text, "已完成")
            self.assertEqual(doc.tables[0].cell(1, 1).text, "3")
            # 表格行不能同时变成正文段落
            self.assertFalse(any("已完成 | 3" in p.text for p in doc.paragraphs))

    def test_docx_renders_bold(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = run_action(goal=f"{tmp} 写一份周报文档", brief={},
                             llm=FakeLLM("# 周报\n\n**汇报人：** 张三\n\n- 完成联调"),
                             emit=None, run_id="r1")
            from docx import Document
            doc = Document(out.path)
            texts = [p.text for p in doc.paragraphs]
            self.assertIn("汇报人： 张三", texts)         # 星号被还原成粗体
            self.assertFalse(any("**" in t for t in texts))
            bold_runs = [r for p in doc.paragraphs for r in p.runs if r.bold]
            self.assertTrue(bold_runs)

    def test_blank_request(self):
        self.assertTrue(is_blank_request("新建一个Word空文档"))
        self.assertFalse(is_blank_request("写一份周报"))

    def test_unique_path_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "a.txt").write_text("x", encoding="utf-8")
            self.assertEqual(unique_path(d, "a.txt").name, "a (1).txt")
            self.assertEqual(unique_path(d, "a.txt", overwrite=True).name, "a.txt")


class TestRunAction(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.events: list[tuple[str, str, dict]] = []

    def tearDown(self):
        self.tmp.cleanup()

    def _emit(self, etype, node, payload, key=None):
        self.events.append((etype, node, payload))

    def test_blank_docx_created_and_openable(self):
        out = run_action(goal=f"{self.dir} 新建一个Word空文档", brief={},
                         llm=None, emit=self._emit, run_id="r1")
        self.assertTrue(out.ok, out.message)
        self.assertTrue(Path(out.path).is_file())
        self.assertGreater(out.size_bytes, 0)
        from docx import Document
        doc = Document(out.path)
        self.assertEqual(len(doc.paragraphs), 0)      # 空文档就是真空的

    def test_docx_content_from_llm(self):
        llm = FakeLLM("# 项目周报\n\n## 本周进展\n- 完成接口联调\n")
        out = run_action(goal=f"{self.dir} 写一份周报文档", brief={},
                         llm=llm, emit=self._emit, run_id="r1")
        self.assertTrue(out.ok)
        self.assertTrue(out.llm_used)
        self.assertEqual(llm.calls, 1)
        from docx import Document
        text = "\n".join(p.text for p in Document(out.path).paragraphs)
        self.assertIn("项目周报", text)
        self.assertIn("完成接口联调", text)

    def test_no_llm_does_not_fabricate(self):
        out = run_action(goal=f"{self.dir} 写一份周报文档", brief={},
                         llm=None, emit=self._emit, run_id="r1")
        self.assertTrue(out.ok)                      # 文件仍然建出来
        self.assertFalse(out.llm_used)
        self.assertIn("模型未配置", out.message)

    def test_python_file(self):
        llm = FakeLLM("print('hello')")
        out = run_action(goal=f"{self.dir} 写一个排序程序", brief={},
                         llm=llm, emit=self._emit, run_id="r1")
        self.assertTrue(out.ok)
        self.assertTrue(out.path.endswith(".py"))
        self.assertIn("print", Path(out.path).read_text(encoding="utf-8"))

    def test_refuse_system_dir(self):
        out = run_action(goal=r"C:\Windows 新建一个空文档", brief={},
                         llm=None, emit=self._emit, run_id="r1")
        self.assertFalse(out.ok)
        self.assertIn("拒绝", out.message)

    def test_mkdir(self):
        out = run_action(goal=f"{self.dir} 新建一个文件夹叫「实验数据」", brief={},
                         llm=None, emit=self._emit, run_id="r1")
        self.assertTrue(out.ok, out.message)
        self.assertTrue(Path(out.path).is_dir())

    def test_copy_uploaded_file(self):
        class Info:
            filename = "source.txt"

        class FileService:
            def get_file(self, tenant_id, fid):
                return Info()

            def get_file_content(self, tenant_id, fid):
                return "原始内容".encode("utf-8")

        out = run_action(goal=f"{self.dir} 复制一份文件到桌面", brief={"file_ids": ["f1"]},
                         tenant_id="t1", file_service=FileService(),
                         emit=self._emit, run_id="r1")
        self.assertTrue(out.ok, out.message)
        self.assertEqual(Path(out.path).read_text(encoding="utf-8"), "原始内容")

    def test_events_emitted(self):
        run_action(goal=f"{self.dir} 新建一个Word空文档", brief={},
                   llm=None, emit=self._emit, run_id="r1")
        nodes = {n for _, n, _ in self.events}
        self.assertEqual(nodes, {"a9.action"})


class TestExecutorRouting(unittest.TestCase):
    """确认 action 类 run 不进入 DAG：直接落盘 + completed。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "act.db"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.runs = RunService(self.db, self.bus, self.audit)

    def tearDown(self):
        try:
            self.db.close()
        finally:
            self.tmp.cleanup()

    def _executor(self):
        return OrchestratorExecutor(self.db, self.bus, self.runs, env="ci",
                                    llm_factory=lambda: None, hitl_enabled=False)

    def test_action_run_completes_without_dag(self):
        target = Path(self.tmp.name) / "out"
        target.mkdir()
        from apps.api.security import Principal
        principal = Principal(tenant_id="t-act", user_id="u1", roles=("owner",))
        created = self.runs.create(principal, f"{target} 新建一个Word空文档", {}, None, None, 0, None)
        rid = created["run_id"]

        self._executor()._execute(rid, "t-act", f"{target} 新建一个Word空文档", "{}")

        rows = self.db.query("SELECT status, stage FROM runs WHERE run_uid=?", (rid,))
        self.assertEqual(rows[0]["status"], "completed")
        self.assertEqual(rows[0]["stage"], "done")
        files = list(target.glob("*.docx"))
        self.assertEqual(len(files), 1, f"应生成 1 个 docx，实际 {files}")

        arts = self.db.query("SELECT name, path FROM artifacts WHERE run_id=?", (rid,))
        self.assertEqual(len(arts), 1)
        self.assertEqual(arts[0]["path"], str(files[0]))

    def test_research_goal_not_routed_to_action(self):
        from apps.api.security import Principal
        principal = Principal(tenant_id="t-res", user_id="u1", roles=("owner",))
        created = self.runs.create(principal, "写一篇关于深度学习的文献综述", {}, None, None, 0, None)
        rid = created["run_id"]
        # 只验证路由判定，不真跑 DAG（DAG 有独立测试）
        from apps.api.orchestration.actions import classify_intent
        self.assertEqual(classify_intent("写一篇关于深度学习的文献综述")[0], "research")
        self.assertTrue(self.db.query("SELECT 1 FROM runs WHERE run_uid=?", (rid,)))


class WorkspaceBoundDirTest(unittest.TestCase):
    """绑定工作空间目录后，动手通道不能再把文件丢到桌面。

    背景：工作空间与路径围栏是后加的，但 action 通道仍按「桌面是默认位置」的
    老假设落盘——用户把课题目录绑到 D://lab，结果文档出现在桌面上，
    等于绕过围栏。这里锁住新优先级：
    显式路径（须在根内）> 空间根目录 > 关键词已知文件夹 > 桌面。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        base = Path(self._tmp.name)
        self.root = base / "lab"
        self.root.mkdir()
        self.outside = base / "elsewhere"
        self.outside.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_default_goes_to_workspace_root(self):
        got = resolve_target_dir("写一份周报文档", str(self.root))
        self.assertEqual(got, Path(os.path.realpath(self.root)))

    def test_downloads_keyword_does_not_escape_root(self):
        """说了「下载文件夹」也不能跳出绑定目录——绑定的意义就是边界。"""
        got = resolve_target_dir("在下载文件夹里写一份报告", str(self.root))
        self.assertEqual(got, Path(os.path.realpath(self.root)))

    def test_explicit_path_inside_root_allowed(self):
        sub = self.root / "sub"
        sub.mkdir()
        got = resolve_target_dir(f"{sub} 写一份报告", str(self.root))
        self.assertEqual(got, Path(os.path.realpath(sub)))

    def test_explicit_path_outside_root_rejected(self):
        with self.assertRaises(ActionPathError) as ctx:
            resolve_target_dir(f"{self.outside} 写一份报告", str(self.root))
        self.assertIn("不在当前工作空间目录内", str(ctx.exception))

    def test_unbound_keeps_old_behavior(self):
        """默认空间（未绑定）行为不变：显式路径照旧。"""
        got = resolve_target_dir(f"{self.outside} 写一份报告", "")
        self.assertEqual(got, self.outside)

    def test_run_action_writes_into_root(self):
        out = run_action(goal="写一份周报文档", brief={}, llm=FakeLLM("# 周报\n\n- 完成"),
                         run_id="r-ws", workspace_root=str(self.root))
        self.assertTrue(out.ok, out.message)
        self.assertEqual(Path(out.path).parent, Path(os.path.realpath(self.root)))
        self.assertTrue(Path(out.path).is_file())

    def test_run_action_refuses_outside_and_writes_nothing(self):
        out = run_action(goal=f"{self.outside} 写一份周报文档", brief={},
                         llm=FakeLLM("# 周报"), run_id="r-ws2",
                         workspace_root=str(self.root))
        self.assertFalse(out.ok)
        self.assertIn("不在当前工作空间目录内", out.message)
        self.assertEqual(list(self.outside.iterdir()), [], "越界时不该真的写出文件")
        self.assertEqual(list(self.root.iterdir()), [], "也不该偷偷改写到根目录")


if __name__ == "__main__":
    unittest.main()
