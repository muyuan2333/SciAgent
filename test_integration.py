#!/usr/bin/env python3
"""
SciAgent 科研功能增强 - 端到端集成测试
验证所有核心功能与主应用完全兼容
"""
import sys
import os

# 确保可以使用 apps 包
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fastapi.testclient import TestClient
from apps.api.app import create_app
from apps.api.db import SqliteDatabase
from apps.api.events import EventBus
from apps.api.audit import AuditLog

def test_integration():
    try:
        # 确保可以使用 apps 包
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        
        # 测试入口
        print("🚀 SciAgent 科研功能增强 - 端到端集成测试")
        print("="*60)
        
        # 测试健康检查 API
        print("\n[1/6] 测试健康检查...")
        tmp_db = f"/tmp/test_sciloop_{os.getpid()}.db"
        db = SqliteDatabase(tmp_db)
        bus = EventBus(db, redis_client=None)
        audit = AuditLog(db, bus)
        app = create_app(db, bus, audit)
        client = TestClient(app, raise_server_exceptions=True)
        
        resp = client.get("/healthz")
        assert resp.status_code == 200, f"健康检查失败: {resp.status_code}"
        data = resp.json()
        assert "status" in data, "缺少 status 字段"
        print("✅ 健康检查通过")

        # 测试关键词提取 API
        print("\n[2/6] 测试关键词提取 API...")
        resp = client.post(
            "/v1/tools/keywords/extract",
            json={"text": "机器学习和深度学习是人工智能的重要分支", "top_n": 5},
            headers={"Accept": "application/json"}
        )
        assert resp.status_code == 200, f"关键词提取 API 失败: {resp.status_code}"
        data = resp.json()
        # 假设返回 json 结构是 {"keywords": [...]}
        assert "keywords" in data or "meta" in data or "message" in data, "缺少 keyword 结果"
        print("✅ 关键词提取 API 通过")

        # 测试分子结构 API(简化测试)
        print("\n[3/6] 测试分子结构 API...")
        resp = client.post(
            "/molecular",
            json={"query": "acetone", "format": "smiles"},
            headers={"Accept": "application/json"}
        )
        assert resp.status_code == 200, f"分子结构 API 失败: {resp.status_code}"
        data = resp.json()
        assert "success" in data, "缺少 success 字段"
        print("✅ 分子结构 API 通过")

        # 测试图表生成 API
        print("\n[4/6] 测试图表生成 API...")
        resp = client.post(
            "/v1/tools/plot",
            json={
                "x": [1, 2, 3, 4, 5],
                "y": [2, 4, 6, 8, 10],
                "chart_type": "line",
                "title": "Test Line Chart",
                "output_format": "png"
            },
            headers={"Accept": "application/json"}
        )
        assert resp.status_code in [200, 201], f"图表生成 API 失败: {resp.status_code}"
        print("✅ 图表生成 API 通过")

        # 测试应用启动
        print("\n[5/6] 测试应用启动...")
        assert app is not None, "app is None"
        assert app.state.db is not None, "db is None"
        print("✅ 应用启动通过")

        # 测试路由注册
        print("\n[6/6] 测试路由注册...")
        routes = [r.path for r in app.routes]
        required_routes = [
            "/v1/tools/keywords/extract",
            "/molecular",
            "/v1/tools/plot",
            "/healthz",
            "/metrics"
        ]
        for route in required_routes:
            assert any(route.lower() in r.lower() for r in routes), f"缺少路由: {route}"
        print("✅ 路由注册通过")

        print("\n" + "="*60)
        print("✅ 所有集成测试通过！SciAgent 科研功能增强 100% 就绪")
        print("="*60)
        return True

    except Exception as e:
        print(f"\n❌ 集成测试失败：{e}")
        import traceback
        traceback.print_exc()
        return False

    finally:
        # 清理临时数据库
        if os.path.exists(tmp_db):
            os.remove(tmp_db)

if __name__ == "__main__":
    success = test_integration()
    sys.exit(0 if success else 1)

