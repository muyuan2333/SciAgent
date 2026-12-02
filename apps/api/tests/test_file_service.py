"""文件服务测试（契约 §5.3）"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

# 必须在所有其他导入之前设置环境变量
os.environ.setdefault("SCILOOP_ENV", "test")

from fastapi.testclient import TestClient

from apps.api.app import create_app
from apps.api.audit import AuditLog
from apps.api.config import Settings
from apps.api.db import SqliteDatabase
from apps.api.events import EventBus
from apps.api.schema import initialize_all
from apps.api.security import issue_token


class TestFileService(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "test.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.settings = Settings(env="test")
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        # 注入 settings 到 app state 供文件服务使用
        self.app.state.settings = self.settings
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _get_token(self, tenant="t1", user="u1", roles=None):
        return issue_token(tenant, user, roles or ["user"])

    def test_file_upload(self):
        """测试文件上传"""
        file_content = b"Hello, World! This is a test file."
        filename = "test.txt"

        token = self._get_token("t1", "u1", ["admin"])

        # 使用正确的 multipart 格式
        response = self.client.post(
            "/v1/files/upload",
            files={"file": (filename, file_content, "text/plain")},
            data={"tenant_id": "t1"},
            headers={"Authorization": f"Bearer {token}"}
        )

        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["filename"], filename)
        self.assertEqual(data["size"], len(file_content))
        self.assertEqual(data["mime_type"], "text/plain")
        self.assertIsNotNone(data["file_id"])

    def test_file_list(self):
        """测试文件列表"""
        token = self._get_token("t1", "u1")
        # 通过 API 直接创建一些文件
        file_service = self.app.state.file_service
        file_service.create_file(tenant_id="t1", filename="test_0.txt", content=b"Content 0", mime_type="text/plain")
        file_service.create_file(tenant_id="t1", filename="test_1.txt", content=b"Content 1", mime_type="text/plain")
        file_service.create_file(tenant_id="t1", filename="test_2.txt", content=b"Content 2", mime_type="text/plain")

        response = self.client.get("/v1/files?page=1&per_page=10", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["total"], 3)
        self.assertEqual(len(data["files"]), 3)

    def test_file_delete(self):
        """测试文件删除"""
        token = self._get_token("t1", "u1")
        file_service = self.app.state.file_service

        info = file_service.create_file(
            tenant_id="t1",
            filename="delete_test.txt",
            content=b"Will be deleted",
            mime_type="text/plain"
        )

        response = self.client.delete(f"/v1/files/{info.file_id}", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(response.status_code, 200, response.text)

        # 验证已删除
        info2 = file_service.get_file("t1", info.file_id)
        self.assertIsNone(info2)

    def test_file_download(self):
        """测试文件下载"""
        token = self._get_token("t1", "u1")
        file_service = self.app.state.file_service

        file_content = b"Binary content \x00\x01\x02"
        filename = "binary.bin"

        info = file_service.create_file(
            tenant_id="t1",
            filename=filename,
            content=file_content,
            mime_type="application/octet-stream"
        )

        response = self.client.get(f"/v1/files/{info.file_id}/content", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["encoding"], "hex")
        decoded = bytes.fromhex(data["content"])
        self.assertEqual(decoded, file_content)

    def test_file_permission(self):
        """测试不同租户之间的权限隔离"""
        file_service = self.app.state.file_service

        info = file_service.create_file(
            tenant_id="t1",
            filename="private.txt",
            content=b"Private content",
            mime_type="text/plain"
        )

        # 使用 t2 的租户尝试获取
        token = self._get_token("t2", "u2")
        response = self.client.get(f"/v1/files/{info.file_id}/content", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
