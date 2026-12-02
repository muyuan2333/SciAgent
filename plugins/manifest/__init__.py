"""插件清单子包：模型 + 校验 + 建表语句。"""
from .model import PluginManifest
from .schema import (
    REQUIRED_FIELDS,
    PLUGIN_SCHEMA_SQL,
    FORBIDDEN_DOMAIN_MARKERS,
    validate_manifest,
    extract_network_domains,
)

__all__ = [
    "PluginManifest", "REQUIRED_FIELDS", "PLUGIN_SCHEMA_SQL",
    "FORBIDDEN_DOMAIN_MARKERS", "validate_manifest", "extract_network_domains",
]
