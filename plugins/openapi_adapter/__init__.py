"""OpenAPI/Swagger 自动适配子包。"""
from .adapter import import_openapi, classify_risk, RISK_KEYWORDS

__all__ = ["import_openapi", "classify_risk", "RISK_KEYWORDS"]
