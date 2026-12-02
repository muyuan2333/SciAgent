"""多源学术检索服务（PubMed / arXiv / Crossref 融合 + 归一化）。

被两处复用：
- `routes/academic.py` 的检索接口
- `services/demo_executor.py` 的 retrieve 阶段（让 run 真的检索）

`confidence` 是**元数据完整度**启发式（有 DOI / 摘要够长 / 有年份 / 有作者），
用来决定"这条能不能被引用复核"，不是相关性打分。
"""
from __future__ import annotations

import re
from typing import Any, Callable

SUPPORTED = ("pubmed", "arxiv", "crossref")


def _table() -> dict[str, Callable[..., list[dict[str, Any]]]]:
    from connectors.academic.arxiv import ArcticXivConnector
    from connectors.academic.crossref import CrossrefConnector
    from connectors.academic.pubmed import PubMedConnector

    return {
        "pubmed": lambda q, n: PubMedConnector().search(q, max_results=n),
        "arxiv": lambda q, n: ArcticXivConnector().search(q, max_results=n),
        "crossref": lambda q, n: CrossrefConnector().search(q, rows=n),
    }


def _year_of(value: Any) -> str:
    if not value:
        return ""
    match = re.search(r"(19|20)\d{2}", str(value))
    return match.group(0) if match else ""


def normalize(source: str, item: dict[str, Any]) -> dict[str, Any]:
    title = str(item.get("title") or "").strip()
    authors = item.get("authors") or []
    if isinstance(authors, str):
        authors = [authors]
    abstract = str(item.get("abstract") or "").strip()
    doi = str(item.get("doi") or "").strip()
    year = _year_of(item.get("year") or item.get("published_date") or item.get("publication_date"))

    if source == "pubmed":
        ident = str(item.get("pubmed_id") or "")
        url = f"https://pubmed.ncbi.nlm.nih.gov/{ident}/" if ident else ""
        venue = str(item.get("journal") or "")
    elif source == "arxiv":
        ident = str(item.get("arxiv_id") or "")
        url = str(item.get("arxiv_link") or (f"https://arxiv.org/abs/{ident}" if ident else ""))
        venue = "arXiv"
    else:
        ident = doi
        url = str(item.get("url") or (f"https://doi.org/{doi}" if doi else ""))
        venue = str(item.get("container") or item.get("publisher") or "")

    score = 0.50
    if doi:
        score += 0.20
    if len(abstract) >= 120:
        score += 0.15
    if year:
        score += 0.10
    if authors:
        score += 0.05

    return {
        "source": source,
        "id": ident,
        "title": title,
        "authors": [str(a) for a in authors][:20],
        "year": year,
        "venue": venue,
        "abstract": abstract,
        "doi": doi,
        "url": url,
        "confidence": round(min(score, 0.95), 2),
        "confidence_basis": "metadata_completeness",
    }


def search_all(
    query: str,
    sources: list[str] | tuple[str, ...] = SUPPORTED,
    limit: int = 5,
) -> dict[str, Any]:
    """并发受限地逐源检索；单源失败不影响其它源。"""
    wanted = [s.lower() for s in sources]
    table = _table()
    results: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    per_source: dict[str, int] = {}

    for source in wanted:
        fn = table.get(source)
        if fn is None:
            errors[source] = f"不支持的来源 {source}"
            per_source[source] = 0
            continue
        try:
            raw = fn(query, limit) or []
            normalized = [normalize(source, item) for item in raw if item.get("title")]
            results.extend(normalized)
            per_source[source] = len(normalized)
        except Exception as exc:
            errors[source] = f"{type(exc).__name__}: {exc}"[:200]
            per_source[source] = 0

    deduped: dict[str, dict[str, Any]] = {}
    for item in results:
        key = (item["doi"] or f"{item['source']}:{item['id']}").lower()
        current = deduped.get(key)
        if current is None or item["confidence"] > current["confidence"]:
            deduped[key] = item

    # 先按检索词与标题/摘要的相关性排序，元数据完整度只作同分参考。
    terms = {term for term in re.findall(r"[a-z0-9]{3,}", query.lower())}
    def rank(item: dict[str, Any]) -> tuple[int, float]:
        title = str(item.get("title") or "").lower()
        abstract = str(item.get("abstract") or "").lower()
        relevance = 2 * sum(term in title for term in terms)
        relevance += sum(term in abstract for term in terms)
        return relevance, float(item["confidence"])

    merged = sorted(deduped.values(), key=rank, reverse=True)
    if not merged and not errors:
        errors["_all"] = "所有来源都没有命中，试试更宽的关键词"

    return {
        "query": query,
        "sources": wanted,
        "per_source": per_source,
        "count": len(merged),
        "results": merged,
        "errors": errors,
    }
