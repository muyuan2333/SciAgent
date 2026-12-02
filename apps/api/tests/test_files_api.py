"""项目文件接口测试：列表带类型、二进制直读、删除、打开/定位的越权与存在性校验。

对应问题：文件面板只能看名字，打不开、删不掉、不能定位，所有文件混在一起。
"""
from __future__ import annotations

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
from apps.api.routes.files import _kind_of  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402
from apps.api.security import issue_token  # noqa: E402

HDR_A = {"Authorization": f"Bearer {issue_token('tenant-fa', 'user-a', ['user'])}"}
HDR_B = {"Authorization": f"Bearer {issue_token('tenant-fb', 'user-b', ['user'])}"}


class KindTest(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(_kind_of("paper.pdf"), "doc")
        self.assertEqual(_kind_of("周报.docx"), "doc")
        self.assertEqual(_kind_of("data.xlsx"), "sheet")
        self.assertEqual(_kind_of("main.py"), "code")
        self.assertEqual(_kind_of("config.json"), "data")
        self.assertEqual(_kind_of("a.png"), "image")
        self.assertEqual(_kind_of("a.xyz"), "other")
        self.assertEqual(_kind_of("noext"), "other")


class FilesApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "files.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _upload(self, name: str, content: bytes, headers=HDR_A) -> dict:
        res = self.client.post("/v1/files/upload", headers=headers,
                               files={"file": (name, content, "text/plain")})
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    def test_list_includes_kind(self):
        self._upload("周报.docx", b"x")
        self._upload("main.py", b"print(1)")
        data = self.client.get("/v1/files", headers=HDR_A).json()
        kinds = {f["filename"]: f["kind"] for f in data["files"]}
        self.assertEqual(kinds["周报.docx"], "doc")
        self.assertEqual(kinds["main.py"], "code")

    def test_raw_returns_bytes(self):
        payload = "中文内容".encode("utf-8")
        info = self._upload("a.md", payload)
        res = self.client.get(f"/v1/files/{info['file_id']}/raw", headers=HDR_A)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.content, payload)

    def test_raw_rejects_other_tenant(self):
        info = self._upload("a.md", b"secret")
        res = self.client.get(f"/v1/files/{info['file_id']}/raw", headers=HDR_B)
        self.assertEqual(res.status_code, 404)

    def test_delete_removes_from_list(self):
        info = self._upload("tmp.md", b"x")
        res = self.client.delete(f"/v1/files/{info['file_id']}", headers=HDR_A)
        self.assertEqual(res.status_code, 200)
        data = self.client.get("/v1/files", headers=HDR_A).json()
        self.assertEqual(data["total"], 0)

    def test_delete_other_tenant_is_404(self):
        info = self._upload("tmp.md", b"x")
        res = self.client.delete(f"/v1/files/{info['file_id']}", headers=HDR_B)
        self.assertEqual(res.status_code, 404)

    def test_reveal_requires_existing_file(self):
        info = self._upload("tmp.md", b"x")
        res = self.client.post(f"/v1/files/{info['file_id']}/reveal", headers=HDR_A)
        self.assertEqual(res.status_code, 200)
        self.assertIn("revealed", res.json())

    def test_open_missing_file_is_404(self):
        res = self.client.post("/v1/files/nope/open", headers=HDR_A)
        self.assertEqual(res.status_code, 404)


if __name__ == "__main__":
    unittest.main()
