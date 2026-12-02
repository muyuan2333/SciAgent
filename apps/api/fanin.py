"""fan-in 语义冲突合并：多路结论**不静默择一**。

## 解决什么

`fanout.py` 原来只把各路文本按路标拼成 `joined_text`。多路结论互相矛盾时，
调用方看到的是一段「看起来很一致」的长文——矛盾被拼接动作悄悄抹平了。
本模块在 fan-in 阶段补上可解释的一致性检查：

1. 从每一路里抽出**可比较的命题**（结构化 conclusion 字段 / 「结论：」行 / 第一句回退）；
2. 按「命题键」分组，检测两类显式矛盾：**极性相反**、**显式结论的数值显著不一致**；
3. 冲突一律留痕且 `resolution=unresolved`，绝不替用户挑一个当答案。

## 为什么是启发式，而不是语义判定

不接模型、不做向量相似度。规则全部是确定性的字符串规范化，因此：

* 可复现、可单测、离线可用、零额外依赖；
* 只能发现「同一命题被明确肯定又否定」「同一指标给出差距很大的数」这类**显式矛盾**；
* 「两路说法互补但用词不同」不会被误判为冲突——那需要真正的语义模型，本模块不假装做得到。

因此对外一律称「疑似分歧」，`hint` 指向第三方证据或人工裁决。

## 事件与契约

事件类型表是冻结契约，本模块不新增类型。冲突留痕写进 `run_events` 的
`audit.recorded`（v1.1 既有类型），node 用 `a3.fanout.conflict` 前缀。
fanout 是无状态跨请求调用，所以留痕落在**可查询、可回放的事件流**里，
而不是某个生命周期仅限单次请求的进程内 Blackboard。

关联需求：RQ-06（零幻觉 / 矛盾不隐藏）。
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

#: 显式结论里数值相对差超过这个比例才算「显著不一致」
NUMERIC_REL_TOLERANCE = 0.25
#: 单路最多抽几条命题，防止一路刷屏把别路淹了
MAX_POSITIONS_PER_BRANCH = 3
#: 原始结论句太短（单字如「甲」「乙」）没有可比语义，不参与比较。
#: 注意判的是「原始句」而不是规范化后的骨架——骨架被剥掉极性标记后变短是正常的。
MIN_CLAIM_LENGTH = 2

UNRESOLVED_HINT = "未自动择一：请引入第三方证据，或发起人工裁决后再采信任一路结论"

_EXPLICIT_KEYS = ("conclusion", "verdict", "claim", "answer", "result",
                  "结论", "判定", "答案")
_EXPLICIT_LISTS = ("conclusions", "claims", "findings", "结论列表")

_LABEL_RE = re.compile(
    r"^\s*(?:\*\*|`)?\s*(结论|conclusion|verdict|claim|answer|result|判定|答案)"
    r"\s*(?:\*\*|`)?\s*[:：]\s*(.+)$",
    re.IGNORECASE,
)
_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")
# 长词在前，避免「并不」被单字「不」抢先匹配掉。只用于判极性，不用于生成键。
_NEG_RE = re.compile(
    r"(?:并没有|并不|不会|不能|不存在|不成立|不一致|没有|未能|没能|缺乏|无|未|非|否|不|别|莫|勿"
    r"|\b(?:not|no|never|none|neither|cannot|can't|isn't|doesn't|don't|didn't|won't|unable|false|failed|without)\b)",
    re.IGNORECASE,
)
# 生成命题骨架时要剥掉的是「极性标记词」——包括肯定侧。
# 中文里否定词常嵌在词内：「无效」= 无 + 效，肯定侧却是「有效」= 有 + 效。
# 只删「无」会得到「效」，与「有效」对不上；把「有 / 已 / 是 / 会 / 能」也一并剥掉，
# 两侧才落在同一个命题键上。英文同理去掉系动词与冠词等停用词。
_ZH_MARKERS = (r"并没有|并不|不会|不能|不存在|不成立|不一致|没有|未能|没能|缺乏|"
               r"无|未|非|否|不|别|莫|勿|有|已|是|会|能")
_EN_MARKERS = (r"\b(?:not|no|never|none|neither|cannot|can't|isn't|doesn't|don't|"
               r"didn't|won't|unable|false|failed|without|is|are|was|were|be|been|being|"
               r"does|do|did|can|will|would|the|a|an|to|of|in|on|for|and|that|this|it)\b")
_STRIP_RE = re.compile(f"(?:{_ZH_MARKERS}|{_EN_MARKERS})", re.IGNORECASE)
_PUNCT_RE = re.compile(r"[^\w#]", re.UNICODE)
_SENTENCE_SPLIT = re.compile(r"[。!?！？\n；;]")


@dataclass(frozen=True)
class Position:
    """一路 Agent 关于某个命题的立场。"""
    label: str
    plugin_id: str
    key: str                      # 规范化后的命题键（数字已掩码、否定词已剥离）
    text: str                     # 用于比较的结论句（给用户看的原文片段）
    polarity: int                 # +1 肯定 / -1 否定
    numbers: tuple[float, ...]
    explicit: bool                # 是否来自结构化字段或「结论：」行
    confidence: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "label": self.label, "plugin_id": self.plugin_id,
            "key": self.key, "text": self.text,
            "polarity": self.polarity, "numbers": list(self.numbers),
            "explicit": self.explicit, "confidence": self.confidence,
        }


# ---------------------------------------------------------------- 抽取
def _structured_conclusions(text: str) -> list[str]:
    """JSON 结构里挑显式结论字段；不认得的一律不当结论，避免把元数据误读成主张。"""
    if not text or text.lstrip()[:1] not in ("{", "["):
        return []
    try:
        data = json.loads(text)
    except Exception:
        return []
    out: list[str] = []
    if isinstance(data, dict):
        for k in _EXPLICIT_KEYS:
            v = data.get(k)
            if isinstance(v, str) and v.strip():
                out.append(v.strip())
        for k in _EXPLICIT_LISTS:
            v = data.get(k)
            if isinstance(v, list):
                for item in v[:MAX_POSITIONS_PER_BRANCH]:
                    if isinstance(item, str) and item.strip():
                        out.append(item.strip())
                    elif isinstance(item, dict):
                        s = str(item.get("text") or item.get("conclusion") or "").strip()
                        if s:
                            out.append(s)
    elif isinstance(data, list):
        for item in data[:MAX_POSITIONS_PER_BRANCH]:
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
    return out[:MAX_POSITIONS_PER_BRANCH]


def _labelled_conclusions(text: str) -> list[str]:
    out: list[str] = []
    for line in text.splitlines():
        m = _LABEL_RE.match(line)
        if m and m.group(2).strip():
            out.append(m.group(2).strip())
        if len(out) >= MAX_POSITIONS_PER_BRANCH:
            break
    return out


def _first_sentence(text: str) -> str:
    return _SENTENCE_SPLIT.split(text.strip(), 1)[0].strip()[:200]


def normalize(raw: str) -> tuple[str, int, tuple[float, ...]]:
    """把一句结论规范化成 (命题键, 极性, 数值)。

    数字掩码成 `#`，这样「提升 23%」和「提升 45%」落在同一命题键下，
    数值差异才能被单独检出；极性标记词（否定 + 对应肯定侧）从键里剥掉，
    极性单独记，这样「X 有效」和「X 无效」也能落在同一命题键下。
    """
    s = unicodedata.normalize("NFKC", str(raw or "")).lower()
    s = re.sub(
        r"^\s*(?:\*\*|`)?\s*(?:结论|conclusion|verdict|claim|answer|result|判定|答案)"
        r"\s*(?:\*\*|`)?\s*[:：]\s*", "", s)
    numbers = tuple(float(x) for x in _NUM_RE.findall(s))[:6]
    s = _NUM_RE.sub("#", s)
    polarity = -1 if _NEG_RE.search(s) else 1
    s = _STRIP_RE.sub("", s)
    s = _PUNCT_RE.sub("", s)
    s = re.sub(r"#+", "#", s)
    return s[:120], polarity, numbers


def extract_positions(results: list[dict]) -> list[Position]:
    """从 fanout 的各路结果里抽立场。失败路、空文本、过短命题一律跳过。"""
    positions: list[Position] = []
    for r in results or []:
        if not isinstance(r, dict) or not r.get("ok"):
            continue
        text = str(r.get("text") or "").strip()
        if not text:
            continue

        structured = _structured_conclusions(text)
        if structured:
            candidates = [(s, True) for s in structured]
        else:
            labelled = _labelled_conclusions(text)
            if labelled:
                candidates = [(s, True) for s in labelled]
            else:
                first = _first_sentence(text)
                candidates = [(first, False)] if first else []

        try:
            confidence = float(r["confidence"]) if r.get("confidence") is not None else 1.0
        except (TypeError, ValueError):
            confidence = 1.0

        for sentence, explicit in candidates:
            key, polarity, numbers = normalize(sentence)
            if len(sentence.strip()) < MIN_CLAIM_LENGTH or not key:
                continue
            positions.append(Position(
                label=str(r.get("label") or ""),
                plugin_id=str(r.get("plugin_id") or ""),
                key=key, text=sentence, polarity=polarity,
                numbers=numbers, explicit=explicit, confidence=confidence,
            ))
    return positions


# ---------------------------------------------------------------- 检测
def _numeric_spread(values: list[float]) -> tuple[float, float, bool]:
    if len(values) < 2:
        return 0.0, 0.0, False
    lo, hi = min(values), max(values)
    denom = max(abs(lo), abs(hi), 1e-9)
    return lo, hi, abs(hi - lo) / denom > NUMERIC_REL_TOLERANCE


def detect_conflicts(positions: list[Position]) -> list[dict]:
    """按命题键分组检出两类显式矛盾。同一组只报一条，极性冲突优先。"""
    groups: dict[str, list[Position]] = {}
    for p in positions:
        groups.setdefault(p.key, []).append(p)

    conflicts: list[dict] = []
    for key, group in groups.items():
        labels = {p.label for p in group}
        if len(labels) < 2:                      # 同一路自己说两遍不算多路分歧
            continue
        pols = {p.polarity for p in group}
        kind = ""
        spread = (0.0, 0.0, False)
        if pols == {-1, 1}:
            kind = "polarity"
        else:
            # 数值冲突只信「显式声明的结论」：自由文本里碰巧出现的编号/序号
            # （如 agent0:任务0）不该被当成对同一指标的两种测量结果。
            explicit = [p for p in group if p.explicit and p.numbers]
            if len({p.label for p in explicit}) >= 2:
                spread = _numeric_spread([n for p in explicit for n in p.numbers])
                if spread[2]:
                    kind = "numeric"
        if not kind:
            continue

        ordered = sorted(group, key=lambda p: (p.label, p.text))
        if kind == "polarity":
            summary = f"命题「{key}」上出现相反结论（{len(labels)} 路）"
        else:
            summary = (f"命题「{key}」上数值显著不一致"
                       f"（{spread[0]:g} ~ {spread[1]:g}）")
        digest_src = "|".join(f"{p.label}:{p.text}" for p in ordered)
        conflict_id = "fo-" + hashlib.sha256(
            f"{key}|{kind}|{digest_src}".encode("utf-8")).hexdigest()[:12]
        conflicts.append({
            "conflict_id": conflict_id,
            "claim_key": key,
            "kind": kind,
            "summary": summary,
            "positions": [p.as_dict() for p in ordered],
            "resolution": "unresolved",
            "hint": UNRESOLVED_HINT,
        })
    return conflicts


# ---------------------------------------------------------------- 汇总
def build_joined_text(results: list[dict], conflicts: list[dict]) -> str:
    """拼接各路原文；有冲突时在顶部显式标注，绝不把矛盾藏进长文里。"""
    body = "\n\n".join(
        f"## {r['label']}\n{r['text']}"
        for r in results or []
        if isinstance(r, dict) and r.get("ok") and r.get("text")
    )
    if not conflicts:
        return body
    lines = [
        f"> ⚠ 检测到 {len(conflicts)} 处疑似结论分歧（启发式判定，未自动择一）",
        ">",
    ]
    for i, c in enumerate(conflicts, 1):
        kind = "结论相反" if c["kind"] == "polarity" else "数值分歧"
        lines.append(f"> {i}. [{kind}] {c['summary']}")
        for p in c["positions"]:
            lines.append(f">    - {p['label']}（{p['plugin_id']}）：{p['text']}")
    lines.append(f"> 处置：{UNRESOLVED_HINT}")
    lines.append(">")
    return "\n".join(lines) + "\n\n" + body


def analyze(results: list[dict]) -> dict:
    """fan-in 一致性分析入口。返回的都是可直接 JSON 序列化的结构。"""
    positions = extract_positions(results)
    conflicts = detect_conflicts(positions)
    comparable = len({p.label for p in positions})
    if comparable < 2:
        status = "insufficient"
        note = f"仅 {comparable} 路给出可比结论，不足以做一致性判定"
    elif conflicts:
        status = "conflict"
        note = f"检出 {len(conflicts)} 处疑似分歧，未自动择一"
    else:
        status = "aligned"
        note = f"{comparable} 路结论未检出显式矛盾（启发式，非语义判定）"
    return {
        "positions": [p.as_dict() for p in positions],
        "conflicts": conflicts,
        "consensus": {"status": status, "comparable": comparable, "note": note},
    }


__all__ = ["analyze", "extract_positions", "detect_conflicts",
           "build_joined_text", "normalize", "Position",
           "UNRESOLVED_HINT", "NUMERIC_REL_TOLERANCE"]
