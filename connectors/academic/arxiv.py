"""arXiv 连接器 (RQ-01)

基于 arXiv API 的连接器。
"""
from __future__ import annotations

import os
import time
import urllib.parse
import urllib.request
import json
from typing import Any, Optional, List, Dict

class ArcticXivConnector:
    """arXiv 连接器

    使用 arXiv API (https://arxiv.org/help/api/user-manual)
    实现搜索、摘要获取、引用格式导出。
    """

    def __init__(self):
        self.base_url = "http://export.arxiv.org/api/query"

    def _make_request(self, url: str, params: Dict[str, Any]) -> Optional[str]:
        """
        向 arXiv API 发送请求
        """
        query_string = urllib.parse.urlencode(params)
        full_url = f"{url}?{query_string}"

        req = urllib.request.Request(full_url)
        req.add_header("User-Agent", "SciAgent/1.0")

        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                return response.read().decode("utf-8")
        except Exception as e:
            return None

    def search(
        self,
        query: str,
        max_results: int = 10,
        sort: str = "submittedDate",
        topics: Optional[List[str]] = None,
        start: int = 0
    ) -> List[Dict[str, Any]]:
        """
        搜索 arXiv 论文

        Args:
            query: 搜索查询，支持 advanced search
            max_results: 最大结果数
            sort: 排序方式 ("relevance", "lastUpdatedDate", "submittedDate")
            topics: 主题限制 (如 ['cs.CL', 'cs.AI'])
            start: 起始位置

        Returns:
            论文列表
        """
        params = {
            "search_query": query,
            "start": start,
            "max_results": max_results,
            "sortBy": sort,
            "sortOrder": "descending"
        }

        # 添加主题过滤
        if topics and len(topics) > 0:
            params["search_query"] = f"cat:{" OR cat:".join(topics)} AND {query}"

        xml_data = self._make_request(self.base_url, params)

        if xml_data is None:
            return []

        # 解析 XML 响应
        return self._parse_arxiv_response(xml_data)

    def get_pdf(self, arxiv_id: str, download_path: Optional[str] = None) -> str:
        """
        获取 PDF 链接

        Args:
            arxiv_id: arXiv 论文 ID
            download_path: 可选下载路径

        Returns:
            PDF URL
        """
        # 转化为 arXiv ID 格式
        arxiv_id = arxiv_id.strip().replace("arxiv.org/abs/", "").replace("arxiv.org/pdf/", "")
        if arxiv_id.startswith("abs/"):
            arxiv_id = arxiv_id.replace("abs/", "")

        if download_path:
            return f"https://arxiv.org/pdf/{arxiv_id}.pdf"
        else:
            return f"https://arxiv.org/pdf/{arxiv_id}.pdf"

    def get_entry(self, arxiv_id: str) -> Optional[Dict[str, Any]]:
        """
        获取单篇论文详情

        Args:
            arxiv_id: arXiv ID

        Returns:
            论文详情字典
        """
        params = {
            "search_query": f"id:{arxiv_id}",
            "max_results": 1,
        }

        xml_data = self._make_request(self.base_url, params)

        if xml_data is None:
            return None

        return self._parse_arxiv_response(xml_data)[0] if self._parse_arxiv_response(xml_data) else None

    def _parse_arxiv_response(self, xml_data: str) -> List[Dict[str, Any]]:
        """
        解析 arXiv 响应 XML
        """
        import xml.etree.ElementTree as ET
        try:
            root = ET.fromstring(xml_data)
        except ET.ParseError:
            return []

        namespace = {
            "atom": "http://www.w3.org/2005/Atom",
            "arxiv": "http://arxiv.org/schemas/atom"
        }

        entries = root.findall("atom:entry", namespace)

        results = []
        for entry in entries:
            title = entry.find("atom:title", namespace)
            published = entry.find("atom:published", namespace)
            id_node = entry.find("atom:id", namespace)
            summary = entry.find("atom:summary", namespace)

            # 提取作者
            authors = [
                author.find("atom:name", namespace).text
                for author in entry.findall("atom:author", namespace)
                if author.find("atom:name", namespace) is not None
            ]

            # 提取链接
            links = {
                "pdf": None,
                "source": None,
                "html": None
            }
            for link in entry.findall("atom:link", namespace):
                href = link.get("href", "")
                if "pdf" in href:
                    links["pdf"] = href
                elif "abs" in href:
                    links["source"] = href

            # 提取分类
            categories = [
                category.get("term", "")
                for category in entry.findall("atom:category", namespace)
            ]

            # 提取 arxiv ID
            arxiv_id = id_node.text.replace("arxiv.org/abs/", "") if id_node is not None else ""

            # 提取 comments/arxiv
            comments = entry.find("arxiv:comment", namespace)
            comments_text = comments.text if comments is not None else ""

            # 提取 arxiv 链接
            arxiv_link = id_node.text if id_node is not None else ""

            result = {
                "arxiv_id": arxiv_id,
                "title": title.text.strip() if title is not None else "",
                "abstract": summary.text.strip() if summary is not None else "",
                "authors": authors,
                "published_date": published.text if published is not None else "",
                "categories": categories,
                "comments": comments_text,
                "arxiv_link": arxiv_link,
                "pdf_link": links["pdf"],
            }

            # 移除空字段
            result = {k: v for k, v in result.items() if v}

            results.append(result)

        return results

    # ------------------------------------------------------------------
    def get_citation(self, arxiv_id: str, format: str = "bibtex") -> str:
        """导出引用格式。

        arXiv 官方不提供引用导出接口，这里用 get_entry 的元数据本地拼装。
        支持 bibtex / apa / ieee / mla；未知格式回落到 bibtex。
        """
        entry = self.get_entry(arxiv_id)
        if not entry:
            return ""

        title = (entry.get("title") or "").strip().replace("\n", " ")
        authors = entry.get("authors") or []
        year = (entry.get("published_date") or "")[:4]
        link = entry.get("arxiv_link") or f"https://arxiv.org/abs/{arxiv_id}"
        key = f"arxiv{arxiv_id.replace('/', '_')}{year}"

        fmt = (format or "bibtex").lower()

        if fmt == "bibtex":
            author_field = " and ".join(authors) if authors else "Unknown"
            return (
                f"@misc{{{key},\n"
                f"  title  = {{{title}}},\n"
                f"  author = {{{author_field}}},\n"
                f"  year   = {{{year}}},\n"
                f"  note   = {{arXiv:{arxiv_id}}},\n"
                f"  url    = {{{link}}}\n"
                f"}}"
            )

        if fmt == "apa":
            names = authors[0] if authors else "Unknown"
            if len(authors) > 1:
                names = f"{authors[0]} et al."
            return f"{names} ({year}). {title}. arXiv:{arxiv_id}. {link}"

        if fmt == "ieee":
            names = ", ".join(authors) if authors else "Unknown"
            return f'[{names}, "{title}," arXiv:{arxiv_id}, {year}. [Online]. Available: {link}'

        if fmt == "mla":
            names = authors[0] if authors else "Unknown"
            if len(authors) > 1:
                names = f"{authors[0]}, et al."
            return f'{names} "{title}." arXiv ({year}). Web. {link}'

        return self.get_citation(arxiv_id, "bibtex")

