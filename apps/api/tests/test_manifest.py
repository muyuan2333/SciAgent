"""复现清单（run_manifest.json）测试。

清单的价值在于「能判断产物有没有被改过、这次是怎么跑出来的」。所以重点测：
产物 sha256 真实、模型标识不含密钥、缺产物时不编造、端点与落盘一致。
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
from apps.api.services.manifest import (MANIFEST_NAME, build_manifest,  # noqa: E402
                                       write_manifest)

HDR = {"Authorization": f"Bearer {issue_token('t-mf', 'u-mf', ['user'])}"}
TS = "2026-11-10T00:00:00.000Z"


class ManifestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "mf.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)
        self.run_id = self._make_run()
        self.out_dir = Path(self.tmp.name) / "artifacts"
        self._write_artifact("review.md", "# 正文\n\n证据 3 条。")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _make_run(self, tenant: str = "t-mf") -> str:
        rid = "run_mf_" + tenant
        state = {"goal": "评估 CRISPR 脱靶检测", "evidence": [{"id": "1"}],
                 "citations": [{"title": "Paper A", "doi": "10.1/a"}],
                 "claims": [{"claim_id": "c1"}], "verified_claims": ["c1"],
                 "constraints": {"length": 800}, "kb_ids": ["kb1"]}
        self.db.execute(
            "INSERT INTO runs(run_uid,tenant_id,user_id,goal,status,state_json,version,"
            "brief_json,kb_ids_json,stage,gates_passed_json,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, tenant, "u-mf", "评估 CRISPR 脱靶检测", "completed",
             json.dumps(state, ensure_ascii=False), 1,
             json.dumps({"category": "literature"}), '["kb1"]', "done", "{}", TS, TS))
        return rid

    def _write_artifact(self, name: str, content: str) -> Path:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        path = self.out_dir / name
        path.write_text(content, encoding="utf-8")
        self.app.state.runs.register_artifact("t-mf", self.run_id, name, str(path))
        return path

    # ---- 组装
    def test_build_contains_reproducible_fields(self):
        m = build_manifest(self.db, "t-mf", self.run_id,
                           extra={"template": "literature_review",
                                  "decompose_mode": "offline"})
        self.assertEqual(m["manifest_version"], 1)
        self.assertEqual(m["template"], "literature_review")
        self.assertEqual(m["decompose_mode"], "offline")
        self.assertEqual(m["counts"]["evidence"], 1)
        self.assertEqual(m["counts"]["verified"], 1)
        self.assertEqual(m["constraints"], {"length": 800})
        self.assertIn("model", m)
        self.assertIn("configured", m["model"])

    def test_sha256_is_real(self):
        m = build_manifest(self.db, "t-mf", self.run_id)
        art = next(a for a in m["artifacts"] if a["name"] == "review.md")
        self.assertEqual(len(art["sha256"]), 64)
        import hashlib
        expect = hashlib.sha256((self.out_dir / "review.md").read_bytes()).hexdigest()
        self.assertEqual(art["sha256"], expect)

    def test_no_api_key_in_manifest(self):
        m = build_manifest(self.db, "t-mf", self.run_id)
        dumped = json.dumps(m, ensure_ascii=False)
        for forbidden in ("api_key", "sk-", "Authorization"):
            self.assertNotIn(forbidden, dumped)

    def test_write_persists_and_registers_artifact(self):
        out = write_manifest(self.db, self.app.state.runs, "t-mf", self.run_id,
                             extra={"template": "default"}, out_dir=self.out_dir)
        self.assertTrue(out["ok"], out)
        path = Path(out["path"])
        self.assertTrue(path.is_file())
        rows = self.db.query(
            "SELECT name, sha256 FROM artifacts WHERE run_id=? AND name=?",
            (self.run_id, MANIFEST_NAME))
        self.assertTrue(rows)
        self.assertEqual(len(rows[0]["sha256"]), 64)

    def test_missing_run_returns_error_not_crash(self):
        out = write_manifest(self.db, self.app.state.runs, "t-mf", "run_nope",
                             out_dir=self.out_dir)
        self.assertFalse(out["ok"])
        self.assertIn("不存在", out["error"])

    # ---- 端点
    def test_endpoint_regenerates_when_not_written(self):
        resp = self.client.get(f"/v1/runs/{self.run_id}/manifest", headers=HDR)
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["run_id"], self.run_id)
        self.assertEqual(body["goal"], "评估 CRISPR 脱靶检测")

    def test_endpoint_serves_written_file(self):
        write_manifest(self.db, self.app.state.runs, "t-mf", self.run_id,
                       extra={"template": "literature_review"}, out_dir=self.out_dir)
        body = self.client.get(f"/v1/runs/{self.run_id}/manifest", headers=HDR).json()
        self.assertEqual(body["template"], "literature_review")

    def test_other_tenant_cannot_read(self):
        hdr_b = {"Authorization": f"Bearer {issue_token('t-mf-b', 'u-b', ['user'])}"}
        resp = self.client.get(f"/v1/runs/{self.run_id}/manifest", headers=hdr_b)
        self.assertEqual(resp.status_code, 404)

    def test_artifact_download_matches_manifest_hash(self):
        """清单说产物是什么样，下载到的就必须是什么样——否则清单没意义。"""
        write_manifest(self.db, self.app.state.runs, "t-mf", self.run_id,
                       out_dir=self.out_dir)
        manifest = self.client.get(f"/v1/runs/{self.run_id}/manifest", headers=HDR).json()
        art = next(a for a in manifest["artifacts"] if a["name"] == "review.md")
        resp = self.client.get(f"/v1/runs/{self.run_id}/artifacts/review.md", headers=HDR)
        self.assertEqual(resp.status_code, 200)
        import hashlib
        self.assertEqual(hashlib.sha256(resp.content).hexdigest(), art["sha256"])


if __name__ == "__main__":
    unittest.main()
