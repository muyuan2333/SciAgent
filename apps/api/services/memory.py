"""兼容层：记忆服务唯一实现在 `kb.memory.store`（A7 记忆契约）。

保留该模块仅为兼容既有 import 路径（测试与早期调用方），
**不要**在此重新实现逻辑，避免同一契约出现两套行为。
"""
from __future__ import annotations

from kb.memory.store import (  # noqa: F401
    CONSENT_STATUSES,
    MEMORY_TYPES,
    NAMESPACES,
    SENSITIVITY_LEVELS,
    STATUSES,
    MemoryService,
    scrub,
)

__all__ = [
    "MemoryService",
    "NAMESPACES",
    "MEMORY_TYPES",
    "STATUSES",
    "SENSITIVITY_LEVELS",
    "CONSENT_STATUSES",
    "scrub",
]
