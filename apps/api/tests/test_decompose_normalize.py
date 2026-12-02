"""A9 拆解适配层：模型输出归一化 + 空响应重试的回归测试。

背景：OpenAI 兼容模型经常输出「顶层数组 + 自定义 kind + 字符串依赖」，
而 vendor 只认 `{"tasks":[...]}` 且 TaskKind 是固定枚举。不归一化会静默
回落离线模板，表现为「模型配了但思维链/对话正文全空」。
"""
from __future__ import annotations

import json
import unittest

from apps.api.orchestration.decompose import (
    _normalize_decomposition, _norm_kind, _norm_deps, LLMSupervisor,
)


class _FakeLLM:
    def __init__(self, reply: str) -> None:
        self.reply = reply

    def chat(self, messages, max_tokens=900):
        return self.reply


class NormalizeTest(unittest.TestCase):
    def test_01_top_level_array_becomes_tasks_object(self):
        raw = json.dumps([
            {"kind": "define_scope", "title": "界定范围", "depends_on": []},
            {"kind": "literature_search", "title": "检索", "depends_on": ["界定范围"]},
        ], ensure_ascii=False)
        out = json.loads(_normalize_decomposition(raw))
        self.assertIsInstance(out, dict)
        self.assertEqual(len(out["tasks"]), 2)
        self.assertEqual(out["tasks"][0]["kind"], "plan")
        self.assertEqual(out["tasks"][1]["kind"], "search")

    def test_02_wrapped_object_preserved(self):
        raw = json.dumps({"tasks": [
            {"index": 0, "kind": "search", "title": "A", "depends_on": []},
        ], "estimated_total_tokens": 9000}, ensure_ascii=False)
        out = json.loads(_normalize_decomposition(raw))
        self.assertEqual(out["estimated_total_tokens"], 9000)
        self.assertEqual(out["tasks"][0]["kind"], "search")

    def test_03_markdown_fence_stripped(self):
        raw = '```json\n[{"kind":"write","title":"写","depends_on":[]}]\n```'
        out = json.loads(_normalize_decomposition(raw))
        self.assertEqual(out["tasks"][0]["kind"], "write")

    def test_04_truncated_json_salvages_complete_objects(self):
        # 模型被 max_tokens 截断：最后一个对象残缺，前两个完整
        raw = ('{"tasks": ['
               '{"index":0,"kind":"search","title":"A","depends_on":[]},'
               '{"index":1,"kind":"read","title":"B","depends_on":[0]},'
               '{"index":2,"kind":"verify","title":"C"')
        out = json.loads(_normalize_decomposition(raw))
        self.assertGreaterEqual(len(out["tasks"]), 2)
        self.assertEqual(out["tasks"][0]["kind"], "search")

    def test_05_unknown_kind_left_for_vendor_to_reject(self):
        self.assertEqual(_norm_kind("teleport"), "teleport")
        self.assertEqual(_norm_kind("evidence_grading"), "verify")
        self.assertEqual(_norm_kind("SEARCH"), "search")

    def test_06_string_deps_normalized_to_indices(self):
        # "1" 是合法的数字字符串（保留），"A" 是标题引用应丢弃
        self.assertEqual(_norm_deps(["1", 2, "A"], 4), [1, 2])
        # 1 基编号越界时减 1
        self.assertEqual(_norm_deps(["4"], 4), [3])
        self.assertEqual(_norm_deps("not-a-list", 4), [])

    def test_07_garbage_still_falls_back(self):
        fb: list[str] = []
        sup = LLMSupervisor(_FakeLLM("这个需求我理解不了"), on_fallback=fb.append)
        sup.decompose({"goal": "x"}, template="default")
        self.assertEqual(sup.last_mode, "offline")

    def test_08_unknown_kind_still_falls_back(self):
        reply = json.dumps({"tasks": [
            {"index": 0, "kind": "teleport", "title": "不存在的类型", "depends_on": []},
            {"index": 1, "kind": "write", "title": "写", "depends_on": [0]},
        ]}, ensure_ascii=False)
        sup = LLMSupervisor(_FakeLLM(reply))
        sup.decompose({"goal": "x"}, template="default")
        self.assertEqual(sup.last_mode, "offline")


if __name__ == "__main__":
    unittest.main()
