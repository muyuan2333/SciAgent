"""Skill：可复用的任务模板（提示词 + 参数 + 输出格式 + 分类）。

为什么需要
----------
三类任务分类解决了「走哪条链路」，但用户每次还得自己想怎么把话说清楚。
Skill 把常见任务固化下来：选一个技能 → 填两个空 → 直接跑。
它**不是**模型自主的工具调用，本质是「带参数的提示词模板 + 预设分类」，
因此可预期、可审计、失败也可复现。

红线
----
1. 内置技能不可删除（可停用），用户自定义技能按租户隔离。
2. 渲染只做 `{param}` 字符串替换，不执行任何表达式。
3. 必填参数为空直接拒绝，不替用户编内容。
"""
from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any

SKILL_DDL: list[str] = [
    """CREATE TABLE IF NOT EXISTS skills (
        id TEXT NOT NULL,
        tenant_id TEXT NOT NULL,
        name TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        category TEXT NOT NULL DEFAULT 'literature',
        prompt TEXT NOT NULL,
        params_json TEXT NOT NULL DEFAULT '[]',
        output_format TEXT NOT NULL DEFAULT '',
        builtin INTEGER NOT NULL DEFAULT 0,
        enabled INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (tenant_id, id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_skills_tenant ON skills(tenant_id, category)",
]


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _p(name: str, label: str, placeholder: str = "", required: bool = True,
       default: str = "") -> dict[str, Any]:
    return {"name": name, "label": label, "placeholder": placeholder,
            "required": required, "default": default}


# ---------------------------------------------------------------- 内置技能

BUILTIN_SKILLS: list[dict[str, Any]] = [
    # ---- 文献分析 ----
    {
        "id": "builtin.lit-review",
        "name": "文献综述",
        "description": "围绕一个主题检索、阅读、交叉验证并写出带引用的综述",
        "category": "literature",
        "params": [
            _p("topic", "研究主题", "例：阿尔茨海默病早期生物标志物", ),
            _p("focus", "关注角度", "例：诊断准确性 / 机制 / 争议点", required=False,
               default="研究进展与争议点"),
        ],
        "prompt": "写一篇关于「{topic}」的文献综述，重点覆盖{focus}，要求给出证据等级与不确定性。",
    },
    {
        "id": "builtin.lit-compare",
        "name": "方法对比",
        "description": "比较两种方法/技术的证据强度与适用边界",
        "category": "literature",
        "params": [
            _p("a", "方法 A", "例：CRISPR-Cas9"),
            _p("b", "方法 B", "例：碱基编辑"),
            _p("scene", "应用场景", "例：遗传病治疗", required=False, default="临床前研究"),
        ],
        "prompt": "比较「{a}」与「{b}」在{scene}中的证据强度、适用边界与主要争议。",
    },
    {
        "id": "builtin.lit-map",
        "name": "研究现状梳理",
        "description": "梳理某方向的主流方法、关键结论与空白点",
        "category": "literature",
        "params": [_p("topic", "研究方向", "例：单细胞多组学在肿瘤微环境中的应用")],
        "prompt": "梳理「{topic}」的研究现状：主流方法、关键结论、尚未解决的问题。",
    },
    # ---- 通用办公 ----
    {
        "id": "builtin.office-weekly",
        "name": "周报",
        "description": "生成一份结构完整的 Word 周报，保存到桌面",
        "category": "office",
        "params": [
            _p("project", "项目/团队", "例：SciAgent 平台"),
            _p("highlights", "本周重点", "用逗号分隔，例：完成接口联调,修复 3 个缺陷",
               required=False, default="按常规研发节奏推进"),
        ],
        "prompt": "在桌面新建一份关于「{project}」的周报文档，本周重点包含：{highlights}。",
    },
    {
        "id": "builtin.office-report",
        "name": "分析报告",
        "description": "生成一份带结论与建议的分析报告文档",
        "category": "office",
        "params": [
            _p("topic", "报告主题", "例：某产品近三个月用户留存变化"),
            _p("audience", "面向对象", "例：管理层 / 技术团队", required=False, default="管理层"),
        ],
        "prompt": "生成一份关于「{topic}」的分析报告，面向{audience}，包含结论与可执行建议。",
    },
    {
        "id": "builtin.office-excel",
        "name": "实验记录表",
        "description": "新建一个 Excel 表格用于记录实验分组与结果",
        "category": "office",
        "params": [_p("subject", "记录内容", "例：细胞活力实验分组")],
        "prompt": "新建一个用于记录「{subject}」的实验数据表格（Excel）。",
    },
    {
        "id": "builtin.office-meeting",
        "name": "会议纪要",
        "description": "把会议要点整理成结构化纪要文档",
        "category": "office",
        "params": [
            _p("meeting", "会议名称", "例：平台周会"),
            _p("points", "讨论要点", "用逗号分隔，例：排期,风险,资源", required=False,
               default="进展、风险、待办"),
        ],
        "prompt": "在桌面生成一份「{meeting}」的会议纪要文档，覆盖：{points}。",
    },
    # ---- 代码开发 ----
    {
        "id": "builtin.code-script",
        "name": "写脚本",
        "description": "按需求生成一个可直接运行的 Python 脚本",
        "category": "code",
        "params": [
            _p("task", "脚本功能", "例：批量重命名目录下的图片"),
            _p("constraint", "额外要求", "例：支持 --dry-run / 无第三方依赖", required=False,
               default="只用标准库，带注释与入口判断"),
        ],
        "prompt": "写一个「{task}」的 Python 脚本，要求：{constraint}。",
    },
    {
        "id": "builtin.code-api",
        "name": "写接口",
        "description": "生成一个 HTTP/Flask 接口的最小可用实现",
        "category": "code",
        "params": [
            _p("resource", "接口用途", "例：健康检查"),
            _p("stack", "技术栈", "例：Flask / FastAPI", required=False, default="Flask"),
        ],
        "prompt": "用 {stack} 实现一个「{resource}」的 HTTP 接口，包含参数校验与错误返回。",
    },
    {
        "id": "builtin.code-fix",
        "name": "看报错修代码",
        "description": "描述报错现象，生成修复后的代码",
        "category": "code",
        "params": [
            _p("problem", "报错/现象", "例：KeyError: 'user_id' 出现在解析接口返回时"),
            _p("context", "代码背景", "例：从 JSON 里取用户信息", required=False,
               default="无额外背景"),
        ],
        "prompt": "帮我修一下这段代码的报错：{problem}。背景：{context}。请给出完整修复后的代码。",
    },
]

_PLACEHOLDER = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


def skill_params(skill: dict[str, Any]) -> list[dict[str, Any]]:
    """取参数声明。DB 行里是 `params_json` 字符串，内存对象里是 `params` 列表。"""
    raw = skill.get("params")
    if raw is None:
        raw = skill.get("params_json")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = []
    return raw if isinstance(raw, list) else []


def render_prompt(skill: dict[str, Any], params: dict[str, Any] | None = None
                  ) -> tuple[str, list[str]]:
    """把参数填进模板。返回 `(prompt, missing)`；`missing` 非空时调用方必须拒绝执行。"""
    values = {k: str(v).strip() for k, v in (params or {}).items()
              if v is not None and str(v).strip()}
    missing: list[str] = []
    for spec in skill_params(skill):
        name = str(spec.get("name") or "")
        if not name:
            continue
        if values.get(name):
            continue
        if spec.get("required", True):
            missing.append(name)
        elif spec.get("default"):
            values[name] = str(spec["default"])
    if missing:
        return "", missing

    def _sub(m: re.Match) -> str:
        key = m.group(1)
        return values.get(key, "")

    prompt = _PLACEHOLDER.sub(_sub, str(skill.get("prompt") or ""))
    prompt = re.sub(r"\s{2,}", " ", prompt).strip()
    return prompt, []


def row_to_skill(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["params"] = skill_params(d)
    d["builtin"] = bool(d.get("builtin"))
    d["enabled"] = bool(d.get("enabled", 1))
    d.pop("params_json", None)
    d.pop("tenant_id", None)
    return d


class SkillService:
    """技能 CRUD + 内置技能按租户播种。"""

    def __init__(self, db: Any) -> None:
        self.db = db

    # ---------------------------------------------------------- 播种
    def ensure_seeded(self, tenant_id: str) -> None:
        ts = _now()
        for s in BUILTIN_SKILLS:
            self.db.execute(
                "INSERT OR IGNORE INTO skills(id,tenant_id,name,description,category,"
                "prompt,params_json,output_format,builtin,enabled,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (s["id"], tenant_id, s["name"], s.get("description", ""),
                 s["category"], s["prompt"],
                 json.dumps(s.get("params", []), ensure_ascii=False),
                 s.get("output_format", ""), 1, 1, ts, ts))

    # ---------------------------------------------------------- 读
    def list(self, tenant_id: str, category: str | None = None) -> list[dict[str, Any]]:
        self.ensure_seeded(tenant_id)
        sql = ("SELECT * FROM skills WHERE tenant_id=? AND enabled=1")
        args: list[Any] = [tenant_id]
        if category:
            sql += " AND category=?"
            args.append(category)
        sql += " ORDER BY builtin DESC, category, name"
        return [row_to_skill(r) for r in self.db.query(sql, tuple(args))]

    def get(self, tenant_id: str, skill_id: str) -> dict[str, Any] | None:
        self.ensure_seeded(tenant_id)
        rows = self.db.query("SELECT * FROM skills WHERE tenant_id=? AND id=?",
                             (tenant_id, skill_id))
        return row_to_skill(rows[0]) if rows else None

    # ---------------------------------------------------------- 写
    def create(self, tenant_id: str, name: str, prompt: str, category: str = "office",
               description: str = "", params: list[dict[str, Any]] | None = None,
               ) -> dict[str, Any]:
        if not name.strip():
            raise ValueError("技能名称不能为空")
        if not prompt.strip():
            raise ValueError("提示词不能为空")
        used = list(dict.fromkeys(_PLACEHOLDER.findall(prompt)))
        if params is None:
            # 没显式声明参数时，按提示词里的 {占位符} 自动生成，全部必填。
            # 「写一句模板就能用」比「先填一张参数表」重要得多。
            params = [{"name": n, "label": n, "placeholder": "", "required": True,
                       "default": ""} for n in used]
        declared = {str(p.get("name")) for p in params if p.get("name")}
        unknown = sorted(set(used) - declared)
        if unknown:
            raise ValueError(f"提示词里的占位符未声明参数：{', '.join(unknown)}")
        sid = f"user.{uuid.uuid4().hex[:12]}"
        ts = _now()
        self.db.execute(
            "INSERT INTO skills(id,tenant_id,name,description,category,prompt,params_json,"
            "output_format,builtin,enabled,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, tenant_id, name.strip(), description.strip(), category, prompt.strip(),
             json.dumps(params or [], ensure_ascii=False), "", 0, 1, ts, ts))
        return self.get(tenant_id, sid) or {}

    def delete(self, tenant_id: str, skill_id: str) -> bool:
        self.ensure_seeded(tenant_id)      # 未播种时内置技能还不存在，会误报 404
        rows = self.db.query("SELECT builtin FROM skills WHERE tenant_id=? AND id=?",
                             (tenant_id, skill_id))
        if not rows:
            return False
        if int(rows[0]["builtin"] or 0):
            raise PermissionError("内置技能不可删除")
        self.db.execute("DELETE FROM skills WHERE tenant_id=? AND id=?", (tenant_id, skill_id))
        return True


__all__ = ["SKILL_DDL", "BUILTIN_SKILLS", "SkillService", "render_prompt",
           "row_to_skill", "skill_params"]
