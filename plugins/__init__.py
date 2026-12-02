"""SciLoop 插件兼容与通用 API 接入（RQ-14）。

三层接入模型：L1 原生 MCP Server / L2 OpenAPI 自动适配 / L3 Webhook。
导出给 apps/api 路由层使用的公共接口（apps/api 只需消费这些符号，不反向依赖）。
"""
from .manifest.schema import REQUIRED_FIELDS, PLUGIN_SCHEMA_SQL, validate_manifest
from .manifest.model import PluginManifest
from .openapi_adapter.adapter import import_openapi, classify_risk, RISK_KEYWORDS
from .runtime.runtime import PluginRuntime, TOOL_RISK_LEVELS

__all__ = [
    "PluginManifest",
    "validate_manifest",
    "PLUGIN_SCHEMA_SQL",
    "import_openapi",
    "classify_risk",
    "PluginRuntime",
    "TOOL_RISK_LEVELS",
]
