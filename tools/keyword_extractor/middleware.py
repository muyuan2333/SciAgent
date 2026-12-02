"""关键词提取中间件 - 集成到现有 API"""
from __future__ import annotations

import sys
sys.path.append("d:/workbuddy2/2026-11-05-23-51-36/sciagent/tools")

from keyword_extractor.api import keyword_extract

class KeywordExtractorMiddleware:
    """关键词提取 API 中间件"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("path") == "/api/v1/tools/keyword-extract":
            from asyncio import run
            from aiohttp import web
            # Simple request handling
            response = await self.handle_keyword_extract(scope, receive, send)
            await response(scope, receive, send)
            return
        return await self.app(scope, receive, send)

    async def handle_keyword_extract(self, scope, receive, send):
        from aiohttp import web
        from multidict import MultiDict
        import json

        query_params = MultiDict()
        for k, v in scope.get("query_string", b"").decode("utf-8").split("&"):
            query_params.add(k, v)

        text = query_params.get("text", "")
        method = query_params.get("method", "tfidf")
        top_n = int(query_params.get("top_n", "10"))
        language = query_params.get("language", "en")

        try:
            result = keyword_extract(
                text=text,
                method=method,
                top_n=top_n,
                language=language
            )
            response = web.json_response(
                {"status": "success", "data": result},
                content_type="application/json"
            )
        except Exception as e:
            response = web.json_response(
                {"status": "error", "message": str(e)},
                status=400,
                content_type="application/json"
            )

        return response
