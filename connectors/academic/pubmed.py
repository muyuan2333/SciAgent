"""PubMed 连接器 (RQ-01)

基于 NCBI E-utilities API 的 PubMed 连接器。
实现搜索、摘要获取、引用格式导出。
"""
from __future__ import annotations

import os
import time
import urllib.parse
import urllib.request
import json
from typing import Any, Optional, List, Dict

class PubMedConnector:
    """PubMed 连接器

    使用 NCBI E-utilities API (https://www.ncbi.nlm.nih.gov/books/NBK25501/)
    提供以下功能：
    - 搜索文献
    - 获取文献详情
    - 获取摘要
    - 导出引用格式
    """

    def __init__(self, api_key: Optional[str] = None):
        """
        Args:
            api_key: NCBI API Key (可选，增强速率限制)
        """
        self.base_url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
        self.api_key = api_key or os.environ.get("NCBI_API_KEY")

    def _make_request(self, endpoint: str, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        向 NCBI API 发送请求

        注意 NLM 的两条硬要求（否则直接 HTTP 400）：
        - `api_key` 为空时**不能**带该参数（`api_key=` 会被判非法）；
        - esearch / esummary 需要 `retmode=json`，只给 `rettype` 不够。
        """
        query = dict(params)
        if self.api_key:
            query["api_key"] = self.api_key
        else:
            query.pop("api_key", None)
        query.setdefault("retmode", "json")
        if endpoint in ("esearch.fcgi", "esummary.fcgi"):
            query.setdefault("rettype", "json")

        url = f"{self.base_url}/{endpoint}"
        full_url = f"{url}?{urllib.parse.urlencode(query)}"

        req = urllib.request.Request(full_url)
        req.add_header("User-Agent", "SciAgent/1.0")

        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                raw = response.read().decode("utf-8", "replace")
        except Exception as e:
            return {"error": str(e)}

        # efetch 的 medline 是**纯文本**，不能一律按 JSON 解析
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {"text": raw}

    def search(
        self,
        query: str,
        max_results: int = 10,
        sort: str = "relevance",
        publication_date: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        搜索 PubMed 文献

        Args:
            query: 搜索查询字符串
            max_results: 最大返回结果数
            sort: 排序方式 ("relevance", "date", "author")
            publication_date: 发表日期过滤 (如 "2020/01/01:2023/12/31 Date - Date")

        Returns:
            [
                {
                    "pubmed_id": "12345678",
                    "title": "文献标题",
                    "authors": ["作者1", "作者2"],
                    "journal": "期刊名",
                    "publication_date": "2023-01-15",
                    "abstract": "摘要内容",
                    "doi": "10.1234/abcd",
                    "pmid": "12345678",
                },
                ...
            ]
        """
        # 搜索
        search_params = {
            "db": "pubmed",
            "term": query,
            "retmax": max_results,
            "retstart": 0,
            "sort": sort,
            "usehistory": "y"
        }

        if publication_date:
            search_params["datetype"] = "pdate"
            search_params["datadate"] = publication_date

        search_result = self._make_request("esearch.fcgi", search_params)

        if "error" in search_result:
            # 不要静默返回空列表：上层要能区分"没命中"和"接口坏了"
            raise RuntimeError(f"PubMed esearch 失败：{search_result['error']}")

        ids = search_result.get("esearchresult", {}).get("idlist", [])

        if not ids:
            return []

        # 获取摘要
        results = self.get_multiple_abstracts(ids)

        return results

    def get_abstract(self, pubmed_id: str) -> Dict[str, Any]:
        """
        获取指定文献的摘要

        Args:
            pubmed_id: PubMed ID

        Returns:
            文献详情字典
        """
        # 使用 efetch 获取详细数据
        params = {
            "db": "pubmed",
            "id": pubmed_id,
            "rettype": "medline",
            "retmode": "text"
        }

        data = self._make_request("efetch.fcgi", params)

        if "error" in data:
            return {}
        text = data.get("text")
        if not text:
            return {}
        # 解析 Medline 格式
        return self._parse_medline(text)

    def get_multiple_abstracts(self, pubmed_ids: List[str]) -> List[Dict[str, Any]]:
        """
        批量获取文献摘要

        Args:
            pubmed_ids: PubMed ID 列表

        Returns:
            文献摘要列表
        """
        results = []

        for pid in pubmed_ids:
            try:
                abstract = self.get_abstract(pid)
                if abstract:
                    results.append(abstract)
            except Exception:
                continue

        return results

    def export_citation(
        self,
        pubmed_id: str,
        format: str = "bibtex"
    ) -> str:
        """
        导出指定引用格式

        Args:
            pubmed_id: PubMed ID
            format: 引用格式 ("bibtex", "medline", "text", "endnote", "rif")

        Returns:
            引用字符串
        """
        fmt_map = {
            "bibtex": "bibtex",
            "medline": "medline",
            "text": "medline",
            "endnote": "endnote",
            "rif": "rif"
        }

        format_str = fmt_map.get(format, "bibtex")

        params = {
            "db": "pubmed",
            "id": pubmed_id,
            "rettype": format_str,
            "retmode": "text"
        }

        result = self._make_request("efetch.fcgi", params)

        if "error" in result:
            return ""

        return result.get("medlinecitation", "").strip()

    def _parse_medline(self, medline_text: str) -> Dict[str, Any]:
        """
        解析 Medline 格式的 PubMed 数据

        Args:
            medline_text: Medline 文本

        Returns:
            结构化文献字典
        """
        fields: dict[str, list[str]] = {}
        current = ""
        for line in medline_text.splitlines():
            if len(line) >= 6 and line[4:6] == "- ":
                current = line[:4].strip()
                fields.setdefault(current, []).append(line[6:].strip())
            elif line.startswith("      ") and current and fields.get(current):
                fields[current][-1] += " " + line.strip()

        doi = ""
        for value in fields.get("LID", []) + fields.get("AID", []):
            if "[doi]" in value.lower():
                doi = value.split("[", 1)[0].strip()
                break

        first = lambda key: fields.get(key, [""])[0]
        return {
            "pubmed_id": first("PMID"),
            "title": first("TI"),
            "authors": fields.get("FAU") or fields.get("AU", []),
            "journal": first("TA") or first("JT") or first("JI"),
            "publication_date": first("DP"),
            "abstract": " ".join(fields.get("AB", [])),
            "doi": doi,
        }
