"""SciLoop A3 领域服务：KB / 文献 / 引用 / 导出。

所有服务类构造函数接收一个满足 db 鸭子接口的对象（query/execute/scalar/
transaction/now），禁止 import apps.api。全部查询强制带 tenant_id 过滤。
"""
from __future__ import annotations

from .schema import (
    KB_SCHEMA_SQL,
    LITERATURE_SCHEMA_SQL,
    CITATION_SCHEMA_SQL,
    EXPORT_SCHEMA_SQL,
)
from .kb import KBService
from .literature import LiteratureService
from .citation import CitationService
from .export import ExportService

__all__ = [
    "KBService",
    "LiteratureService",
    "CitationService",
    "ExportService",
    "KB_SCHEMA_SQL",
    "LITERATURE_SCHEMA_SQL",
    "CITATION_SCHEMA_SQL",
    "EXPORT_SCHEMA_SQL",
]
