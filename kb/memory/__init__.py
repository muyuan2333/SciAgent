"""SciLoop A3 记忆服务：user / project / thread 三级命名空间 + TTL + 脱敏。

schema 与 A7 对齐（docs/contracts/api.md §7.1），A7 为 schema 签署方，
A3 只消费不发明新字段。
"""
from __future__ import annotations

from .schema import MEMORY_SCHEMA_SQL
from .store import NAMESPACES, SENSITIVITY_LEVELS, MemoryService

__all__ = [
    "MemoryService",
    "MEMORY_SCHEMA_SQL",
    "NAMESPACES",
    "SENSITIVITY_LEVELS",
]
