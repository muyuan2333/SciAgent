"""文件摄入测试：上传文件随 run 带入后，必须真正进入 ctx.evidence 被 read/compute 节点消费。

对应修复：之前 run 创建接口不收 file_ids、executor 从不把上传文件注入证据池，
导致 read 节点恒报「无待读文献」、compute 节点 n=0。本测试覆盖：
- 文本文件被正确解码并切块注入（source=upload）
- 长文本按 ~2500 字符分片
- 不支持的二进制文件诚实跳过（不伪造内容）
- 纯 helper：_decode_text / _chunk_text
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

from apps.api.audit import AuditLog
from apps.api.config import settings
from apps.api.db import SqliteDatabase
from apps.api.events import EventBus
from apps.api.orchestration.context import RunContext
from apps.api.orchestration.executor import (
    OrchestratorExecutor, _chunk_text, _decode_text)
from apps.api.orchestration.nodes import read
from apps.api.schema import initialize_all
from apps.api.services.file_service import FileService


class TestIntakeHelpers(unittest.TestCase):
    def test_decode_text_plain(self):
        self.assertEqual(_decode_text(b"hello world", "text/plain", "a.txt"), "hello world")
        self.assertEqual(_decode_text("中文内容".encode("utf-8"), "text/markdown", "b.md"),
                         "中文内容")

    def test_decode_text_binary_skipped(self):
        # 非文本扩展名且非 pdf/docx → 返回 None（不伪造）
        self.assertIsNone(_decode_text(b"\x00\x01\x02\xff", "application/octet-stream", "x.bin"))

    def test_chunk_text_splits_long(self):
        text = "\n\n".join(f"段落{i}：" + "x" * 200 for i in range(40))  # ~8000 字符
        chunks = _chunk_text(text, size=2500, max_chunks=24)
        self.assertGreater(len(chunks), 1)
        self.assertLessEqual(len(chunks), 24)
        for c in chunks:
            self.assertLessEqual(len(c), 2500)

    def test_chunk_empty(self):
        self.assertEqual(_chunk_text(""), [])


class TestFileIntake(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "intake.db"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.fs = FileService(self.db, self.audit, settings)
        self.fs.root = Path(self.tmp.name) / "files"  # 隔离写入，避免污染项目 data/

    def tearDown(self):
        try:
            self.db.close()
        finally:
            self.tmp.cleanup()

    def _make_exec(self):
        events: list = []
        exec = OrchestratorExecutor(
            self.db, self.bus, None, "ci",
            llm_factory=None, search_fn=None, file_service=self.fs)
        exec._emit = lambda rid, et, node, payload, event_key=None: events.append(
            (et, node, payload))
        return exec, events

    def test_intake_seeds_evidence_from_upload(self):
        info = self.fs.create_file("tenant-1", "report.md",
                                   "# 季度报告\n\n营收增长 12%。".encode("utf-8"),
                                   mime_type="text/markdown")
        exec, events = self._make_exec()
        ctx = RunContext(run_id="run_x", tenant_id="tenant-1", goal="分析该文件")
        exec._intake_files("run_x", "tenant-1", ctx, {"file_ids": [info.file_id]})

        self.assertEqual(len(ctx.evidence), 1)
        item = ctx.evidence[0]
        self.assertEqual(item["source"], "upload")
        self.assertEqual(item["file_id"], info.file_id)
        self.assertIn("营收增长", item["abstract"])
        self.assertTrue(item["traceable"])
        # 上传文件必须是可引用来源：同步进 citations（否则无 search 节点时参考文献为空）
        self.assertEqual(len(ctx.citations), 1)
        self.assertEqual(ctx.citations[0]["file_id"], info.file_id)
        # 发出了 intake 起止事件
        kinds = [e[0] for e in events]
        self.assertIn("node.started", kinds)
        self.assertIn("node.finished", kinds)
        start = next(e for e in events if e[0] == "node.started")
        self.assertEqual(start[1], "intake")

    def test_intake_chunks_long_document(self):
        long_text = ("段落：数据分析显示用户留存率提升。\n" * 300)  # 远超单段上限
        info = self.fs.create_file("tenant-1", "long.txt", long_text.encode("utf-8"),
                                   mime_type="text/plain")
        exec, _ = self._make_exec()
        ctx = RunContext(run_id="run_l", tenant_id="tenant-1", goal="分析长文档")
        exec._intake_files("run_l", "tenant-1", ctx, {"file_ids": [info.file_id]})
        self.assertGreater(len(ctx.evidence), 1)
        self.assertTrue(all(e["source"] == "upload" for e in ctx.evidence))

    def test_intake_skips_unsupported_binary(self):
        # 写入无法解码的二进制内容（非 pdf/docx 扩展名）
        info = self.fs.create_file("tenant-1", "weird.bin",
                                   b"\x00\x01\x02\xff\xfe", mime_type="application/octet-stream")
        exec, _ = self._make_exec()
        ctx = RunContext(run_id="run_b", tenant_id="tenant-1", goal="分析二进制")
        exec._intake_files("run_b", "tenant-1", ctx, {"file_ids": [info.file_id]})
        # 诚实跳过：证据池不变，但留下了说明 note
        self.assertEqual(len(ctx.evidence), 0)
        self.assertTrue(any("不支持的二进制" in n for n in ctx.notes))

    def test_intake_no_file_ids_is_noop(self):
        exec, events = self._make_exec()
        ctx = RunContext(run_id="run_n", tenant_id="tenant-1", goal="无文件")
        exec._intake_files("run_n", "tenant-1", ctx, {})
        self.assertEqual(len(ctx.evidence), 0)
        self.assertEqual(len(events), 0)


class FakeLLM:
    """返回一条可解析的论断 JSON，验证 read 节点能从上传文档抽取 claim。"""
    available = True  # _client(ctx) 需要 getattr(client, "available", False) 为真

    def chat(self, messages, max_tokens=700):
        return '[{"claim": "营收同比增长 47%", "ref": 1, "support": "本季度营收 12.3 亿元，同比增长 47%"}]'


class TestReadConsumesUpload(unittest.TestCase):
    def test_read_extracts_claim_from_uploaded_doc(self):
        # 模拟「文件已摄入」后的证据条目 + 可用模型，read 应当抽出论断
        ctx = RunContext(
            run_id="run_r", tenant_id="tenant-1", goal="分析季度评审文档",
            llm=FakeLLM(), emit=lambda *a, **k: None)
        ctx.evidence = [{
            "title": "季度评审.md", "year": None, "venue": None, "source": "upload",
            "abstract": "本季度营收 12.3 亿元，同比增长 47%。客户流失率降至 3.2%。",
            "file_id": "fid-1", "doi": None, "url": None, "confidence": 1.0,
            "traceable": True, "kind": "upload",
        }]
        result = read(None, ctx)
        self.assertGreater(len(ctx.claims), 0, "read 应从上传文档抽取到论断")
        self.assertIn("47%", ctx.claims[0]["claim"])


if __name__ == "__main__":
    unittest.main()
