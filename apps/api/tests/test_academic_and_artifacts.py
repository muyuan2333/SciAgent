"""学术检索与运行产物的回归测试（不依赖外网）。

覆盖：
1. `search_all` 的归一化 / 去重 / 完整度打分 / 逐源错误隔离；
2. `/v1/academic/search` 接口形状与非法来源；
3. 运行流程真的写出 review.md 并登记为可下载产物；
4. 产物下载需要鉴权。

跑法：
    cd sciagent && SCILOOP_ENV=ci python -m pytest apps/api/tests/test_academic_and_artifacts.py -q
"""
from __future__ import annotations

import os
import json
import tempfile
import time
import unittest
from unittest import mock

sys_path_fix = True  # noqa: F841  (占位，保持与其它测试一致的导入顺序)

import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

os.environ.setdefault("SCILOOP_ENV", "ci")

from fastapi.testclient import TestClient  # noqa: E402

from pathlib import Path  # noqa: E402

from apps.api.app import create_app  # noqa: E402
from apps.api.audit import AuditLog  # noqa: E402
from apps.api.db import SqliteDatabase  # noqa: E402
from apps.api.events import EventBus  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402
from apps.api.security import issue_token  # noqa: E402
from apps.api.services.academic_search import normalize, search_all  # noqa: E402

HDR = {"Authorization": f"Bearer {issue_token('tenant-ac', 'u-ac', ['user', 'operator', 'admin'])}"}


# ---------------------------------------------------------------- 归一化
class NormalizeTest(unittest.TestCase):
    def test_pubmed_fields(self) -> None:
        item = normalize("pubmed", {
            "pubmed_id": "123", "title": "T", "authors": ["A"],
            "journal": "J", "publication_date": "2023-05-01",
            "abstract": "x" * 200, "doi": "10.1/abc"})
        self.assertEqual(item["id"], "123")
        self.assertTrue(item["url"].startswith("https://pubmed.ncbi.nlm.nih.gov/"))
        self.assertEqual(item["year"], "2023")
        self.assertEqual(item["confidence_basis"], "metadata_completeness")
        self.assertGreaterEqual(item["confidence"], 0.85)

    def test_missing_metadata_lowers_confidence(self) -> None:
        rich = normalize("crossref", {"doi": "10.1/x", "title": "T", "authors": ["A"],
                                      "year": "2020", "abstract": "y" * 200})
        poor = normalize("crossref", {"title": "T"})
        self.assertGreater(rich["confidence"], poor["confidence"])
        self.assertEqual(poor["year"], "")

    def test_year_extracted_from_date(self) -> None:
        self.assertEqual(normalize("arxiv", {"title": "T", "published_date": "2021-09-30T00:00:00Z"})["year"], "2021")


# ---------------------------------------------------------------- 融合
class SearchAllTest(unittest.TestCase):
    def test_dedup_prefers_richer_record(self) -> None:
        table = {
            "arxiv": lambda q, n: [{"arxiv_id": "1", "title": "Dup", "doi": "10.9/z"}],
            "crossref": lambda q, n: [{"doi": "10.9/z", "title": "Dup", "authors": ["A"],
                                       "year": "2022", "abstract": "z" * 200}],
        }
        with mock.patch("apps.api.services.academic_search._table", return_value=table):
            out = search_all("q", ["arxiv", "crossref"], 3)
        self.assertEqual(out["count"], 1, "同 DOI 应合并")
        self.assertEqual(out["results"][0]["source"], "crossref", "应保留信息更全的那条")

    def test_one_source_failure_does_not_break_others(self) -> None:
        def boom(q, n):
            raise RuntimeError("upstream 502")

        table = {"pubmed": boom, "arxiv": lambda q, n: [{"arxiv_id": "2", "title": "Ok"}]}
        with mock.patch("apps.api.services.academic_search._table", return_value=table):
            out = search_all("q", ["pubmed", "arxiv"], 3)
        self.assertEqual(out["per_source"]["pubmed"], 0)
        self.assertEqual(out["per_source"]["arxiv"], 1)
        self.assertIn("pubmed", out["errors"])
        self.assertEqual(out["count"], 1)

    def test_empty_result_is_explained(self) -> None:
        table = {"arxiv": lambda q, n: []}
        with mock.patch("apps.api.services.academic_search._table", return_value=table):
            out = search_all("q", ["arxiv"], 3)
        self.assertEqual(out["count"], 0)
        self.assertIn("_all", out["errors"], "空结果必须给出原因而不是静默 0 条")


# ---------------------------------------------------------------- 接口
class AcademicApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = create_app()
        cls.client = TestClient(cls.app)

    def test_search_shape(self) -> None:
        fake = {"query": "q", "sources": ["arxiv"], "per_source": {"arxiv": 1}, "count": 1,
                "results": [{"source": "arxiv", "id": "1", "title": "T", "authors": [],
                             "year": "2024", "venue": "arXiv", "abstract": "", "doi": "",
                             "url": "https://arxiv.org/abs/1", "confidence": 0.6,
                             "confidence_basis": "metadata_completeness"}],
                "errors": {}}
        with mock.patch("apps.api.routes.academic.search_all", return_value=fake):
            r = self.client.post("/v1/academic/search", json={"query": "q"}, headers=HDR)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["count"], 1)

    def test_unknown_source_rejected(self) -> None:
        r = self.client.post("/v1/academic/search",
                             json={"query": "q", "sources": ["cnki"]}, headers=HDR)
        self.assertEqual(r.status_code, 409)

    def test_requires_auth(self) -> None:
        r = self.client.post("/v1/academic/search", json={"query": "q"})
        self.assertEqual(r.status_code, 401)


# ---------------------------------------------------------------- 产物
class ArtifactTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._saved = {k: os.environ.get(k) for k in
                       ("SCILOOP_DATA_DIR", "SCILOOP_DEMO_EXECUTOR",
                        "SCILOOP_DEMO_HITL", "SCILOOP_DEMO_TICK")}
        os.environ["SCILOOP_DATA_DIR"] = self.tmp.name
        os.environ["SCILOOP_DEMO_EXECUTOR"] = "1"
        os.environ["SCILOOP_DEMO_HITL"] = "0"
        os.environ["SCILOOP_DEMO_TICK"] = "0.01"

        fake = {"query": "q", "sources": ["arxiv"], "per_source": {"arxiv": 1}, "count": 1,
                "results": [{"source": "arxiv", "id": "2401.00001", "title": "A Real Paper",
                             "authors": ["Ada L"], "year": "2024", "venue": "arXiv",
                             "abstract": "", "doi": "", "url": "https://arxiv.org/abs/2401.00001",
                             "confidence": 0.75,
                             "confidence_basis": "metadata_completeness"}],
                "errors": {}}
        self.patcher = mock.patch("apps.api.app.search_all", return_value=fake)
        self.patcher.start()
        self.app = create_app()
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.patcher.stop()
        executor = getattr(self.app.state, "demo_executor", None)
        if executor is not None:
            executor.stop()
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def _wait_done(self, run_id: str) -> list[dict]:
        deadline = time.time() + 90
        while time.time() < deadline:
            items = self.client.get(
                f"/v1/runs/{run_id}/events/history?limit=400", headers=HDR).json()["items"]
            if any(e["type"] == "run.finished" for e in items):
                return items
            time.sleep(0.2)
        self.fail("运行未在时限内完成")

    def test_run_writes_downloadable_artifact(self) -> None:
        rid = self.client.post("/v1/runs", json={"goal": "graph neural nets"}, headers=HDR).json()["run_id"]
        items = self._wait_done(rid)

        citations = [e["payload"] for e in items if e["type"] == "citation.resolved"]
        self.assertTrue(citations, "没有 citation.resolved 事件")
        self.assertGreaterEqual(citations[0]["hits"], 1, "检索命中数不应为 0")

        finished = [e["payload"] for e in items if e["type"] == "node.finished"]
        self.assertTrue(finished, "没有产物事件")
        artifact = finished[0]["artifact"]
        self.assertEqual(artifact["name"], "review.md")
        self.assertGreater(artifact["size_bytes"], 0)
        self.assertEqual(artifact["references"], 1)

        # 文件真的落在磁盘上
        path = os.path.join(self.tmp.name, "artifacts", rid, "review.md")
        self.assertTrue(os.path.isfile(path), f"产物文件不存在：{path}")
        with open(path, encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("参考文献", content)
        self.assertIn("A Real Paper", content)

        # 可下载且需要鉴权
        r = self.client.get(f"/v1/runs/{rid}/artifacts/review.md", headers=HDR)
        self.assertEqual(r.status_code, 200)
        self.assertIn("参考文献", r.text)
        self.assertEqual(
            self.client.get(f"/v1/runs/{rid}/artifacts/review.md").status_code, 401)


class ArtifactListTest(unittest.TestCase):
    """右侧栏「本轮产物」依赖这个列表：跑完得知道有哪些文件名可以下。

    此前只有 `GET /artifacts/{name}`——前端必须先知道名字，而产物名是执行期
    才确定的（review.md / references.bib / 具体文档名），前端猜不出来。
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "art.db"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)
        self.rid = self.client.post("/v1/runs", json={"goal": "graph neural nets"},
                                    headers=HDR).json()["run_id"]
        self._seed()

    def tearDown(self) -> None:
        try:
            self.db.close()
        finally:
            self.tmp.cleanup()

    def _seed(self) -> None:
        run_dir = Path(self.tmp.name) / "artifacts" / self.rid
        run_dir.mkdir(parents=True, exist_ok=True)
        for name, body in (("review.md", "# 综述"),
                           ("references.bib", "@article{a}"),
                           ("analysis.json", "{}")):
            (run_dir / name).write_text(body, encoding="utf-8")
            self.db.execute(
                "INSERT INTO artifacts(tenant_id,run_id,name,path,size_bytes,created_at) "
                "VALUES(?,?,?,?,?,?)",
                ("tenant-ac", self.rid, name, str(run_dir / name),
                 len(body.encode("utf-8")), "2026-11-10T00:00:00.000Z"))

    def test_lists_all_artifacts(self) -> None:
        r = self.client.get(f"/v1/runs/{self.rid}/artifacts", headers=HDR)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["total"], 3)
        names = [i["name"] for i in body["items"]]
        self.assertEqual(names, ["review.md", "references.bib", "analysis.json"])
        kinds = {i["name"]: i["kind"] for i in body["items"]}
        self.assertEqual(kinds["review.md"], "markdown")
        self.assertEqual(kinds["references.bib"], "bib")
        self.assertEqual(kinds["analysis.json"], "json")
        self.assertTrue(all("path" not in i for i in body["items"]),
                        "列表不该回传服务器绝对路径")

    def test_requires_auth(self) -> None:
        self.assertEqual(
            self.client.get(f"/v1/runs/{self.rid}/artifacts").status_code, 401)

    def test_other_tenant_gets_404(self) -> None:
        other = {"Authorization": f"Bearer {issue_token('t-other', 'u9', ['user'])}"}
        self.assertEqual(
            self.client.get(f"/v1/runs/{self.rid}/artifacts", headers=other).status_code,
            404, "跨租户应伪装成不存在")

    def test_unknown_run_404(self) -> None:
        r = self.client.get("/v1/runs/run_nope/artifacts", headers=HDR)
        self.assertEqual(r.status_code, 404)

    def test_download_path_still_works(self) -> None:
        """列表 + 下载要配套：列表给名字，下载拿内容。"""
        listed = self.client.get(f"/v1/runs/{self.rid}/artifacts", headers=HDR).json()
        name = listed["items"][0]["name"]
        r = self.client.get(f"/v1/runs/{self.rid}/artifacts/{name}", headers=HDR)
        self.assertEqual(r.status_code, 200)
        self.assertIn("综述", r.text)


class ExportDocxTest(unittest.TestCase):
    """「把搜到的整理成文档」的正解：把已写好的 review.md 导出成 Word，不重跑。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "exp.db"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)
        self.rid = self.client.post("/v1/runs", json={"goal": "graph neural nets"},
                                    headers=HDR).json()["run_id"]
        self.run_dir = Path(self.tmp.name) / "artifacts" / self.rid
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.md = "# 综述\n\n| 方法 | 证据 |\n| --- | --- |\n| A | 强 |\n"
        (self.run_dir / "review.md").write_text(self.md, encoding="utf-8")
        self.db.execute(
            "INSERT INTO artifacts(tenant_id,run_id,name,path,size_bytes,created_at) "
            "VALUES(?,?,?,?,?,?)",
            ("tenant-ac", self.rid, "review.md", str(self.run_dir / "review.md"),
             len(self.md.encode("utf-8")), "2026-11-10T00:00:00.000Z"))

    def tearDown(self) -> None:
        try:
            self.db.close()
        finally:
            self.tmp.cleanup()

    def test_export_creates_docx_and_registers(self) -> None:
        r = self.client.post(f"/v1/runs/{self.rid}/export", json={}, headers=HDR)
        self.assertEqual(r.status_code, 201, r.text)
        body = r.json()
        self.assertTrue(body["artifact"].endswith(".docx"))
        self.assertGreater(body["size_bytes"], 0)

        dest = Path(body["path"])
        self.assertTrue(dest.is_file())
        self.assertEqual(dest.read_bytes()[:2], b"PK", "docx 应是 zip 容器")

        # 登记后能在产物列表里看到，并能下载
        listed = self.client.get(f"/v1/runs/{self.rid}/artifacts", headers=HDR).json()
        names = [i["name"] for i in listed["items"]]
        self.assertIn(body["artifact"], names)
        dl = self.client.get(
            f"/v1/runs/{self.rid}/artifacts/{body['artifact']}", headers=HDR)
        self.assertEqual(dl.status_code, 200)
        self.assertTrue(dl.content.startswith(b"PK"))

    def test_export_filename_is_sanitized(self) -> None:
        r = self.client.post(f"/v1/runs/{self.rid}/export",
                             json={"file_name": "../逃出去.docx"}, headers=HDR)
        self.assertEqual(r.status_code, 201, r.text)
        name = r.json()["artifact"]
        self.assertNotIn("/", name)
        self.assertNotIn("..", name)
        # 文件必须落在本轮目录内，不能顺着 .. 写到别处
        self.assertEqual(Path(r.json()["path"]).parent, self.run_dir)

    def test_export_without_review_md_is_404(self) -> None:
        rid = self.client.post("/v1/runs", json={"goal": "另一个课题"},
                               headers=HDR).json()["run_id"]
        r = self.client.post(f"/v1/runs/{rid}/export", json={}, headers=HDR)
        self.assertEqual(r.status_code, 404, r.text)
        self.assertIn("正文", r.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
