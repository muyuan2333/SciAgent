"""多轮追问测试。

两条红线：
1. 没模型就如实说没模型，不许拼一段像答案的话；
2. 引用只能来自该 run 的证据池，模型编的编号要过滤掉。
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

from fastapi.testclient import TestClient  # noqa: E402

from apps.api.app import create_app  # noqa: E402
from apps.api.audit import AuditLog  # noqa: E402
from apps.api.db import SqliteDatabase  # noqa: E402
from apps.api.events import EventBus  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402
from apps.api.security import issue_token  # noqa: E402
from apps.api.services.followup import FollowupService  # noqa: E402

HDR = {"Authorization": f"Bearer {issue_token('t-fu', 'u-fu', ['user'])}"}
HDR_B = {"Authorization": f"Bearer {issue_token('t-fu-b', 'u-b', ['user'])}"}
TS = "2026-11-10T00:00:00.000Z"

CITATIONS = [
    {"title": "Paper A", "venue": "Nature", "year": 2024, "doi": "10.1/a",
     "abstract": "A 的摘要"},
    {"title": "Paper B", "venue": "Science", "year": 2023, "url": "https://x/b",
     "abstract": "B 的摘要"},
]


class FakeLLM:
    available = True
    model = "fake-model"

    def __init__(self, reply: str = "", boom: bool = False) -> None:
        self.reply = reply
        self.boom = boom
        self.prompts: list[str] = []

    def chat(self, messages, max_tokens: int = 1200) -> str:
        self.prompts.append(messages[-1]["content"])
        if self.boom:
            raise RuntimeError("上游 500")
        return self.reply


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "fu.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)
        self.run_id = self._make_run()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _make_run(self, tenant: str = "t-fu") -> str:
        rid = "run_fu_" + tenant
        state = {"run_id": rid, "goal": "评估 CRISPR 脱靶检测",
                 "evidence": [{"id": str(i)} for i in range(5)],
                 "citations": CITATIONS, "results": [], "claims": []}
        self.db.execute(
            "INSERT INTO runs(run_uid,tenant_id,user_id,goal,status,state_json,version,"
            "brief_json,kb_ids_json,stage,gates_passed_json,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, tenant, "u-fu", "评估 CRISPR 脱靶检测", "done",
             json.dumps(state, ensure_ascii=False), 1, "{}", "[]", "done", "{}", TS, TS))
        return rid

    def wire(self, llm) -> None:
        self.app.state.followups = FollowupService(
            self.db, self.bus, self.app.state.runs, llm_factory=lambda: llm)

    def ask(self, question: str, hdr=HDR):
        return self.client.post(f"/v1/runs/{self.run_id}/followup",
                                json={"question": question}, headers=hdr)


class NoModelTest(Base):
    def test_says_no_model_instead_of_faking(self):
        self.wire(None)
        resp = self.ask("第二点再展开说说")
        self.assertEqual(resp.status_code, 201, resp.text)
        body = resp.json()
        self.assertFalse(body["answered"])
        self.assertIn("未配置模型", body["answer"])
        self.assertEqual(body["citations"], [])

    def test_no_model_answer_is_persisted_and_visible(self):
        self.wire(None)
        self.ask("随便问问")
        listed = self.client.get(f"/v1/runs/{self.run_id}/followups", headers=HDR).json()
        self.assertEqual(listed["total"], 1)
        self.assertIn("未配置模型", listed["followups"][0]["answer"])


class WithModelTest(Base):
    def test_answer_and_citations(self):
        llm = FakeLLM("根据 [1] 与 [2]，该结论成立。")
        self.wire(llm)
        body = self.ask("主要结论是什么").json()
        self.assertTrue(body["answered"])
        self.assertIn("[1]", body["answer"])
        self.assertEqual([c["index"] for c in body["citations"]], [1, 2])
        self.assertEqual(body["citations"][0]["title"], "Paper A")
        self.assertEqual(body["model"], "fake-model")

    def test_out_of_range_citation_filtered(self):
        self.wire(FakeLLM("见 [1] 与 [99]。"))
        body = self.ask("哪篇支持").json()
        self.assertEqual([c["index"] for c in body["citations"]], [1])

    def test_prompt_carries_evidence_and_body(self):
        llm = FakeLLM("好的")
        self.wire(llm)
        self.ask("细节呢")
        prompt = llm.prompts[-1]
        self.assertIn("评估 CRISPR 脱靶检测", prompt)
        self.assertIn("Paper A", prompt)
        self.assertIn("证据池 5 条", prompt)
        self.assertIn("给定材料中未涉及", prompt)   # 约束传达到模型

    def test_turns_increment_and_history_included(self):
        llm = FakeLLM("第一次回答")
        self.wire(llm)
        first = self.ask("第一个问题").json()
        self.assertEqual(first["turn"], 1)
        llm.reply = "第二次回答"
        second = self.ask("第二个问题").json()
        self.assertEqual(second["turn"], 2)
        self.assertIn("第一个问题", llm.prompts[-1])   # 历史进上下文

    def test_model_failure_is_error_not_fake_answer(self):
        """模型失败不许凑一个答案出来。

        原先是 500 + 不落库；现在改成 201 + 明确说明 + 落库（用户刷新后仍能
        看到「为什么没回答」）。两条红线不变：**不伪造答案内容、不给引用**。
        """
        self.wire(FakeLLM(boom=True))
        resp = self.ask("会失败")
        body = resp.json()
        self.assertFalse(body["answered"], body)
        self.assertIn("模型调用失败", body["answer"])
        self.assertEqual(body["citations"], [], "失败时不许给引用")
        self.assertEqual(body["model"], "", "失败时不许声称有模型产出")

        listed = self.client.get(f"/v1/runs/{self.run_id}/followups", headers=HDR).json()
        self.assertEqual(listed["total"], 1)
        self.assertTrue(listed["followups"][0]["answer"].strip(),
                        "落库的必须是明确说明，不能是空答案")

    def test_failure_record_not_fed_back_as_context(self):
        """失败记录可以给用户看，但不能当成上一轮问答喂给模型。"""
        self.wire(FakeLLM(boom=True))
        self.ask("会失败")
        llm2 = FakeLLM(reply="回答 [1]")
        self.wire(llm2)
        self.ask("换个问法再问")
        self.assertNotIn("模型调用失败", llm2.prompts[-1])

    def test_empty_model_reply_reported_not_crash(self):
        self.wire(FakeLLM("   "))
        resp = self.ask("空回复")
        self.assertEqual(resp.status_code, 201, resp.text)
        self.assertFalse(resp.json()["answered"])


class GuardTest(Base):
    def test_empty_question(self):
        self.wire(None)
        resp = self.client.post(f"/v1/runs/{self.run_id}/followup",
                                json={"question": " "}, headers=HDR)
        # 纯空白能过长度的校验，由服务层 strip 后拒绝
        self.assertEqual(resp.status_code, 400)
        self.assertIn("不能为空", resp.json()["error"]["message"])

    def test_unknown_run(self):
        self.wire(None)
        resp = self.client.post("/v1/runs/run_nope/followup",
                                json={"question": "x"}, headers=HDR)
        self.assertEqual(resp.status_code, 404)

    def test_other_tenant_cannot_ask(self):
        self.wire(None)
        resp = self.ask("偷看", hdr=HDR_B)
        self.assertEqual(resp.status_code, 404)

    def test_event_emitted(self):
        self.wire(FakeLLM("答"))
        self.ask("问题")
        self.bus.flush(self.run_id)
        rows = self.db.query(
            "SELECT payload_json FROM run_events WHERE run_id=? AND node='a3.followup'",
            (self.run_id,))
        self.assertTrue(rows)
        self.assertEqual(json.loads(rows[0]["payload_json"])["stage"], "followup")


class FulltextContextTest(Base):
    """追问要优先用**已抓到的正文**，不是只读 400 字摘要。

    背景：`read` 阶段把 PDF 正文回写进 `state.evidence[i].fulltext`（还有页码），
    如果追问只看 abstract，等于把已经付费抓到的原文扔了，
    「原文怎么写的 / 在第几页」这类问题永远答不了。
    """

    PAGE1 = "PAGE ONE opening remarks about coating methods and sample preparation"
    PAGE2 = ("PAGE TWO uncoated modules lost efficiency and dropped below 8 percent "
             "after 1000 hours of damp heat exposure")

    def _wire_run_with_fulltext(self) -> None:
        source = self.PAGE1 + "\n\n" + self.PAGE2
        spans = [[1, 0, len(self.PAGE1)],
                 [2, len(self.PAGE1) + 2, len(source)]]
        state = {"run_id": self.run_id, "goal": "评估封装退化",
                 "evidence": [{"title": "Paper A", "doi": "10.1/a",
                               "fulltext": source, "fulltext_pages": spans,
                               "abstract": "A 的摘要"}],
                 "citations": [{"title": "Paper A", "doi": "10.1/a",
                                "abstract": "A 的摘要"}],
                 "results": [], "claims": []}
        self.db.execute("UPDATE runs SET state_json=? WHERE run_uid=?",
                        (json.dumps(state, ensure_ascii=False), self.run_id))

    def test_prompt_carries_fulltext_and_page(self):
        self._wire_run_with_fulltext()
        llm = FakeLLM(reply="原文说未封装 1000 小时后降至 8% 以下 [1]")
        self.wire(llm)
        resp = self.ask("未封装组件 1000 小时后效率降到多少？")
        self.assertEqual(resp.status_code, 201, resp.text)
        prompt = llm.prompts[-1]
        self.assertIn("正文", prompt)
        self.assertIn("dropped below 8 percent", prompt)
        # 节选覆盖两页时标区间（诚实：不硬说成某一页）
        self.assertIn("原文第 1–2 页", prompt)
        self.assertEqual(resp.json()["context_basis"]["fulltext"], 1)

    def test_abstract_only_still_marked_as_abstract(self):
        llm = FakeLLM(reply="给定材料中未涉及")
        self.wire(llm)
        self.ask("随便问问")
        prompt = llm.prompts[-1]
        self.assertIn("摘要：", prompt)
        self.assertNotIn("正文（原文", prompt)

    def test_citation_without_matching_evidence_falls_back(self):
        """citation 对不上任何 evidence（标题/DOI 都不同）时退回摘要，不硬编正文。"""
        state = {"run_id": self.run_id, "goal": "g",
                 "evidence": [{"title": "Another Paper", "fulltext": self.PAGE2}],
                 "citations": [{"title": "Paper A", "doi": "10.1/a",
                                "abstract": "A 的摘要"}],
                 "results": [], "claims": []}
        self.db.execute("UPDATE runs SET state_json=? WHERE run_uid=?",
                        (json.dumps(state, ensure_ascii=False), self.run_id))
        llm = FakeLLM(reply="ok")
        self.wire(llm)
        self.ask("问题")
        self.assertIn("摘要：", llm.prompts[-1])
        self.assertNotIn("PAGE TWO", llm.prompts[-1])


class FollowupActionTest(Base):
    """追问可以夹带「改文件 / 导出文件」——这是会话的一部分，不该被推去新建一轮。

    真实故障：run 结束后用户说「把搜到的结果整理成一个 word 文档，放在工作空间」，
    被当成普通追问发给模型，模型只从证据池找答案，回了「给定材料中未涉及」。
    """

    def _seed_review(self) -> "os.PathLike | str":
        d = Path(self.tmp.name) / "art"
        d.mkdir(parents=True, exist_ok=True)
        md = d / "review.md"
        md.write_text("# 综述\n\n第一段。\n\n## 第三章\n\n简述。\n", encoding="utf-8")
        self.db.execute(
            "INSERT INTO artifacts(tenant_id,run_id,name,path,size_bytes,created_at) "
            "VALUES(?,?,?,?,?,?)",
            ("t-fu", self.run_id, "review.md", str(md),
             md.stat().st_size, "2026-11-10T00:00:00.000Z"))
        return d

    #: (期望分类, 原话)。第三、四、五条是**真实事故原话**：
    #: 用户说「整理一个 word 文档」，旧实现只认「整理成/整理为」，少一个字就
    #: 漏判成普通提问，模型回了三次「给定材料中未涉及」。
    CLASSIFY_CASES = (
        ("export", "把上述结果整理一个word文档，放在工作空间"),
        ("export", "把文献分析的结果整理一个word文档，放在工作空间"),
        ("export", "把CRISPR脱靶检测方法的学术讨论文献分析的结果整理一个word文档，放在工作空间"),
        ("export", "把搜到的结果整理成一个word文档"),
        ("export", "导出成 docx 发我"),
        ("export", "帮我写一份报告"),
        ("export", "把结果汇总成 md"),
        ("revise", "把这份文档第三章再展开一些"),
        ("revise", "正文太长了，精简一下"),
        ("revise", "把这一章压缩到 500 字"),
        ("revise", "把这段翻译成英文"),
        ("request", "这个结论的依据在哪一页？"),
        ("request", "文档里提到的样本量是多少"),
        ("request", "表格里第三行数据对吗"),
        ("request", "为什么两组结果不一致"),
        ("request", "给我讲讲这篇文献的方法"),
        ("unsupported", "导出成 PPT"),
        ("unsupported", "转成 excel 表格"),
    )

    def test_classify(self):
        from apps.api.services.followup import classify_followup_action as c

        for want, text in self.CLASSIFY_CASES:
            self.assertEqual(c(text), want, f"{text} 应判为 {want}")

    def test_format_detection_respects_word_boundary(self):
        """'md' 不能命中 command 之类的子串（否则普通提问会被当成要文件）。"""
        from apps.api.services.followup import _detect_format

        self.assertEqual(_detect_format("the command line"), "")
        self.assertEqual(_detect_format("导出成 markdown"), "md")
        self.assertEqual(_detect_format("导成md"), "md")

    def test_the_three_failed_phrasings_now_export(self):
        """事故三连：三句都必须走导出，且不许调模型。"""
        self._seed_review()
        for text in ("把上述结果整理一个word文档，放在工作空间",
                     "把文献分析的结果整理一个word文档，放在工作空间",
                     "把CRISPR脱靶检测方法的学术讨论文献分析的结果整理一个word文档，放在工作空间"):
            llm = FakeLLM(reply="给定材料中未涉及如何整理 Word 文档")
            self.wire(llm)
            body = self.ask(text).json()
            self.assertTrue(body["answered"], body)
            self.assertTrue(body["artifacts"], body)
            self.assertTrue(body["artifacts"][0].endswith(".docx"), body["artifacts"])
            self.assertEqual(llm.prompts, [], "导出不该把话丢给模型去「查」")

    def test_export_in_followup(self):
        self._seed_review()
        self.wire(FakeLLM(reply="不该被调用"))
        resp = self.ask("把搜到的结果整理成一个word文档")
        self.assertEqual(resp.status_code, 201, resp.text)
        body = resp.json()
        self.assertTrue(body["answered"], body)
        self.assertTrue(body["artifacts"], body)
        self.assertTrue(body["artifacts"][0].endswith(".docx"), body["artifacts"])
        self.assertIn("导出 Word", body["answer"])

    def test_revise_in_followup_creates_new_version(self):
        self._seed_review()
        llm = FakeLLM(reply="# 综述\n\n第一段（已扩写）。\n\n## 第三章\n\n展开后的内容。\n")
        self.wire(llm)
        resp = self.ask("把这份文档第三章再展开一些")
        self.assertEqual(resp.status_code, 201, resp.text)
        body = resp.json()
        self.assertTrue(body["answered"], body)
        self.assertEqual(body["artifacts"], ["review-v1.md"])
        self.assertTrue(llm.prompts, "修订必须真的调模型")

        # 原稿不被覆盖，新版单独登记
        listed = self.client.get(f"/v1/runs/{self.run_id}/artifacts", headers=HDR).json()
        names = [i["name"] for i in listed["items"]]
        self.assertIn("review.md", names)
        self.assertIn("review-v1.md", names)

    def test_unsupported_format_explains(self):
        self._seed_review()
        self.wire(FakeLLM(reply="不该被调用"))
        resp = self.ask("导出成 PPT")
        self.assertEqual(resp.status_code, 201, resp.text)
        body = resp.json()
        self.assertFalse(body["answered"])
        self.assertIn("只能导出 Word", body["answer"])

    def test_plain_question_still_answered_by_model(self):
        self._seed_review()
        llm = FakeLLM(reply="原文第 2 页提到 [1]")
        self.wire(llm)
        resp = self.ask("这个结论的依据在哪一页？")
        body = resp.json()
        self.assertTrue(body["answered"])
        self.assertEqual(body.get("artifacts") or [], [])


class ModelFailureTest(Base):
    """模型抖动不该让追问接口 500。

    真机实测遇到过上游 500：追问接口直接抛 RuntimeError → HTTP 500，
    前端只能显示「追问失败：HTTP 500」，用户既不知道原因也没法继续。
    追问失败是可预期状态：应写进对话、解锁输入，并提示还有不依赖模型的出路。
    """

    def test_upstream_error_returns_201_with_reason(self):
        llm = FakeLLM(boom=True)
        self.wire(llm)
        resp = self.ask("这个结论的依据在哪一页？")
        self.assertEqual(resp.status_code, 201, resp.text)
        body = resp.json()
        self.assertFalse(body["answered"])
        self.assertIn("模型调用失败", body["answer"])
        self.assertIn("导出成 word", body["answer"])
        self.assertTrue(llm.prompts, "应真的尝试过调用模型")

    def test_failure_is_persisted_so_user_sees_it(self):
        self.wire(FakeLLM(boom=True))
        self.ask("这个结论的依据在哪一页？")
        listed = self.client.get(f"/v1/runs/{self.run_id}/followups", headers=HDR).json()
        self.assertEqual(listed["total"], 1)
        self.assertIn("模型调用失败", listed["followups"][0]["answer"])

    def test_empty_reply_also_reports_instead_of_500(self):
        self.wire(FakeLLM(reply="   "))
        resp = self.ask("这个结论的依据在哪一页？")
        self.assertEqual(resp.status_code, 201, resp.text)
        body = resp.json()
        self.assertFalse(body["answered"])
        self.assertIn("空内容", body["answer"])


if __name__ == "__main__":
    unittest.main()
