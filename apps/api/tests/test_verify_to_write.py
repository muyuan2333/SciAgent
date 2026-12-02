"""verify 结论回流到 write 的测试。

改造前：verify 算出 verdicts 写进 ctx，write 只读 `ctx.claims[:8]`，**完全不看判定**——
校验白跑，被驳回的论断照样被写成事实。这里锁住「结论强度服从判定」这条线。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("SCILOOP_ENV", "ci")
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from apps.api.audit import AuditLog  # noqa: E402
from apps.api.db import SqliteDatabase  # noqa: E402
from apps.api.events import EventBus  # noqa: E402
from apps.api.orchestration.context import RunContext  # noqa: E402
from apps.api.orchestration.nodes import (  # noqa: E402
    _best_excerpt, _evidence_basis_note, _quote_in_source, read, verify, write,
)
from apps.api.schema import initialize_all  # noqa: E402


class FakeLLM:
    """按顺序吐出预设回复，并记住每次收到的 user prompt。"""

    available = True        # nodes._client 只认 available 为真的 client

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []
        self.systems: list[str] = []

    def chat(self, messages, max_tokens: int = 700) -> str:
        self.systems.append(messages[0]["content"])
        self.prompts.append(messages[-1]["content"])
        return self.replies.pop(0) if self.replies else ""


VERDICTS = json.dumps([
    {"claim_id": "c1", "verdict": "supported", "reason": "摘要明确支持剂量效应",
     "quote": "摘要 1 写了剂量关系"},
    {"claim_id": "c2", "verdict": "contradicted", "reason": "摘要未提及获批，与监管状态矛盾",
     "quote": "摘要 2 未提及"},
], ensure_ascii=False)

#: 模型声称 supported 但编了一句原文里没有的话——语义校验必须能识破
VERDICTS_FAKE_QUOTE = json.dumps([
    {"claim_id": "c1", "verdict": "supported", "reason": "看起来是支持的",
     "quote": "该研究在 2024 年纳入了 1280 名受试者并随访五年"},
    {"claim_id": "c2", "verdict": "contradicted", "reason": "与监管状态矛盾", "quote": ""},
], ensure_ascii=False)

BODY = "### 研究现状\n\n甲结论成立。\n\n### 证据强度\n\n乙结论未被支持。\n\n### 局限\n\n略。"


class VerifyToWriteTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "vw.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def make_ctx(self, replies: list[str] | None = None) -> RunContext:
        ctx = RunContext(run_id="run_vw", tenant_id="t-vw", goal="评估某疗法的证据强度",
                         db=self.db, bus=self.bus)
        # ctx.publish 走 emit 回调（不是 bus 直连），runs.py 的 SSE 也是这个形状
        ctx.emit = lambda et, node, payload, key=None: self.bus.append(
            "run_vw", et, node, payload, tenant_id="t-vw", event_key=key)
        if replies is not None:
            ctx.llm = FakeLLM(replies)
        ctx.claims = [
            {"claim_id": "c1", "claim": "甲结论：存在剂量效应",
             "support": "摘要 1 写了剂量关系", "ref_title": "Paper A", "ref_doi": "10.1/a"},
            {"claim_id": "c2", "claim": "乙结论：该疗法已获批上市",
             "support": "摘要 2 未提及", "ref_title": "Paper B"},
        ]
        ctx.evidence = [
            {"title": "Paper A", "doi": "10.1/a", "abstract": "摘要 1 写了剂量关系"},
            {"title": "Paper B", "abstract": "摘要 2 未提及"},
        ]
        return ctx

    # ---- 有模型：四分类判定写进上下文
    def test_verdicts_persisted_to_context(self):
        ctx = self.make_ctx([VERDICTS, BODY])
        verify(None, ctx)
        self.assertEqual(ctx.claim_verdicts["c1"]["verdict"], "supported")
        self.assertEqual(ctx.claim_verdicts["c2"]["verdict"], "contradicted")
        self.assertEqual(ctx.verified_claims, {"c1", "c2"})

    # ---- 核心：write 的提示词按判定分组
    def test_write_prompt_groups_claims_by_verdict(self):
        ctx = self.make_ctx([VERDICTS, BODY])
        verify(None, ctx)
        write(None, ctx)

        llm: FakeLLM = ctx.llm                     # type: ignore[assignment]
        prompt = llm.prompts[-1]                   # write 那次
        self.assertIn("【已通过校验·可写成确定结论】", prompt)
        self.assertIn("【未通过校验或被反驳·禁止当作结论", prompt)

        ok_block = prompt.split("【已通过校验·可写成确定结论】")[1].split("【")[0]
        bad_block = prompt.split("【未通过校验或被反驳")[1].split("【")[0]
        self.assertIn("甲结论", ok_block)
        self.assertNotIn("乙结论", ok_block, "被反驳的结论混进了可断言区")
        self.assertIn("乙结论", bad_block)

    def test_write_prompt_states_hard_constraint(self):
        ctx = self.make_ctx([VERDICTS, BODY])
        verify(None, ctx)
        write(None, ctx)
        prompt = ctx.llm.prompts[-1]               # type: ignore[union-attr]
        self.assertIn("只有【已通过校验】的论断可以写成确定结论", prompt)
        self.assertIn("禁止杜撰", prompt)

    def test_rejected_claims_raise_format_issue(self):
        ctx = self.make_ctx([VERDICTS, BODY])
        verify(None, ctx)
        write(None, ctx)
        self.bus.flush("run_vw")
        rows = self.db.query(
            "SELECT type, node, payload_json FROM run_events "
            "WHERE run_id=? AND node=? AND type='format.issue'",
            ("run_vw", "a9.write"))
        self.assertTrue(rows, "被反驳论断没有触发任何提示")
        payload = json.loads(rows[0]["payload_json"])
        self.assertIn("未通过校验", payload.get("message", ""))
        self.assertIn("c2", payload.get("message", ""))

    # ---- 无模型：只做元数据判定，正文如实反映
    def test_no_llm_marks_untraceable_as_unsupported(self):
        ctx = self.make_ctx(None)
        verify(None, ctx)
        self.assertEqual(ctx.claim_verdicts["c1"]["verdict"], "partial")   # 有 DOI
        self.assertEqual(ctx.claim_verdicts["c2"]["verdict"], "unsupported")  # 无 DOI/URL
        self.assertEqual(ctx.claim_verdicts["c1"]["mode"], "metadata_only")

    def test_no_llm_never_claims_semantic_support(self):
        """没有模型时绝不允许判出 supported——有 DOI 只代表可溯源，不代表论断成立。"""
        ctx = self.make_ctx(None)
        verify(None, ctx)
        verdicts = {v["verdict"] for v in ctx.claim_verdicts.values()}
        self.assertNotIn("supported", verdicts)
        self.assertEqual(ctx.claim_verdicts["c2"]["verdict"], "unsupported")

    def test_no_llm_write_still_succeeds(self):
        ctx = self.make_ctx(None)
        verify(None, ctx)
        result = write(None, ctx)
        self.assertIn("review.md", result.summary)

    def test_verify_is_idempotent(self):
        ctx = self.make_ctx([VERDICTS])
        verify(None, ctx)
        again = verify(None, ctx)                  # 无待校验论断
        self.assertEqual(again.data.get("mode"), "no_claims")


class SemanticVerifyOnSourceTest(unittest.TestCase):
    """语义校验必须对着**原文**判，而不是对着模型自己写的 support 自评。

    这组用例锁住四件事：
    1. 依据来自正文时，送给模型的是正文段落（basis=fulltext），不是 claim.support；
    2. 模型给的引文若在原文里找不到，supported 一律降级——不给编造留后门；
    3. 模型漏答 / 无原文时如实标 unverified，不冒充校验过；
    4. write 的「局限」按实际依据级别措辞，不再写死「未接入全文解析」。
    """

    FULLTEXT = (
        "本研究考察钙钛矿薄膜在不同湿度下的稳定性。"
        "实验在 85% 相对湿度、85 摄氏度条件下进行 1000 小时。"
        "结果显示，未封装样品的效率在 200 小时后衰减至初始值的 43%。"
        "封装样品在同等条件下 1000 小时后仍保持初始效率的 81%。"
    )

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "sv.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def make_ctx(self, replies: list[str], *, fulltext: str | None = None,
                 support: str = "摘要：稳定性存在衰减") -> RunContext:
        ctx = RunContext(run_id="run_sv", tenant_id="t-sv", goal="钙钛矿湿度稳定性",
                         db=self.db, bus=self.bus)
        ctx.emit = lambda et, node, payload, key=None: self.bus.append(
            "run_sv", et, node, payload, tenant_id="t-sv", event_key=key)
        ctx.llm = FakeLLM(replies)
        item: dict = {"title": "Paper X", "doi": "10.1/x", "abstract": "摘要：稳定性存在衰减"}
        if fulltext:
            item["fulltext"] = fulltext
        ctx.evidence = [item]
        ctx.claims = [{
            "claim_id": "c1", "claim": "封装样品的效率衰减明显慢于未封装样品",
            "support": support, "evidence_index": 0,
            "ref_title": "Paper X", "ref_doi": "10.1/x",
        }]
        return ctx

    def test_basis_fulltext_and_prompt_carries_source(self):
        reply = json.dumps([{"claim_id": "c1", "verdict": "supported",
                             "reason": "正文给出对照数据",
                             "quote": "封装样品在同等条件下 1000 小时后仍保持初始效率的 81%"}],
                           ensure_ascii=False)
        ctx = self.make_ctx([reply], fulltext=self.FULLTEXT)
        result = verify(None, ctx)

        verdict = ctx.claim_verdicts["c1"]
        self.assertEqual(verdict["basis"], "fulltext")
        self.assertEqual(verdict["verdict"], "supported")
        self.assertTrue(verdict["quote_verified"])
        # 送给模型的必须是正文，而不是 claim.support（否则又是自我评价）
        self.assertIn("未封装样品的效率在 200 小时后衰减", ctx.llm.prompts[-1])
        self.assertEqual(result.data["basis_counts"]["fulltext"], 1)
        self.assertEqual(result.data["quote_verified"], 1)

    def test_read_matches_first_pdf_to_its_own_source(self):
        ctx = self.make_ctx([json.dumps([{"claim": "A", "ref": 1}])])
        ctx.claims.clear()
        ctx.evidence = [{"title": "Paper A", "abstract": "Abstract A"},
                        {"title": "Paper B", "abstract": "Abstract B"}]
        with patch("apps.api.orchestration.nodes._attach_fulltext",
                   return_value=({0: "Full text A"}, {}, {"fetched": 1})):
            read(None, ctx)
        prompt = ctx.llm.prompts[-1]
        self.assertIn("[1] Paper A (n.d., None)\n正文（前 11 字）：Full text A", prompt)
        self.assertIn("[2] Paper B (n.d., None)\n摘要：Abstract B", prompt)
        self.assertEqual(ctx.claims[0]["evidence_index"], 0)
        self.assertEqual(ctx.claims[0]["extraction"], "llm_from_fulltext")

    def test_fabricated_quote_downgrades_supported(self):
        ctx = self.make_ctx([VERDICTS_FAKE_QUOTE], fulltext=self.FULLTEXT)
        verify(None, ctx)
        verdict = ctx.claim_verdicts["c1"]
        self.assertEqual(verdict["verdict"], "partial", "编造引文不该保住 supported")
        self.assertFalse(verdict["quote_verified"])
        self.assertTrue(verdict["downgraded"])
        self.assertIn("未提供可核验的原文引文", verdict["reason"])

    def test_missing_verdict_is_not_counted_as_rejection(self):
        ctx = self.make_ctx([json.dumps([], ensure_ascii=False)], fulltext=self.FULLTEXT)
        verify(None, ctx)
        verdict = ctx.claim_verdicts["c1"]
        self.assertEqual(verdict["verdict"], "partial")
        self.assertTrue(verdict["missing"])

    def test_no_source_marks_unverified_without_calling_model(self):
        ctx = self.make_ctx(['[]'])
        ctx.evidence = [{"title": "Paper X", "doi": "10.1/x"}]   # 无正文也无摘要
        ctx.claims[0]["support"] = ""                            # 也没有自述依据
        verify(None, ctx)
        verdict = ctx.claim_verdicts["c1"]
        self.assertEqual(verdict["verdict"], "unverified")
        self.assertEqual(verdict["basis"], "none")
        self.assertEqual(ctx.llm.prompts, [], "没有依据时不该去打扰模型")

    def test_best_excerpt_picks_relevant_block(self):
        excerpt = _best_excerpt(self.FULLTEXT, "封装样品 1000 小时 效率", window=120)
        self.assertIn("81%", excerpt)
        self.assertNotIn("摘要", excerpt)

    def test_quote_match_tolerates_punctuation(self):
        source = "封装样品在同等条件下 1000 小时后仍保持初始效率的 81%。"
        self.assertTrue(_quote_in_source("封装样品在同等条件下1000小时后仍保持初始效率的81%", source))
        self.assertFalse(_quote_in_source("该研究纳入了 1280 名受试者", source))
        self.assertFalse(_quote_in_source("结果表明", source), "过短引文不予认定")

    def test_write_digest_carries_basis_label(self):
        reply = json.dumps([{"claim_id": "c1", "verdict": "supported",
                             "reason": "正文支持", "quote": "封装样品在同等条件下 1000 小时后仍保持初始效率的 81%"}],
                           ensure_ascii=False)
        ctx = self.make_ctx([reply, "### 研究现状\n\n略"], fulltext=self.FULLTEXT)
        verify(None, ctx)
        write(None, ctx)
        prompt = ctx.llm.prompts[-1]
        self.assertIn("依据：正文原文", prompt, "写正文时必须知道这条依据有多硬")
        self.assertIn("「依据：仅摘要」须写成", prompt)

    def test_limitation_note_reflects_actual_basis(self):
        reply = json.dumps([{"claim_id": "c1", "verdict": "supported",
                             "reason": "正文支持", "quote": "封装样品在同等条件下 1000 小时后仍保持初始效率的 81%"}],
                           ensure_ascii=False)
        ctx = self.make_ctx([reply], fulltext=self.FULLTEXT)
        verify(None, ctx)
        note = _evidence_basis_note(ctx)
        self.assertIn("以抓取到的正文原文为依据", note)
        self.assertNotIn("未接入全文解析", note)


    # ---- 页码：正文 + 页码范围时，引文要能定位到第几页
    def test_quote_page_from_fulltext(self):
        p1 = "PAGE ONE opening remarks"
        p2 = "PAGE TWO uncoated 1000 hours efficiency dropped below 8 percent"
        source = p1 + "\n\n" + p2
        spans = [[1, 0, len(p1)], [2, len(p1) + 2, len(source)]]

        ctx = self.make_ctx([json.dumps([
            {"claim_id": "c1", "verdict": "supported", "reason": "原文支持",
             "quote": "efficiency dropped below 8 percent"},
        ], ensure_ascii=False)])
        ctx.claims = [{"claim_id": "c1", "claim": "未封装 1000 小时后效率降至 8% 以下",
                       "ref_title": "Paper A", "evidence_index": 0}]
        ctx.evidence = [{"title": "Paper A", "fulltext": source,
                         "fulltext_pages": spans}]

        result = verify(None, ctx)
        verdict = ctx.claim_verdicts["c1"]
        self.assertTrue(verdict["quote_verified"], verdict)
        self.assertEqual(verdict["quote_page"], 2)
        self.assertEqual(result.data["quote_paged"], 1)
        self.assertIn("定位到页码", result.summary)

    def test_abstract_basis_has_no_page(self):
        """摘要没有页的概念：引文能核验，但页码必须是 None 而不是硬标 1。"""
        abstract = "Abstract: uncoated modules degrade below 8 percent after 1000 hours."
        ctx = self.make_ctx([json.dumps([
            {"claim_id": "c1", "verdict": "supported", "reason": "摘要支持",
             "quote": "degrade below 8 percent"},
        ], ensure_ascii=False)])
        ctx.claims = [{"claim_id": "c1", "claim": "未封装 1000 小时后降至 8% 以下",
                       "ref_title": "Paper A", "evidence_index": 0}]
        ctx.evidence = [{"title": "Paper A", "abstract": abstract}]

        result = verify(None, ctx)
        verdict = ctx.claim_verdicts["c1"]
        self.assertEqual(verdict["basis"], "abstract")
        self.assertTrue(verdict["quote_verified"], verdict)
        self.assertIsNone(verdict["quote_page"])
        self.assertEqual(result.data["quote_paged"], 0)


if __name__ == "__main__":
    unittest.main()
