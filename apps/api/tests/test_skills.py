"""技能（Skill）机制测试：模板渲染、必填校验、CRUD、租户隔离、内置不可删。

技能 = 提示词 + 参数 + 分类，选中即用；不是模型自主的工具调用。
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
from apps.api.skills import (BUILTIN_SKILLS, SkillService,  # noqa: E402
                             render_prompt)

HDR_A = {"Authorization": f"Bearer {issue_token('tenant-sk-a', 'u-a', ['user'])}"}
HDR_B = {"Authorization": f"Bearer {issue_token('tenant-sk-b', 'u-b', ['user'])}"}


class RenderTest(unittest.TestCase):
    def _skill(self, params, prompt="关于{topic}，包含{part}。"):
        return {"id": "x", "prompt": prompt, "params": params}

    def test_missing_required(self):
        s = self._skill([{"name": "topic", "label": "主题", "required": True},
                         {"name": "part", "label": "章节", "required": False, "default": "概述"}])
        prompt, missing = render_prompt(s, {})
        self.assertEqual(missing, ["topic"])
        self.assertEqual(prompt, "")

    def test_default_fills_optional(self):
        s = self._skill([{"name": "topic", "label": "主题", "required": True},
                         {"name": "part", "label": "章节", "required": False, "default": "概述"}])
        prompt, missing = render_prompt(s, {"topic": "细胞凋亡"})
        self.assertEqual(missing, [])
        self.assertEqual(prompt, "关于细胞凋亡，包含概述。")

    def test_blank_string_is_missing(self):
        s = self._skill([{"name": "topic", "label": "主题", "required": True},
                         {"name": "part", "label": "章节", "required": False, "default": "概述"}])
        _, missing = render_prompt(s, {"topic": "   "})
        self.assertEqual(missing, ["topic"])

    def test_builtin_prompts_all_render(self):
        for skill in BUILTIN_SKILLS:
            values = {p["name"]: f"值{i}" for i, p in enumerate(skill["params"])}
            prompt, missing = render_prompt(skill, values)
            self.assertEqual(missing, [], skill["id"])
            self.assertNotIn("{", prompt, skill["id"])


class SkillApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = SqliteDatabase(os.path.join(self.tmp.name, "skills.sqlite3"))
        initialize_all(self.db)
        self.bus = EventBus(self.db)
        self.audit = AuditLog(self.db, bus=self.bus)
        self.app = create_app(db=self.db, bus=self.bus, audit=self.audit)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_builtin_seeded_once(self):
        first = self.client.get("/v1/skills", headers=HDR_A).json()
        second = self.client.get("/v1/skills", headers=HDR_A).json()
        self.assertEqual(first["total"], len(BUILTIN_SKILLS))
        self.assertEqual(second["total"], len(BUILTIN_SKILLS))
        cats = {s["category"] for s in first["skills"]}
        self.assertEqual(cats, {"literature", "office", "code"})

    def test_filter_by_category(self):
        data = self.client.get("/v1/skills?category=code", headers=HDR_A).json()
        self.assertTrue(data["skills"])
        self.assertTrue(all(s["category"] == "code" for s in data["skills"]))

    def test_run_requires_params(self):
        r = self.client.post("/v1/skills/builtin.office-weekly/run",
                             json={"params": {}}, headers=HDR_A)
        self.assertEqual(r.status_code, 400)
        self.assertIn("必填", r.text)

    def test_run_renders_and_sets_category(self):
        r = self.client.post("/v1/skills/builtin.office-weekly/run",
                             json={"params": {"project": "SciAgent", "highlights": "联调"}},
                             headers=HDR_A)
        self.assertEqual(r.status_code, 201, r.text)
        body = r.json()
        self.assertIn("SciAgent", body["goal"])
        self.assertIn("联调", body["goal"])
        self.assertEqual(body["category"], "office")
        self.assertEqual(body["skill_id"], "builtin.office-weekly")

        runs = self.db.query("SELECT goal, brief_json FROM runs WHERE run_uid=?",
                             (body["run_id"],))
        brief = json.loads(runs[0]["brief_json"])
        self.assertEqual(brief["skill_id"], "builtin.office-weekly")
        self.assertEqual(brief["category"], "office")

    def test_create_and_run_custom(self):
        r = self.client.post("/v1/skills", headers=HDR_A, json={
            "name": "实验方案",
            "prompt": "生成一份关于{topic}的实验方案文档，包含{parts}。",
            "category": "office",
            "params": [{"name": "topic", "label": "课题"},
                       {"name": "parts", "label": "章节", "required": False,
                        "default": "材料与方法"}],
        })
        self.assertEqual(r.status_code, 201, r.text)
        sid = r.json()["id"]
        self.assertFalse(r.json()["builtin"])

        run = self.client.post(f"/v1/skills/{sid}/run",
                               json={"params": {"topic": "细胞凋亡检测"}}, headers=HDR_A)
        self.assertEqual(run.status_code, 201)
        self.assertIn("材料与方法", run.json()["goal"])

    def test_create_auto_derives_params(self):
        """只写一句模板，参数从 {占位符} 自动推导——降低创建门槛。"""
        r = self.client.post("/v1/skills", headers=HDR_A, json={
            "name": "自动参数", "prompt": "生成一份关于{topic}的{topic_kind}文档。",
            "category": "office"})
        self.assertEqual(r.status_code, 201, r.text)
        names = [p["name"] for p in r.json()["params"]]
        self.assertEqual(names, ["topic", "topic_kind"])
        self.assertTrue(all(p["required"] for p in r.json()["params"]))

        run = self.client.post(f"/v1/skills/{r.json()['id']}/run",
                               json={"params": {"topic": "细胞凋亡", "topic_kind": "综述"}},
                               headers=HDR_A)
        self.assertEqual(run.status_code, 201)
        self.assertIn("细胞凋亡", run.json()["goal"])

    def test_reject_undeclared_placeholder(self):
        """显式声明了参数表却漏掉模板里的占位符 → 拒绝，避免运行时留空洞。"""
        r = self.client.post("/v1/skills", headers=HDR_A, json={
            "name": "坏技能", "prompt": "写{unknown}", "category": "office",
            "params": []})
        self.assertEqual(r.status_code, 400)
        self.assertIn("unknown", r.text)

    def test_builtin_not_deletable(self):
        r = self.client.delete("/v1/skills/builtin.office-weekly", headers=HDR_A)
        self.assertEqual(r.status_code, 403)

    def test_custom_delete(self):
        sid = self.client.post("/v1/skills", headers=HDR_A, json={
            "name": "临时", "prompt": "写文档", "category": "office"}).json()["id"]
        self.assertEqual(self.client.delete(f"/v1/skills/{sid}",
                                            headers=HDR_A).status_code, 200)
        ids = [s["id"] for s in self.client.get("/v1/skills", headers=HDR_A).json()["skills"]]
        self.assertNotIn(sid, ids)

    def test_tenant_isolation(self):
        sid = self.client.post("/v1/skills", headers=HDR_A, json={
            "name": "A 的技能", "prompt": "写文档", "category": "office"}).json()["id"]
        ids_b = [s["id"] for s in self.client.get("/v1/skills", headers=HDR_B).json()["skills"]]
        self.assertNotIn(sid, ids_b)
        r = self.client.post(f"/v1/skills/{sid}/run", json={"params": {}}, headers=HDR_B)
        self.assertEqual(r.status_code, 404)

    def test_service_seed_is_idempotent(self):
        svc = SkillService(self.db)
        svc.ensure_seeded("t-x")
        svc.ensure_seeded("t-x")
        n = self.db.scalar("SELECT COUNT(*) FROM skills WHERE tenant_id='t-x'")
        self.assertEqual(int(n), len(BUILTIN_SKILLS))


if __name__ == "__main__":
    unittest.main()
