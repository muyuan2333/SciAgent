"""run 结束时的长期记忆回流 —— 跨轮复利的**上游**。

以前 `MemoryService.put` 只有手工 ``PUT /v1/memory/...`` 会调用，编排链路零写入：
plan 节点虽然会 ``iter_for_context`` 读记忆，但库里永远不会自动多出一条，
所谓「跨轮复利」实际要人手喂。本模块在 run 成功收尾时把两类**可复用事实**写回去：

1. ``finding``：verify 判定为 ``supported``（status=verified）或**可溯源的**
   ``partial``（status=candidate，text 前缀明确写「未做语义校验」）的论断。
   无模型时 verify 只会产出 partial，若只收 supported，最常见的离线配置下
   记忆回流会永远空转。被驳回/不可溯源/未校验的绝不入库。
2. ``constraint``：用户随 run 明确给出的 brief.constraints。这类无条件适用于
   后续所有 run（``_load_memories`` 对 preference/constraint 不做词面相关性过滤）。

写入纪律：
- key 由**内容**派生（不含 run_id），跨 run 同内容天然幂等去重；
- value 只放稳定字段，不放时间戳/run_id，避免同 key 不同 hash 触发
  ``MemoryService.put`` 的 content conflict（该异常被如实记为 skipped，不覆盖旧结论）；
- ``source_run_id`` 走 put 的正式参数（写进列，不进 value）；
- 隐私 scrub 由 MemoryService.put 统一执行，本模块不绕过它；
- 任何失败都只回报、**不抛**，绝不让记忆回流拖垮已经完成的 run。
"""
from __future__ import annotations

import hashlib
from typing import Any

from kb.memory.store import scrub

from .workspaces import workspace_ns_id

MAX_FINDINGS = 8
MAX_CONSTRAINTS = 6
_NAMESPACE = "project"

# verdict → (记忆 status, text 前缀)。partial 降级为 candidate 并显式标注强度，
# 保证下游读到它时不会误当成「已确认事实」。
_ACCEPTED_VERDICTS: dict[str, tuple[str, str]] = {
    "supported": ("verified", ""),
    "partial": ("candidate", "【证据部分支持·未做语义校验】"),
}


def _stable_key(prefix: str, *parts: str) -> str:
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]
    return f"{prefix}:{digest}"


def _workspace_of(db: Any, run_id: str) -> str:
    """从 runs 表反查归属。ctx 上没有 workspace_id 时（旧调用/测试）走这里兜底。"""
    try:
        return str(db.scalar("SELECT workspace_id FROM runs WHERE run_uid=?",
                             (run_id,)) or "")
    except Exception:
        return ""


def _constraint_pairs(brief: dict | None) -> list[tuple[str, str]]:
    """取用户明确写进 brief 的约束；嵌套结构压平成可读文本，不猜测隐含偏好。"""
    raw = (brief or {}).get("constraints")
    out: list[tuple[str, str]] = []
    if isinstance(raw, dict):
        for key, value in raw.items():
            k = str(key).strip()[:80]
            v = str(value).strip()[:200] if not isinstance(value, (dict, list)) else \
                str(value)[:200]
            if k and v:
                out.append((k, v))
    elif isinstance(raw, list):
        for item in raw:
            text = str(item).strip()[:200]
            if text:
                out.append(("constraint", text))
    return out[:MAX_CONSTRAINTS]


def persist_run_memories(memory: Any, db: Any, tenant_id: str, run_id: str,
                         goal: str, ctx: Any, brief: dict | None = None) -> dict:
    """把本轮可复用的事实写进 MemoryService。返回结果字典供事件如实回报。

    返回 ``{"written", "findings", "constraints", "skipped", "errors", "reason"}``；
    ``ok=False`` 只表示没写（服务未装配 / 没有合格结论），不是运行失败。
    """
    out: dict[str, Any] = {"ok": False, "written": 0, "findings": 0,
                           "constraints": 0, "skipped": 0, "errors": [],
                           "reason": ""}
    if memory is None or db is None:
        out["reason"] = "记忆服务未装配，跳过回流"
        return out

    goal_text = str(goal or "").strip()[:300]
    verdicts = dict(getattr(ctx, "claim_verdicts", {}) or {})
    claims = list(getattr(ctx, "claims", []) or [])
    # 归属到本 run 的工作空间：默认空间沿用 tenant_id（存量语义不变），
    # 自建空间加后缀。这样两个课题的结论不会互相污染。
    ws = getattr(ctx, "workspace_id", None)
    if ws is None:                      # 旧 RunContext / 测试替身：回落到 DB 查询
        ws = _workspace_of(db, run_id)
    ns_id = workspace_ns_id(tenant_id, ws or "")

    # ---- 1) 只收「可复用」的论断：supported 或可溯源的 partial ----
    findings: list[tuple[str, str, str, str, str]] = []
    for claim in claims:
        if not isinstance(claim, dict):
            continue
        cid = str(claim.get("claim_id") or "").strip()
        verdict = verdicts.get(cid) or {}
        name = str(verdict.get("verdict") or "")
        if name not in _ACCEPTED_VERDICTS or verdict.get("traceable") is False:
            continue
        text = str(claim.get("claim") or claim.get("text") or "").strip()
        if not text:
            continue
        mem_status, prefix = _ACCEPTED_VERDICTS[name]
        findings.append((cid, text[:500], name, mem_status, prefix))
        if len(findings) >= MAX_FINDINGS:
            break

    # ---- 2) 用户显式约束 ----
    constraints = _constraint_pairs(brief or getattr(ctx, "brief", {}) or {})

    if not findings and not constraints:
        out["reason"] = "没有可复用的结论，也没有显式约束，不写记忆（避免污染）"
        return out

    def _put(key: str, value: dict, memory_type: str,
             status: str = "verified") -> bool:
        try:
            memory.put(
                db, tenant_id, _NAMESPACE, ns_id, key, value,
                memory_type=memory_type, status=status, sensitivity="internal",
                source_run_id=run_id, actor="a9.finalize")
            return True
        except ValueError as exc:
            # 同 key 不同内容：MemoryService 禁止静默覆盖，这里如实记下不重试
            out["skipped"] += 1
            out["errors"].append(f"{key}: {str(exc)[:120]}")
            return False
        except Exception as exc:
            out["skipped"] += 1
            out["errors"].append(f"{key}: {type(exc).__name__}: {str(exc)[:120]}")
            return False

    for cid, text, name, mem_status, prefix in findings:
        key = _stable_key("finding", goal_text, text, name)
        value = {"text": f"{prefix}{text}" if prefix else text,
                 "goal": goal_text, "verdict": name}
        if _put(key, value, "finding", status=mem_status):
            out["findings"] += 1
            out["written"] += 1

    for k, v in constraints:
        key = _stable_key("constraint", k, v)
        # 敏感键名（email / phone / subject_id ...）在渲染成 text 之前就脱敏，
        # 否则明文只是从 value 搬到了 "text" 字段，照样绕过 scrub。
        # 原始键值仍保留一份，由 MemoryService.put 统一 scrub 后落库。
        safe_v = str(scrub({k: v}).get(k, v))
        value = {"text": f"{k}: {safe_v}", "goal": goal_text, "constraint": {k: v}}
        if _put(key, value, "constraint"):
            out["constraints"] += 1
            out["written"] += 1

    out["ok"] = out["written"] > 0
    if not out["reason"]:
        out["reason"] = (f"回流 {out['written']} 条（finding {out['findings']} / "
                         f"constraint {out['constraints']}），跳过 {out['skipped']} 条")
    return out
