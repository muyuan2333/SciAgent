"""引用服务：CSL 多样式渲染、模糊线索解析、渲染结果落库。

铁律：
- render 只消费结构化的 works 记录（list[dict]），绝不接受自由文本条目。
- retracted=True 的 work，渲染结果末尾追加 [撤稿] / [RETRACTED]。
- render_and_save 的 original_text 只保存原文题名；译文绝不入引用。
- resolve 无结果返回 []，不编造文献。

作者截断规则写在 STYLES[*]['authors_rule'] 里，各样式独立、可分辨。
"""
from __future__ import annotations

import re
from typing import Any, Callable

from .schema import _decode

# ---------------------------------------------------------------------------
# 样式清单（至少 8 种）
# ---------------------------------------------------------------------------
# ---- 期刊名 -> CSL 样式（并自真实 A7 `cite/csl/renderer.py` 的期刊映射表）----
# A3 写权限只覆盖 kb/service/，因此不 import A7 代码，只做纯数据映射；
# A7 有独立的 render_science / aps 版式，A3 未实现时映射到最接近的已实现样式并标记 approximate。
JOURNAL_STYLE_MAP: dict[str, str] = {
    "nature": "nature",
    "nature energy": "nature",
    "nature materials": "nature",
    "nature photonics": "nature",
    "science": "nature",                     # approximate：Science 与 Nature 版式接近
    "journal of the american chemical society": "acs",
    "acs energy letters": "acs",
    "advanced materials": "acs",
    "advanced functional materials": "acs",
    "energy & environmental science": "acs",
    "joule": "acs",
    "physical review letters": "ieee",       # approximate：APS 数字编号，最接近 IEEE
    "ieee transactions on electron devices": "ieee",
    "中国科学": "gb7714-2015",
    "化学学报": "gb7714-2015",
    "物理学报": "gb7714-2015",
}

# 与 JOURNAL_STYLE_MAP 命中率相关：未命中时退回 default，由调用方决定是否提示
APPROXIMATED_JOURNALS: frozenset[str] = frozenset({"science", "physical review letters"})


def style_for_journal(journal: str, default: str = "gb7714-2015") -> dict:
    """按期刊名选样式。返回 {style, matched, approximate}，不静默假装精确匹配。"""
    key = (journal or "").strip().lower()
    style = JOURNAL_STYLE_MAP.get(key)
    if style is None:
        return {"style": default, "matched": False, "approximate": False}
    return {"style": style, "matched": True, "approximate": key in APPROXIMATED_JOURNALS}


STYLES: dict[str, dict] = {
    "gb7714-2015": {
        "name": "GB/T 7714-2015",
        "desc": "中国国标：编号 [1]，题名后 [J]，刊名, 年, 卷(期): 页.",
        "authors_rule": "列前 3 名，超过 3 名加「等」(zh) / et al.",
    },
    "apa7": {
        "name": "APA 7th",
        "desc": "Author, A. (Year). Title. Journal, Vol(Issue), pages.",
        "authors_rule": "标准列最多 20 名；本实现简化为超过 6 名列前 6 + et al.，末位前加 &",
    },
    "ieee": {
        "name": "IEEE",
        "desc": "[1] A. Author, \"Title,\" Journal, vol. V, no. I, pp. x, Year.",
        "authors_rule": "列前 6 名，超过 6 名加 et al.；名首字母在前",
    },
    "nature": {
        "name": "Nature",
        "desc": "A. Author, B. Author. Title. Journal Vol, pages (Year).",
        "authors_rule": "列前 5 名，超过 5 名加 et al.",
    },
    "vancouver": {
        "name": "Vancouver",
        "desc": "Author AA, Author BB. Title. Journal. Year;Vol(Issue):pages.",
        "authors_rule": "列前 6 名，超过 6 名加 et al.；姓 + 名首字母（无点）",
    },
    "chicago": {
        "name": "Chicago (Notes & Bibliography)",
        "desc": "Author, First. \"Title.\" Journal Vol, no. Issue (Year): pages.",
        "authors_rule": "列前 7 名，超过 7 名加 et al.；首作者姓在前",
    },
    "acs": {
        "name": "ACS",
        "desc": "Author, A.; Author, B. Title. Journal Year, Vol, Pages.",
        "authors_rule": "全部作者列出，分号分隔",
    },
    "elsevier": {
        "name": "Elsevier (Harvard-ish)",
        "desc": "Author, A., Author, B., Title, Journal, Vol (Year) Pages.",
        "authors_rule": "列前 6 名，超过 6 名加 et al.；逗号串联",
    },
}

_RETRACT_SUFFIX_ZH = " [撤稿]"
_RETRACT_SUFFIX_EN = " [RETRACTED]"
_DOI_RE = re.compile(r"10\.\d{4,9}/[^\s,;]+", re.IGNORECASE)
# 低于此置信度的候选不返回，避免把无关线索凑成「伪命中」
MIN_CONFIDENCE = 0.2
_STOPWORDS = frozenset(
    {
        "no", "not", "the", "a", "an", "and", "or", "of", "in", "on",
        "for", "to", "is", "are", "was", "were", "with", "by", "from",
        "at", "as", "this", "that", "it", "be", "doi", "www", "http",
        "https", "com", "org", "pdf", "html",
    }
)


# ---------------------------------------------------------------------------
# 结构化记录归一化（兼容 DB 行与手工传入的标准字段，均为 dict）
# ---------------------------------------------------------------------------
def _authors_of(w: dict) -> list[str]:
    a = w.get("authors") or w.get("authors_json") or w.get("author") or []
    if isinstance(a, str):
        return [x.strip() for x in re.split(r"[;,]", a) if x.strip()]
    if isinstance(a, (list, tuple)):
        return [str(x) for x in a if str(x).strip()]
    return []


def _norm_work(w: dict) -> dict:
    return {
        "title": w.get("title") or w.get("title_text") or "",
        "authors": _authors_of(w),
        "year": w.get("year") or "",
        "venue": w.get("venue") or w.get("journal") or w.get("container_title") or "",
        "volume": w.get("volume") or "",
        "issue": w.get("issue") or "",
        "pages": w.get("pages") or w.get("page") or "",
        "doi": w.get("doi_norm") or w.get("doi") or "",
        "retracted": bool(w.get("retracted")),
    }


def _name_parts(name: str) -> tuple[str, str]:
    s = str(name).strip()
    if not s:
        return ("", "")
    if " " in s:
        parts = s.split()
        return (" ".join(parts[:-1]), parts[-1])
    # 中文名（无空格）整体作姓
    return ("", s)


def _initials(first: str) -> str:
    toks = re.findall(r"[A-Za-z\u4e00-\u9fff]+", first or "")
    return " ".join(t[0].upper() + "." for t in toks)


def _initials_plain(first: str) -> str:
    toks = re.findall(r"[A-Za-z\u4e00-\u9fff]+", first or "")
    return "".join(t[0].upper() for t in toks)


def _author_list(
    authors: list[str], fmt: Callable[[str], str], max_n: int | None, et_al: str
) -> list[str]:
    names = [fmt(a) for a in authors if str(a).strip()]
    if max_n and len(names) > max_n:
        names = names[:max_n] + [et_al]
    return names


def _vol_issue_pages(w: dict) -> str:
    s = ""
    if w["volume"]:
        s += str(w["volume"])
        if w["issue"]:
            s += "(" + str(w["issue"]) + ")"
    return s


# ---------------------------------------------------------------------------
# 各样式渲染器：fn(norm_work, index, locale) -> str
# ---------------------------------------------------------------------------
def _render_gb(w: dict, i: int, locale: str) -> str:
    et = "等" if str(locale).lower().startswith("zh") else "et al."
    names = _author_list(w["authors"], lambda a: str(a).strip(), 3, et)
    head = (", ".join(names) + ". ") if names else ""
    tail = str(w["title"]) + "[J]. " + str(w["venue"]) + ", " + str(w["year"])
    vip = _vol_issue_pages(w)
    if vip:
        tail += ", " + vip
    if w["pages"]:
        tail += ": " + str(w["pages"])
    return "[" + str(i) + "] " + head + tail + "."


def _render_apa(w: dict, i: int, locale: str) -> str:
    def fmt(a: str) -> str:
        first, last = _name_parts(a)
        ini = _initials(first)
        return (last + ", " + ini).strip() if ini else str(last)
    names = _author_list(w["authors"], fmt, 6, "et al.")
    if names and names[-1] == "et al.":
        head = ", ".join(names[:-1]) + ", et al."
    elif len(names) > 1:
        head = ", ".join(names[:-1]) + ", & " + names[-1]
    else:
        head = names[0] if names else ""
    s = head + " (" + str(w["year"]) + "). " + str(w["title"]) + ". " + str(w["venue"])
    vip = _vol_issue_pages(w)
    if vip:
        s += ", " + vip
    if w["pages"]:
        s += ", " + str(w["pages"])
    return s + "."


def _render_ieee(w: dict, i: int, locale: str) -> str:
    def fmt(a: str) -> str:
        first, last = _name_parts(a)
        ini = _initials(first)
        return (ini + " " + last).strip() if ini else str(last)
    names = _author_list(w["authors"], fmt, 6, "et al.")
    if names and names[-1] == "et al.":
        head = ", ".join(names[:-1]) + ", et al."
    elif len(names) > 1:
        head = ", ".join(names[:-1]) + ", and " + names[-1]
    else:
        head = names[0] if names else ""
    s = head + ', "' + str(w["title"]) + '," '
    s += str(w["venue"])
    if w["volume"]:
        s += ", vol. " + str(w["volume"])
    if w["issue"]:
        s += ", no. " + str(w["issue"])
    if w["pages"]:
        s += ", pp. " + str(w["pages"])
    s += ", " + str(w["year"]) + "."
    return "[" + str(i) + "] " + s


def _render_nature(w: dict, i: int, locale: str) -> str:
    def fmt(a: str) -> str:
        first, last = _name_parts(a)
        ini = _initials(first)
        return (ini + " " + last).strip() if ini else str(last)
    names = _author_list(w["authors"], fmt, 5, "et al.")
    head = ", ".join(names)
    s = head + ". " + str(w["title"]) + ". " + str(w["venue"])
    if w["volume"]:
        s += " " + str(w["volume"])
    if w["pages"]:
        s += ", " + str(w["pages"])
    s += " (" + str(w["year"]) + ")."
    return s


def _render_vancouver(w: dict, i: int, locale: str) -> str:
    def fmt(a: str) -> str:
        first, last = _name_parts(a)
        ini = _initials_plain(first)
        return (last + " " + ini).strip()
    names = _author_list(w["authors"], fmt, 6, "et al.")
    head = ", ".join(names)
    s = head + ". " + str(w["title"]) + ". " + str(w["venue"]) + ". " + str(w["year"])
    vip = _vol_issue_pages(w)
    if vip:
        s += ";" + vip
    if w["pages"]:
        s += ":" + str(w["pages"])
    return s + "."


def _render_chicago(w: dict, i: int, locale: str) -> str:
    def fmt(a: str) -> str:
        first, last = _name_parts(a)
        return (last + ", " + first).strip().rstrip(",") if first else str(last)
    names = _author_list(w["authors"], fmt, 7, "et al.")
    if names and names[-1] == "et al.":
        head = ", ".join(names[:-1]) + ", et al."
    elif len(names) > 1:
        head = ", ".join(names[:-1]) + ", and " + names[-1]
    else:
        head = names[0] if names else ""
    s = head + '. "' + str(w["title"]) + '." ' + str(w["venue"])
    if w["volume"]:
        s += " " + str(w["volume"])
    if w["issue"]:
        s += ", no. " + str(w["issue"])
    s += " (" + str(w["year"]) + ")"
    if w["pages"]:
        s += ": " + str(w["pages"])
    return s + "."


def _render_acs(w: dict, i: int, locale: str) -> str:
    def fmt(a: str) -> str:
        first, last = _name_parts(a)
        ini = _initials(first)
        return (last + ", " + ini).strip() if ini else str(last)
    names = _author_list(w["authors"], fmt, None, "et al.")
    head = "; ".join(names)
    sep = " " if head.endswith(".") else ". "
    s = head + sep + str(w["title"]) + ". " + str(w["venue"]) + " " + str(w["year"])
    if w["volume"]:
        s += ", " + str(w["volume"])
    if w["pages"]:
        s += ", " + str(w["pages"])
    return s + "."


def _render_elsevier(w: dict, i: int, locale: str) -> str:
    def fmt(a: str) -> str:
        first, last = _name_parts(a)
        ini = _initials(first)
        return (last + ", " + ini).strip() if ini else str(last)
    names = _author_list(w["authors"], fmt, 6, "et al.")
    head = ", ".join(names)
    s = head + ", " + str(w["title"]) + ", " + str(w["venue"])
    if w["volume"]:
        s += ", " + str(w["volume"])
    s += " (" + str(w["year"]) + ")"
    if w["pages"]:
        s += " " + str(w["pages"])
    return s + "."


_RENDERERS: dict[str, Callable[[dict, int, str], str]] = {
    "gb7714-2015": _render_gb,
    "apa7": _render_apa,
    "ieee": _render_ieee,
    "nature": _render_nature,
    "vancouver": _render_vancouver,
    "chicago": _render_chicago,
    "acs": _render_acs,
    "elsevier": _render_elsevier,
}


class CitationService:
    def __init__(self, db=None):
        # 构造可注入 db 作为缺省；resolve / render_and_save 仍按契约首参接收 db
        self._db = db

    def _use(self, db):
        d = db if db is not None else self._db
        if d is None:
            raise RuntimeError("db is required for this operation")
        return d

    @staticmethod
    def render(style: str, works: list[dict], locale: str = "zh-CN") -> list[str]:
        if style not in STYLES:
            raise ValueError("unknown citation style: " + str(style))
        if not isinstance(works, (list, tuple)):
            raise ValueError("works must be a list of structured records")
        fn = _RENDERERS[style]
        suffix = _RETRACT_SUFFIX_ZH if str(locale).lower().startswith("zh") else _RETRACT_SUFFIX_EN
        out: list[str] = []
        for i, w in enumerate(works, 1):
            if not isinstance(w, dict):
                raise ValueError(
                    "citation.render only consumes structured work records, not free text"
                )
            nw = _norm_work(w)
            line = fn(nw, i, locale)
            if nw["retracted"]:
                line += suffix
            out.append(line)
        return out

    @staticmethod
    def available_styles() -> list[dict]:
        return [
            {
                "id": k,
                "name": v["name"],
                "desc": v["desc"],
                "authors_rule": v["authors_rule"],
            }
            for k, v in STYLES.items()
        ]

    def resolve(self, db, tenant_id: str, clue: str) -> list[dict]:
        """模糊线索（作者+年份 / 标题片段 / DOI / arXiv ID / URL / 自然语言）
        在 works 表做大小写不敏感匹配，返回最多 5 个带可解释 confidence 的候选。
        无结果返回 []，绝不编造。"""
        db = self._use(db)
        clue = str(clue or "").strip()
        if not clue:
            return []
        low = clue.lower()
        tokens = [
            t for t in re.findall(r"[0-9a-z\u4e00-\u9fff]+", low)
            if len(t) >= 2 and t not in _STOPWORDS
        ]
        doi_hit = _DOI_RE.search(clue)
        rows = db.query("SELECT * FROM works WHERE tenant_id=?", (tenant_id,))
        out: list[dict] = []
        for r in rows:
            w = _decode(r)
            authors = w.get("authors_json") or []
            if not isinstance(authors, (list, tuple)):
                authors = [authors]
            fields = {
                "title": str(w.get("title") or ""),
                "authors": " ".join(str(a) for a in authors),
                "doi": str(w.get("doi_norm") or ""),
                "venue": str(w.get("venue") or ""),
                "url": str(w.get("canonical_url") or ""),
                "year": str(w.get("year") or ""),
            }
            hay = " ".join(fields.values()).lower()
            reasons: list[str] = []
            score = 0.0
            if doi_hit and fields["doi"]:
                a = doi_hit.group(0).lower().rstrip(".")
                b = fields["doi"].lower().rstrip(".")
                if a == b or a in hay:
                    score = 0.98
                    reasons.append("doi_exact")
            if low and low in hay:
                score += 0.45
                reasons.append("full_substring")
            hit = [t for t in tokens if t in hay]
            if tokens:
                score += 0.45 * (len(hit) / len(tokens))
                if hit:
                    reasons.append("tokens:" + ",".join(hit[:5]))
            if fields["year"] and fields["year"] in low:
                score += 0.1
                reasons.append("year")
            if score <= 0:
                continue
            if w.get("retracted"):
                score *= 0.6
                reasons.append("retracted_downweighted")
            conf = round(min(1.0, score), 3)
            if conf < MIN_CONFIDENCE:
                continue
            cand = dict(w)
            cand["confidence"] = conf
            cand["match_reasons"] = reasons
            out.append(cand)
        out.sort(key=lambda c: (-c["confidence"], c.get("id") or 0))
        return out[:5]

    def render_and_save(
        self, db, tenant_id: str, run_id: str, work_ids: list[int], style: str
    ) -> list[dict]:
        db = self._use(db)
        works: list[dict] = []
        for wid in work_ids:
            rows = db.query(
                "SELECT * FROM works WHERE id=? AND tenant_id=?", (wid, tenant_id)
            )
            if rows:
                works.append(_decode(rows[0]))
        rendered = self.render(style, works, locale="zh-CN")
        ts = db.now()
        results: list[dict] = []
        with db.transaction():
            for w, text in zip(works, rendered):
                # 原文：只取原始题名或显式 original_title；
                # title_translated / translated_title / title_zh 一律忽略，译文绝不入引用。
                original = w.get("original_title") or w.get("title") or ""
                cid = db.execute(
                    "INSERT INTO citations "
                    "(tenant_id,run_id,work_id,style,rendered,original_text,created_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (tenant_id, run_id, w.get("id"), style, text, original, ts),
                )
                results.append(
                    {
                        "id": cid,
                        "tenant_id": tenant_id,
                        "run_id": run_id,
                        "work_id": w.get("id"),
                        "style": style,
                        "rendered": text,
                        "original_text": original,
                        "retracted": bool(w.get("retracted")),
                    }
                )
        return results
