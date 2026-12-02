"""Crossref 连接器 (RQ-01)

基于 Crossref 公开 REST API（https://api.crossref.org）的 DOI 元数据连接器。
提供检索、条目详情、引用格式导出；仅在用户发起请求时访问，不做后台抓取。

合规说明：Crossref 为开放元数据服务，接口无需密钥即可低频调用；
如需更高配额请在请求头带上 `mailto`（设置 `CROSSREF_MAILTO` 环境变量）。
"""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from typing import Any, Optional, List, Dict


class CrossrefConnector:
    """Crossref 连接器：DOI 元数据检索与引用导出。"""

    def __init__(self, mailto: Optional[str] = None):
        self.base_url = "https://api.crossref.org"
        self.mailto = mailto or os.environ.get("CROSSREF_MAILTO")

    # ------------------------------------------------------------------
    def _get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        params = dict(params or {})
        if self.mailto:
            params["mailto"] = self.mailto
        query = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
        url = f"{self.base_url}{path}" + (f"?{query}" if query else "")

        req = urllib.request.Request(url)
        req.add_header("User-Agent", "SciAgent/1.0 (mailto:%s)" % (self.mailto or "unknown"))
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            return None

    # ------------------------------------------------------------------
    @staticmethod
    def _refine(item: Dict[str, Any]) -> Dict[str, Any]:
        """把 Crossref 原始 item 归一化成与 PubMed/arXiv 对齐的字段集。"""
        title = (item.get("title") or [""])[0].strip()
        authors: List[str] = []
        for a in item.get("author") or []:
            name = " ".join(p for p in [a.get("given"), a.get("family")] if p).strip()
            if name:
                authors.append(name)

        issued = item.get("issued", {}).get("date-parts") or [[None]]
        parts = issued[0] if issued and issued[0] else []
        year = str(parts[0]) if parts and parts[0] else ""
        published = "-".join(str(p) for p in parts if p) if parts else ""

        return {
            "doi": item.get("DOI", ""),
            "title": title,
            "abstract": (item.get("abstract") or "").strip(),
            "authors": authors,
            "published_date": published,
            "year": year,
            "container": (item.get("container-title") or [""])[0],
            "publisher": item.get("publisher", ""),
            "type": item.get("type", ""),
            "url": item.get("URL", f"https://doi.org/{item.get('DOI', '')}"),
            "citations": item.get("is-referenced-by-count", 0),
        }

    # ------------------------------------------------------------------
    def search(
        self,
        query: str,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        rows: int = 10,
    ) -> List[Dict[str, Any]]:
        """按关键词检索；from_date/to_date 形如 YYYY-MM-DD。"""
        params: Dict[str, Any] = {"query": query, "rows": rows}
        flt: List[str] = []
        if from_date:
            flt.append(f"from-pub-date:{from_date}")
        if to_date:
            flt.append(f"until-pub-date:{to_date}")
        if flt:
            params["filter"] = ",".join(flt)

        payload = self._get("/works", params)
        if not payload:
            return []
        items = (payload.get("message") or {}).get("items") or []
        return [self._refine(i) for i in items]

    def get_entry(self, doi: str) -> Optional[Dict[str, Any]]:
        """按 DOI 取单条元数据。"""
        if not doi:
            return None
        payload = self._get(f"/works/{urllib.parse.quote(doi)}")
        if not payload or "message" not in payload:
            return None
        return self._refine(payload["message"])

    # ------------------------------------------------------------------
    def get_citation(self, doi: str, format: str = "bibtex") -> str:
        """导出引用格式；未知格式回落 bibtex。"""
        entry = self.get_entry(doi)
        if not entry:
            return ""

        title = (entry.get("title") or "").replace("\n", " ")
        authors = entry.get("authors") or []
        year = entry.get("year") or ""
        container = entry.get("container") or ""
        url = entry.get("url") or f"https://doi.org/{doi}"
        key = "crossref" + "".join(ch for ch in doi if ch.isalnum())[:16]

        fmt = (format or "bibtex").lower()
        if fmt == "bibtex":
            author_field = " and ".join(authors) if authors else "Unknown"
            fields = [
                f"  title     = {{{title}}}",
                f"  author    = {{{author_field}}}",
                f"  year      = {{{year}}}",
            ]
            if container:
                fields.append(f"  journal   = {{{container}}}")
            fields.append(f"  doi       = {{{doi}}}")
            fields.append(f"  url       = {{{url}}}")
            return "@article{%s,\n%s\n}" % (key, ",\n".join(fields))

        if fmt == "apa":
            names = authors[0] if authors else "Unknown"
            if len(authors) > 1:
                names = f"{authors[0]} et al."
            return f"{names} ({year}). {title}. {container}. https://doi.org/{doi}"

        if fmt == "ieee":
            names = ", ".join(authors) if authors else "Unknown"
            return f'[{names}, "{title}," {container}, {year}. doi: {doi}.'

        if fmt == "mla":
            names = authors[0] if authors else "Unknown"
            if len(authors) > 1:
                names = f"{authors[0]}, et al."
            return f'{names} "{title}." {container} ({year}). https://doi.org/{doi}'

        return self.get_citation(doi, "bibtex")
