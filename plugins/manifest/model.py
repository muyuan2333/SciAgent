"""插件清单数据模型（RQ-14）。

作为 :func:`plugins.manifest.schema.validate_manifest` 的规范化载体：
pydantic 负责字段类型收敛，``to_db_row()`` 产出可直接写入
``plugin_manifests`` 表的一行。仅依赖 pydantic，不 import apps.api。
"""
from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field


class PluginManifest(BaseModel):
    """插件清单模型。

    字段与 manifest 必填项一一对应，另含运行期默认值
    （``hitl_required`` / ``enabled``）。校验逻辑集中在 schema.validate_manifest，
    本模型仅做类型收敛与序列化，二者复用同一份字段定义。
    """

    id: str
    name: str
    version: str
    author: str
    entry: dict[str, Any]
    permissions: list[Any] = Field(default_factory=list)
    data_policy: dict[str, Any] = Field(default_factory=dict)
    risk_level: str = "low"
    rate_limit: dict[str, Any] = Field(default_factory=dict)
    hitl_required: bool = False
    enabled: bool = True

    def to_db_row(self, tenant_id: str = "") -> dict[str, Any]:
        """返回 ``plugin_manifests`` 表的一行。

        不含自增 ``id`` 与 ``created_at/updated_at``（由运行时用 ``db.now()`` 补齐），
        ``enabled`` 按 SQLite/PG 兼容写为 0/1 整数。
        """
        payload = self.model_dump() if hasattr(self, "model_dump") else self.dict()
        return {
            "tenant_id": tenant_id,
            "plugin_id": self.id,
            "version": self.version,
            "manifest_json": json.dumps(payload, ensure_ascii=False, sort_keys=True),
            "risk_level": self.risk_level,
            "enabled": 1 if self.enabled else 0,
        }
