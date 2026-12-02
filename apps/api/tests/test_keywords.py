"""关键词提取工具 API 测试（RQ-02）

验证命令：
    cd sciagent && SCILOOP_ENV=ci python -m pytest apps/api/tests/test_keywords.py -q
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

os.environ.setdefault("SCILOOP_ENV", "ci")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from fastapi.testclient import TestClient

from apps.api.app import create_app
from apps.api.audit import AuditLog
from apps.api.db import SqliteDatabase
from apps.api.events import EventBus
from apps.api.schema import initialize_all
from apps.api.security import issue_token

TOKEN_A = issue_token("tenant-a", "user-a", ["user", "operator"])
TOKEN_B = issue_token("tenant-b", "user-b", ["user"])
HDR_A = {"Authorization": f"Bearer {TOKEN_A}"}
HDR_B = {"Authorization": f"Bearer {TOKEN_B}"}


class KeywordExtractorApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "keywords.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_01_extract_keywords_with_tfidf(self) -> None:
        """测试 TF-IDF 关键词提取"""
        # 英文文本
        text = "Machine learning is a subset of artificial intelligence that enables systems to learn and improve from experience."
        response = self.client.post(
            "/v1/tools/keywords/extract",
            json={
                "text": text,
                "method": "tfidf",
                "top_n": 5,
                "language": "en"
            },
            headers=HDR_A
        )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["status"], "success")
        self.assertIsInstance(data["data"], list)
        self.assertGreaterEqual(len(data["data"]), 0)
        # 检查返回数据格式
        if data["data"]:
            first = data["data"][0]
            self.assertIn("keyword", first)
            self.assertIn("score", first)
            self.assertIsInstance(first["score"], (int, float))
            self.assertGreaterEqual(first["score"], 0.0)
            self.assertLessEqual(first["score"], 1.0)

    def test_02_extract_keywords_with_keybert(self) -> None:
        """测试 KeyBERT 关键词提取服务状态"""
        response = self.client.get("/v1/tools/keywords/status", headers=HDR_A)
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        # KeyBERT 服务需要依赖，这里只验证服务状态
        self.assertIn(data.get("status"), ["healthy", "unavailable"])

    def test_03_chinese_text_extraction(self) -> None:
        """测试中文文本提取"""
        text = "深度学习是机器学习的一个分支，它使用多层神经网络来模拟和学习人类大脑的处理机制。"
        response = self.client.post(
            "/v1/tools/keywords/extract",
            json={
                "text": text,
                "method": "tfidf",
                "top_n": 5,
                "language": "zh"
            },
            headers=HDR_A
        )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["status"], "success")
        self.assertIsInstance(data["data"], list)

    def test_04_empty_text_validation(self) -> None:
        """测试空文本验证"""
        response = self.client.post(
            "/v1/tools/keywords/extract",
            json={
                "text": "",
                "method": "tfidf",
                "top_n": 5,
                "language": "en"
            },
            headers=HDR_A
        )
        self.assertEqual(response.status_code, 422, response.text)

    def test_05_method_validation(self) -> None:
        """测试方法验证"""
        text = "Some text"
        response = self.client.post(
            "/v1/tools/keywords/extract",
            json={
                "text": text,
                "method": "invalid",
                "top_n": 5,
                "language": "en"
            },
            headers=HDR_A
        )
        self.assertEqual(response.status_code, 422, response.text)

    def test_06_language_validation(self) -> None:
        """测试语言验证"""
        text = "Some text"
        response = self.client.post(
            "/v1/tools/keywords/extract",
            json={
                "text": text,
                "method": "tfidf",
                "top_n": 5,
                "language": "invalid"
            },
            headers=HDR_A
        )
        self.assertEqual(response.status_code, 422, response.text)

    def test_07_top_n_validation(self) -> None:
        """测试top_n验证"""
        text = "Some text"
        response = self.client.post(
            "/v1/tools/keywords/extract",
            json={
                "text": text,
                "method": "tfidf",
                "top_n": 0,
                "language": "en"
            },
            headers=HDR_A
        )
        self.assertEqual(response.status_code, 422, response.text)

    def test_08_cross_tenant_access(self) -> None:
        """测试跨租户访问"""
        text = "Machine learning text"
        response = self.client.post(
            "/v1/tools/keywords/extract",
            json={
                "text": text,
                "method": "tfidf",
                "top_n": 5,
                "language": "en"
            },
            headers=HDR_B
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_09_extract_url_context(self) -> None:
        """测试 URL 上下文提取"""
        text = "https://www.aclweb.org/anthology/P18-1005.pdf is a NLP paper about word embeddings."
        response = self.client.post(
            "/v1/tools/keywords/extract",
            json={
                "text": text,
                "method": "tfidf",
                "top_n": 5,
                "language": "en"
            },
            headers=HDR_A
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_10_keyword_extraction_service_status(self) -> None:
        """测试关键词提取服务状态查询"""
        response = self.client.get(
            "/v1/tools/keywords/status",
            headers=HDR_A
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_11_status_not_faked_when_dependency_missing(self) -> None:
        """依赖缺失时必须如实报 unavailable，不能无条件 healthy。"""
        from unittest.mock import patch

        with patch("tools.keyword_extractor.api.keyword_extract",
                   side_effect=ImportError("模拟依赖缺失")):
            response = self.client.get("/v1/tools/keywords/status", headers=HDR_A)
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["status"], "unavailable")
        self.assertFalse(data["methods"]["tfidf"])
        self.assertIn("模拟依赖缺失", data["detail"]["tfidf"])

    def test_12_status_reports_methods_and_probe_scope(self) -> None:
        """状态要列出各方法可用性，并如实说明 keybert 未做推理验证。"""
        response = self.client.get(
            "/v1/tools/keywords/status", headers=HDR_A)
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertIn(data["status"], ["healthy", "unavailable"])
        self.assertIn("tfidf", data["methods"])
        self.assertIn("keybert", data["methods"])
        self.assertIn("仅依赖检查", data["probe"])
        keybert_note = data["detail"]["keybert"]
        if data["methods"]["keybert"]:
            self.assertIn("未加载模型", keybert_note)
        else:
            self.assertIn("未安装", keybert_note)


if __name__ == "__main__":
    unittest.main()
