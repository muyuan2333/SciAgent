"""A3 · 记忆 `build_context` 二次过滤适配器（SciLoop）。

契约依据：``docs/contracts/memory.md``（§5.5 记忆存储契约 · **A3 侧草案，待真实 A7 会签**）。
该文件原名 retrieval.md 且曾误署「A7 已签字冻结」，现已更正并降级为草案；
真实 A7 的 `docs/contracts/retrieval.md` 是检索契约，两者互不覆盖。
A3 提供存储 / API / 脱敏 / 过滤实现，不重新定义 value_json 语义。

本模块是「合规红线 5 · 人类受试/田野数据受限库」的**最后一道闸门**：
即便 A3 的 iter_for_context 漏过 restricted=1 的条目，build_context 也必须再拦一次，
保证受限条目绝不进入上下文 / 稿件 / 导出。纯标准库；db 为鸭子类型（接口同 A3 的 db）::

    db.query(sql, params=()) -> list[dict]
    db.now() -> str  (ISO 8601 UTC 毫秒，形如 '2026-11-06T00:00:00.000Z')

占位符统一 ``?``（A3 的 Postgres 后端会自行替换为 ``%s``）。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

# 命中即视为「人类受试 / 田野数据」的键名集合（精确匹配用）。
# 判定同时支持「键名包含受试相关词根」的子串匹配（见 _CONTAMINATION_ROOTS），
# 对 value_json 内任意层级的键做小写化后判定。刻意不使用裸 'field' 词根，
# 以免误伤材料/物理领域的 magnetic_field / field_of_study 等普通字段（保守但不误杀）。
CONTAMINATION_KEYS: frozenset[str] = frozenset({
    # 受试者标识
    "subject", "subject_id", "subject_ids", "subjects", "human_subject",
    "human_subjects", "participant", "participant_id", "participants",
    "patient", "patient_id", "patients", "respondent", "respondents",
    "interviewee", "interviewees",
    # 访谈
    "interview", "interviews", "interview_transcript", "interview_note",
    "interview_notes", "interview_audio", "interview_recording",
    # 田野
    "field_data", "field_notes", "field_note", "field_survey",
    "fieldwork", "field_work", "field_observation", "field_record",
    "field_site", "field_sample",
    # 知情同意
    "consent", "consent_status", "consent_form", "informed_consent",
    "consented", "consent_given", "consent_withdrawn",
    # 伦理
    "ethics", "ethics_approval", "ethics_approval_id", "ethics_review",
    "ethics_board", "ethics_committee", "irb", "irb_approval", "irb_id",
})

# 词根：键名包含任一片段即命中（覆盖 interview_transcript / subject_age / ethics_review 等派生键）。
_CONTAMINATION_ROOTS: tuple[str, ...] = (
    "subject", "participant", "patient", "respondent",
    "interview", "interviewee", "consent", "ethic",
    "human_subject", "irb",
    "field_data", "field_note", "field_survey", "field_work", "fieldwork",
    "field_observ", "field_record", "field_site",
)

_AUDIT_ACTION = "memory.restricted_blocked"
_SUPPRESSED_STATUS = ("superseded", "rejected")
_MISSING_CONSENT = ("partial", "missing")


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _db_now(db: Any) -> str:
    """取 db.now()（同 A3 接口）；鸭子类型缺该方法时退回本机 UTC，便于内存 sqlite 自测。"""
    now = getattr(db, "now", None)
    return str(now()) if callable(now) else _utcnow_iso()


def _in_clause(values: Iterable[Any]) -> tuple[str, list[str]]:
    vals = [str(v) for v in values]
    return ",".join("?" for _ in vals), vals


def iter_candidates(
    db: Any,
    tenant_id: str,
    namespaces: Iterable[str],
    ns_ids: Iterable[str],
    memory_types: Iterable[str] | None = None,
    limit: int = 200,
) -> list[dict]:
    """检索 `memory_items` 中的候选记忆（第一道过滤）。

    只取：``restricted=0`` AND ``(expires_at IS NULL OR expires_at > now)``
    AND ``status NOT IN ('superseded','rejected')``，并叠加 tenant / namespace /
    ns_id / 可选 memory_type 过滤。返回 list[dict]，可直接交给 ``filter_for_context``
    做二次过滤。空 namespaces / ns_ids 返回 []，不生成非法 ``IN ()``。
    """
    ns_list = list(namespaces or [])
    id_list = list(ns_ids or [])
    if not ns_list or not id_list:
        return []

    ns_ph, ns_params = _in_clause(ns_list)
    id_ph, id_params = _in_clause(id_list)

    where = [
        "tenant_id = ?",
        "COALESCE(restricted, 0) = 0",
        "(expires_at IS NULL OR expires_at > ?)",
        "COALESCE(status, '') NOT IN (?, ?)",
        f"namespace IN ({ns_ph})",
        f"ns_id IN ({id_ph})",
    ]
    params: list[Any] = [tenant_id, _db_now(db), *_SUPPRESSED_STATUS,
                         *ns_params, *id_params]

    mt_list = list(memory_types or [])
    if mt_list:
        mt_ph, mt_params = _in_clause(mt_list)
        where.append(f"memory_type IN ({mt_ph})")
        params.extend(mt_params)

    sql = ("SELECT * FROM memory_items WHERE " + " AND ".join(where)
           + " ORDER BY updated_at DESC LIMIT ?")
    params.append(int(limit))
    return list(db.query(sql, tuple(params)))


def _as_value_obj(value_json: Any) -> Any:
    """把 value_json 还原成对象：已是 dict/list 直接用；str 则 json.loads；非法返回 None。"""
    if isinstance(value_json, (dict, list)):
        return value_json
    if isinstance(value_json, str):
        try:
            return json.loads(value_json)
        except (ValueError, TypeError):
            return None
    return None


def _iter_keys(obj: Any) -> Iterable[str]:
    """递归产出 value_json 内任意层级的所有键（小写）。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k).lower()
            yield from _iter_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _iter_keys(v)


def _key_hits(k: str) -> bool:
    if k in CONTAMINATION_KEYS:
        return True
    return any(root in k for root in _CONTAMINATION_ROOTS)


def _value_hits_contamination(value_json: Any) -> bool:
    obj = _as_value_obj(value_json)
    if obj is None:
        return False
    return any(_key_hits(k) for k in _iter_keys(obj))


def _truthy(v: Any) -> bool:
    if v is None:
        return False
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "y")
    return bool(v)


def _is_restricted(item: dict) -> tuple[bool, str]:
    """判定一条记忆是否受限。两道：先看 DB 标记，再重算合规红线规则。

    第二道是「即便 A3 漏标 / 漏过滤也拦住」的关键：不盲信 restricted 列，
    按 memory.md §5.1/§5.2 重新判定 consent_status / 批件 / value 污染键。
    """
    if _truthy(item.get("restricted")):
        return True, "restricted_flag"

    consent = str(item.get("consent_status") or "not_required").strip().lower()
    ethics = str(item.get("ethics_approval_id") or "").strip()
    human = (consent != "not_required") or _value_hits_contamination(item.get("value_json"))
    if human and (not ethics or consent in _MISSING_CONSENT):
        return True, "redline5_policy"
    return False, ""


def _audit_detail(item: dict, reason: str) -> dict:
    # 审计 detail 刻意不含 value_json 原文，避免受试数据在审计日志里二次泄露。
    return {
        "namespace": item.get("namespace"),
        "ns_id": item.get("ns_id"),
        "key": item.get("key"),
        "memory_type": item.get("memory_type"),
        "status": item.get("status"),
        "content_hash": item.get("content_hash"),
        "source_run_id": item.get("source_run_id"),
        "consent_status": item.get("consent_status"),
        "ethics_approval_id": item.get("ethics_approval_id"),
        "restricted": item.get("restricted"),
        "reason": reason,
    }


def filter_for_context(
    items: list[dict],
    audit: Callable[..., Any] | None = None,
) -> list[dict]:
    """`build_context` 二次过滤：即便 A3 漏过，也拦掉受限条目。

    命中受限时调用 ``audit(tenant_id, "memory.restricted_blocked", detail)``；
    返回可安全注入上下文的条目。不改变过期 / status 过滤（那是 iter_candidates 的职责）。
    """
    safe: list[dict] = []
    for item in items or []:
        restricted, reason = _is_restricted(item)
        if restricted:
            if audit is not None:
                audit(item.get("tenant_id"), _AUDIT_ACTION, _audit_detail(item, reason))
            continue
        safe.append(item)
    return safe


def assert_not_restricted(item: dict) -> None:
    """导出 / 写作链路的显式断言：受限条目抛 PermissionError，绝不静默放行。"""
    restricted, reason = _is_restricted(item)
    if restricted:
        raise PermissionError(
            "合规红线 5：受限记忆条目禁止注入上下文/稿件/导出 "
            f"(namespace={item.get('namespace')}, ns_id={item.get('ns_id')}, "
            f"key={item.get('key')}, reason={reason})"
        )


def normalize_hash(value_json_str: Any) -> str:
    """规范化 JSON 后 sha256（sort_keys + 紧凑分隔），契约 §4.1 的 A7 参考实现。

    等价 JSON（键顺序 / 空白不同）产出同一 hash；A3 写入与查重必须用同一算法。
    """
    obj = _as_value_obj(value_json_str)
    if obj is None:
        raise ValueError("value_json_str 必须是 JSON 对象/数组或其字符串形式")
    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


__all__ = [
    "CONTAMINATION_KEYS",
    "iter_candidates",
    "filter_for_context",
    "assert_not_restricted",
    "normalize_hash",
]
