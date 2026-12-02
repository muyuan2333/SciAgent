"""评测自身的测试——防止它变成橡皮图章。

如果检查项永远返回「通过」，这个评测就是装饰品。这里故意把产物改坏，
确认每一类问题都能被抓到。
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

sys.path.insert(0, str(ROOT / "eval"))

from apps.api.audit import AuditLog  # noqa: E402
from apps.api.db import SqliteDatabase  # noqa: E402
from apps.api.events import EventBus  # noqa: E402
from apps.api.orchestration.executor import OrchestratorExecutor  # noqa: E402
from apps.api.schema import initialize_all  # noqa: E402
from apps.api.security import Principal  # noqa: E402
from apps.api.services.runs import RunService  # noqa: E402
from eval.run_eval import FIXTURE, check_run  # noqa: E402

TENANT = "t-evalchk"


def fake_search(*_a, **_k) -> dict:
    # 字段名必须是 results——search 节点读的就是它
    return {"results": [dict(x) for x in FIXTURE], "errors": {},
            "per_source": {"fixture": len(FIXTURE)}}


class CheckRunTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._old_data_dir = os.environ.get("SCILOOP_DATA_DIR")
        os.environ["SCILOOP_DATA_DIR"] = os.path.join(self.tmp.name, "data")
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "chk.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.runs = RunService(self.db, self.bus, self.audit)
        self.principal = Principal(tenant_id=TENANT, user_id="eval", roles=("user", "admin"))
        self.executor = OrchestratorExecutor(
            self.db, self.bus, self.runs, "ci",
            llm_factory=lambda: None, search_fn=fake_search, hitl_enabled=False)
        self.rid = self._run("CRISPR 脱靶检测的主要方法与争议")

    def tearDown(self) -> None:
        self.db.close()
        if self._old_data_dir is None:
            os.environ.pop("SCILOOP_DATA_DIR", None)
        else:
            os.environ["SCILOOP_DATA_DIR"] = self._old_data_dir
        self.tmp.cleanup()

    def _run(self, goal: str) -> str:
        rid = self.runs.create(self.principal, goal=goal, brief={"constraints": {}},
                               idem_key=None)["run_id"]
        self.executor._execute(rid, TENANT, goal, "{}")
        return rid

    def _path(self, name: str) -> Path:
        rows = self.db.query(
            "SELECT path FROM artifacts WHERE tenant_id=? AND run_id=? AND name=?",
            (TENANT, self.rid, name))
        self.assertTrue(rows, f"缺少产物 {name}")
        return Path(rows[0]["path"])

    def codes(self) -> list[str]:
        return [i["code"] for i in check_run(self.db, TENANT, self.rid)]

    # ---- 基线：正常 run 不该有问题
    def test_clean_run_has_no_issues(self):
        self.assertEqual(self.codes(), [])

    # ---- 每条检查都要能报警
    def test_detects_tampered_artifact(self):
        path = self._path("review.md")
        path.write_text(path.read_text(encoding="utf-8") + "\n偷偷加一句。", encoding="utf-8")
        self.assertIn("MANIFEST_HASH_MISMATCH", self.codes())

    def test_detects_count_mismatch(self):
        path = self._path("review.md")
        body = path.read_text(encoding="utf-8")
        # 正文谎报命中数
        body = body.replace("命中 3 条", "命中 99 条")
        if "命中 99 条" not in body:
            body = body.replace("命中", "命中 99 条", 1)
        path.write_text(body, encoding="utf-8")
        codes = self.codes()
        self.assertIn("COUNT_MISMATCH", codes)

    def test_detects_untraceable_citation(self):
        path = self._path("references.bib")
        text = path.read_text(encoding="utf-8")
        stripped = "\n".join(
            line for line in text.splitlines()
            if not line.strip().lower().startswith(("doi", "url")))
        path.write_text(stripped, encoding="utf-8")
        self.assertIn("CITATION_UNTRACEABLE", self.codes())

    def test_detects_missing_artifact(self):
        self.db.execute(
            "DELETE FROM artifacts WHERE tenant_id=? AND run_id=? AND name='references.bib'",
            (TENANT, self.rid))
        self.assertIn("ARTIFACT_MISSING", self.codes())

    def test_detects_unreadable_manifest(self):
        path = self._path("run_manifest.json")
        path.write_text("{not json", encoding="utf-8")
        self.assertIn("MANIFEST_UNREADABLE", self.codes())

    def test_detects_missing_verdicts(self):
        # 抹掉校验留痕，模拟「verify 没跑」
        self.db.execute(
            "UPDATE runs SET state_json=? WHERE tenant_id=? AND run_uid=?",
            (json.dumps({"claims": [{"claim_id": "c1"}], "evidence": [{"id": "1"}]},
                        ensure_ascii=False), TENANT, self.rid))
        self.assertIn("VERDICT_MISSING", self.codes())


if __name__ == "__main__":
    unittest.main()
