"""技能（Skill）路由：可复用任务模板的浏览与一键运行。

  GET    /v1/skills              列出技能（内置 + 自定义，按分类过滤）
  POST   /v1/skills              新建自定义技能
  DELETE /v1/skills/{skill_id}   删除自定义技能（内置不可删）
  POST   /v1/skills/{skill_id}/run  填参数 → 渲染提示词 → 直接创建 run

设计取舍：运行入口放在服务端而不是前端拼字符串，是为了让 run 的 brief 里
带上 `skill_id`，事后能追溯「这个 run 是哪个技能跑的、参数是什么」。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from ..errors import err
from ..security import Principal, current_principal
from ..skills import SkillService, render_prompt

router = APIRouter(prefix="/v1/skills", tags=["skills"])

CATEGORIES = ("literature", "office", "code")


def _svc(request: Request) -> SkillService:
    return SkillService(request.app.state.db)


class ParamIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    label: str = Field(default="", max_length=60)
    placeholder: str = Field(default="", max_length=120)
    required: bool = True
    default: str = Field(default="", max_length=500)


class SkillIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    prompt: str = Field(min_length=1, max_length=4000)
    category: str = Field(default="office", pattern="^(literature|office|code)$")
    description: str = Field(default="", max_length=300)
    params: list[ParamIn] | None = None


class RunSkillIn(BaseModel):
    params: dict[str, Any] | None = None
    file_ids: list[str] | None = None
    priority: int = 0


@router.get("")
def list_skills(request: Request,
                category: str | None = Query(default=None),
                principal: Principal = Depends(current_principal)):
    if category and category not in CATEGORIES:
        raise err("BAD_REQUEST", f"category 必须是 {' / '.join(CATEGORIES)} 之一")
    items = _svc(request).list(principal.tenant_id, category)
    return {"skills": items, "total": len(items)}


@router.post("", status_code=201)
def create_skill(body: SkillIn, request: Request,
                 principal: Principal = Depends(current_principal)):
    # params 传 None（不传）→ 由后端从 {占位符} 自动推导；传 [] 才表示「明确不要参数」
    params = [p.model_dump() for p in body.params] if body.params is not None else None
    try:
        return _svc(request).create(
            principal.tenant_id, body.name, body.prompt, body.category,
            description=body.description, params=params)
    except ValueError as exc:
        raise err("BAD_REQUEST", str(exc))


@router.delete("/{skill_id}")
def delete_skill(skill_id: str, request: Request,
                 principal: Principal = Depends(current_principal)):
    try:
        ok = _svc(request).delete(principal.tenant_id, skill_id)
    except PermissionError as exc:
        raise err("FORBIDDEN", str(exc))
    if not ok:
        raise err("NOT_FOUND", "技能不存在")
    return {"deleted": True}


@router.post("/{skill_id}/run", status_code=201)
def run_skill(skill_id: str, body: RunSkillIn, request: Request,
              principal: Principal = Depends(current_principal)):
    skill = _svc(request).get(principal.tenant_id, skill_id)
    if skill is None:
        raise err("NOT_FOUND", "技能不存在")

    prompt, missing = render_prompt(skill, body.params or {})
    if missing:
        labels = []
        spec_by_name = {str(p.get("name")): p.get("label") or p for p in skill["params"]}
        for name in missing:
            labels.append(str(spec_by_name.get(name, name)))
        raise err("BAD_REQUEST", f"缺少必填参数：{'、'.join(labels)}")

    brief: dict[str, Any] = {"category": skill["category"], "skill_id": skill["id"]}
    if body.file_ids:
        brief["file_ids"] = list(body.file_ids)
    # 参数留档，便于复现同一个技能调用
    if body.params:
        brief["skill_params"] = {k: str(v) for k, v in body.params.items() if v is not None}

    resp = request.app.state.runs.create(
        principal, prompt, brief, None, None, body.priority, None)
    resp["goal"] = prompt
    resp["skill_id"] = skill["id"]
    resp["category"] = skill["category"]
    return resp
