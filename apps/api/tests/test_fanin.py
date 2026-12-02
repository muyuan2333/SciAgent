"""fan-in 语义冲突合并测试。

证明的几件事：
1. 多路结论相反 / 数值显著不一致时能检出，且**不静默择一**（resolution=unresolved）；
2. 自由文本里的编号不会被当成数值分歧（避免把「agent0:任务0」误判成矛盾）；
3. 分歧会写进 joined_text 与冻结事件类型 audit.recorded，可查询可回放；
4. 检测是纯函数、内容派生 id 幂等，不接模型也能跑。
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

from apps.api import fanin  # noqa: E402
from apps.api.db import SqliteDatabase  # noqa: E402
from apps.api.events import ALL_EVENT_TYPES, EventBus, validate_event  # noqa: E402
from apps.api.fanout import run_fanout  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402

TENANT = "tenant-fanin"


class _Runtime:
    """按 label 返回预设文本；invoke 签名与 PluginRuntime 一致。"""

    def __init__(self, texts: dict[str, str]) -> None:
        self.texts = texts

    def invoke(self, tenant_id, plugin_id, tool, params=None, actor="system",
               hitl_approved=False) -> dict:
        return {"text": self.texts.get(plugin_id, "")}


def _targets(n: int) -> list[dict]:
    return [{"plugin_id": f"p{i}", "tool": "send",
             "params": {"goal": "g"}, "label": f"路{i}"} for i in range(n)]


def _branch(label: str, text: str, ok: bool = True, confidence=None) -> dict:
    out = {"label": label, "plugin_id": label, "tool": "send", "ok": ok,
           "state": "", "elapsed_ms": 1, "chars": len(text), "text": text}
    if confidence is not None:
        out["confidence"] = confidence
    if not ok:
        out["error"] = "FAILED"
    return out


# ============================================================ 规范化
class NormalizeTest(unittest.TestCase):
    def test_opposite_polarity_shares_same_key(self):
        a = fanin.normalize("结论：该方法有效")
        b = fanin.normalize("结论：该方法无效")
        self.assertEqual(a[0], b[0])
        self.assertEqual((a[1], b[1]), (1, -1))

    def test_english_negation_detected_before_punctuation_strip(self):
        a = fanin.normalize("The method is effective")
        b = fanin.normalize("The method is not effective")
        self.assertEqual(a[0], b[0])
        self.assertEqual(b[1], -1)

    def test_numbers_masked_into_same_key(self):
        a = fanin.normalize("结论：效率提升 23%")
        b = fanin.normalize("结论：效率提升 45%")
        self.assertEqual(a[0], b[0])
        self.assertEqual((a[2], b[2]), ((23.0,), (45.0,)))

    def test_normalization_is_deterministic(self):
        self.assertEqual(fanin.normalize("结论：X 有效"),
                         fanin.normalize("结论：X 有效"))


# ============================================================ 立场抽取
class ExtractTest(unittest.TestCase):
    def test_failed_and_empty_branches_are_ignored(self):
        pos = fanin.extract_positions([
            _branch("路0", "结论：有效"),
            _branch("路1", "结论：无效", ok=False),
            _branch("路2", ""),
        ])
        self.assertEqual([p.label for p in pos], ["路0"])

    def test_structured_json_conclusion_is_explicit(self):
        text = json.dumps({"conclusion": "钙钛矿湿度稳定性达标", "confidence": 0.9},
                          ensure_ascii=False)
        pos = fanin.extract_positions([_branch("路0", text, confidence=0.9)])
        self.assertEqual(len(pos), 1)
        self.assertTrue(pos[0].explicit)
        self.assertAlmostEqual(pos[0].confidence, 0.9)

    def test_structured_conclusion_list_capped(self):
        text = json.dumps({"conclusions": [f"结论{i}" for i in range(9)]},
                          ensure_ascii=False)
        pos = fanin.extract_positions([_branch("路0", text)])
        self.assertEqual(len(pos), fanin.MAX_POSITIONS_PER_BRANCH)

    def test_line_label_is_explicit(self):
        pos = fanin.extract_positions([_branch("路0", "背景若干\n结论：效率提升 23%\n其余说明")])
        self.assertTrue(pos[0].explicit)
        self.assertIn("效率提升", pos[0].text)

    def test_free_text_falls_back_to_first_sentence(self):
        pos = fanin.extract_positions([_branch("路0", "这是第一句。这是第二句。")])
        self.assertFalse(pos[0].explicit)
        self.assertEqual(pos[0].text, "这是第一句")

    def test_too_short_claim_skipped(self):
        self.assertEqual(fanin.extract_positions([_branch("路0", "甲")]), [])


# ============================================================ 冲突检测
class DetectTest(unittest.TestCase):
    def _detect(self, texts):
        results = [_branch(f"路{i}", t) for i, t in enumerate(texts)]
        return fanin.detect_conflicts(fanin.extract_positions(results))

    def test_opposite_conclusions_detected(self):
        conflicts = self._detect(["结论：该方法有效", "结论：该方法无效"])
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["kind"], "polarity")
        self.assertEqual(conflicts[0]["resolution"], "unresolved")
        self.assertIn("未自动择一", conflicts[0]["hint"])
        self.assertEqual(len(conflicts[0]["positions"]), 2)

    def test_numeric_divergence_on_explicit_conclusions(self):
        conflicts = self._detect(["结论：效率提升 23%", "结论：效率提升 45%"])
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["kind"], "numeric")

    def test_close_numbers_are_not_conflict(self):
        self.assertEqual(self._detect(["结论：效率提升 23%", "结论：效率提升 24%"]), [])

    def test_free_text_numbers_do_not_create_false_conflict(self):
        # 自由文本里的编号不是对同一指标的两种测量结果
        self.assertEqual(self._detect(["agent0:任务0", "agent1:任务1"]), [])

    def test_different_claims_are_not_conflict(self):
        self.assertEqual(self._detect(["结论：湿度影响稳定性", "结论：温度影响效率"]), [])

    def test_same_branch_repeating_itself_is_not_conflict(self):
        results = [_branch("路0", "结论：有效"), _branch("路0", "结论：无效")]
        self.assertEqual(fanin.detect_conflicts(fanin.extract_positions(results)), [])

    def test_conflict_id_is_content_derived_and_idempotent(self):
        a = self._detect(["结论：该方法有效", "结论：该方法无效"])
        b = self._detect(["结论：该方法有效", "结论：该方法无效"])
        self.assertEqual(a[0]["conflict_id"], b[0]["conflict_id"])
        self.assertTrue(a[0]["conflict_id"].startswith("fo-"))

    def test_polarity_takes_priority_over_numeric(self):
        conflicts = self._detect(["结论：效率提升 23%", "结论：效率没有提升 45%"])
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["kind"], "polarity")


# ============================================================ 汇总文本
class JoinedTextTest(unittest.TestCase):
    def test_no_conflict_keeps_plain_concatenation(self):
        results = [_branch("路0", "甲说"), _branch("路1", "乙说")]
        text = fanin.build_joined_text(results, [])
        self.assertIn("## 路0", text)
        self.assertNotIn("疑似结论分歧", text)

    def test_conflict_is_surfaced_and_original_kept(self):
        results = [_branch("路0", "结论：该方法有效"), _branch("路1", "结论：该方法无效")]
        conflicts = fanin.detect_conflicts(fanin.extract_positions(results))
        text = fanin.build_joined_text(results, conflicts)
        self.assertIn("疑似结论分歧", text)
        self.assertIn("未自动择一", text)
        self.assertIn("## 路0", text)
        self.assertIn("结论：该方法无效", text)


# ============================================================ 端到端 + 事件
class IntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "fanin.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _events(self, run_id: str) -> list[dict]:
        return self.bus.read_history(run_id, 0, 200)["items"]

    def test_conflict_returned_with_unresolved_resolution(self):
        rt = _Runtime({"p0": "结论：该方法有效", "p1": "结论：该方法无效"})
        out = run_fanout(rt, TENANT, _targets(2), max_concurrency=2)
        self.assertTrue(out["ok"], "各路都成功，ok 不应因结论分歧变 False")
        self.assertEqual(out["consensus"]["status"], "conflict")
        self.assertEqual(len(out["conflicts"]), 1)
        self.assertEqual(out["conflicts"][0]["resolution"], "unresolved")
        self.assertEqual(out["summary"]["conflict_count"], 1)
        self.assertIn("疑似结论分歧", out["joined_text"])

    def test_aligned_when_no_explicit_contradiction(self):
        rt = _Runtime({"p0": "甲说", "p1": "乙说"})
        out = run_fanout(rt, TENANT, _targets(2), max_concurrency=2)
        self.assertEqual(out["consensus"]["status"], "aligned")
        self.assertEqual(out["conflicts"], [])

    def test_insufficient_when_only_one_comparable_branch(self):
        rt = _Runtime({"p0": "结论：有效", "p1": ""})
        out = run_fanout(rt, TENANT, _targets(2), max_concurrency=2)
        self.assertEqual(out["consensus"]["status"], "insufficient")
        self.assertEqual(out["conflicts"], [])

    def test_conflict_uses_frozen_event_type_and_leaves_audit_trail(self):
        self.assertIn("audit.recorded", ALL_EVENT_TYPES)
        validate_event("audit.recorded", {"action": "fanout.conflict.detected"})
        rt = _Runtime({"p0": "结论：效率提升 23%", "p1": "结论：效率提升 45%"})
        out = run_fanout(rt, TENANT, _targets(2), max_concurrency=2,
                         bus=self.bus, run_id="run_fanin_1")
        frames = [e for e in self._events("run_fanin_1")
                  if e["type"] == "audit.recorded"]
        self.assertEqual(len(frames), 1)
        frame = frames[0]
        self.assertTrue(frame["node"].startswith("a3.fanout"))
        self.assertEqual(frame["payload"]["resolution"], "unresolved")
        self.assertEqual(frame["payload"]["conflict_count"], len(out["conflicts"]))
        self.assertEqual(frame["payload"]["conflicts"][0]["kind"], "numeric")

    def test_conflict_audit_frame_is_idempotent(self):
        rt = _Runtime({"p0": "结论：该方法有效", "p1": "结论：该方法无效"})
        for _ in range(2):
            run_fanout(rt, TENANT, _targets(2), max_concurrency=2,
                       bus=self.bus, run_id="run_fanin_2")
        frames = [e for e in self._events("run_fanin_2")
                  if e["type"] == "audit.recorded"]
        self.assertEqual(len(frames), 1, "同一批冲突不应重复留痕")

    def test_no_conflict_means_no_audit_frame(self):
        rt = _Runtime({"p0": "甲说", "p1": "乙说"})
        run_fanout(rt, TENANT, _targets(2), max_concurrency=2,
                   bus=self.bus, run_id="run_fanin_3")
        self.assertFalse([e for e in self._events("run_fanin_3")
                          if e["type"] == "audit.recorded"])

    def test_joined_event_carries_consensus(self):
        rt = _Runtime({"p0": "结论：该方法有效", "p1": "结论：该方法无效"})
        run_fanout(rt, TENANT, _targets(2), max_concurrency=2,
                   bus=self.bus, run_id="run_fanin_4")
        joined = [e for e in self._events("run_fanin_4")
                  if e["type"] == "stage.changed" and e["payload"].get("status") == "joined"]
        self.assertEqual(len(joined), 1)
        self.assertEqual(joined[0]["payload"]["consensus"], "conflict")
        self.assertEqual(joined[0]["payload"]["conflict_count"], 1)

    def test_confidence_from_plugin_is_preserved(self):
        class ConfRuntime(_Runtime):
            def invoke(self, *a, **k):
                return {"text": "结论：效率提升 23%", "confidence": 0.77}
        out = run_fanout(ConfRuntime({}), TENANT, _targets(1), max_concurrency=1)
        self.assertAlmostEqual(out["results"][0]["confidence"], 0.77)


if __name__ == "__main__":
    unittest.main()
