#!/usr/bin/env python3
"""图表生成器 API 测试脚本"""

import json
import os
import time
from pathlib import Path
from httpx import ASGITransport, AsyncClient
import sys

# 设置环境变量
os.environ['SCILOOP_ENV'] = 'dev'
os.environ['SCILOOP_DB_DSN'] = 'sqlite:///sciloop_test.db'
os.environ['SCILOOP_REDIS_URL'] = ''

# 确保当前目录在路径中
sys.path.insert(0, str(Path(__file__).parent))

# 配置
BASE_URL = "http://127.0.0.1:8000"

async def test_plot_api():
    """测试图表生成 API"""

    # 启动应用
    from apps.api.app import create_app
    app = create_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        print("开始测试图表 API...")

        # 测试 1: 折线图
        print("\n1. 测试折线图 (PNG)")
        response = await client.post(
            "/v1/tools/plot",
            json={
                "chart_type": "line",
                "data": {
                    "x": [1, 2, 3, 4, 5],
                    "y": [2, 4, 1, 3, 5],
                    "title": "测试折线图",
                    "xlabel": "时间",
                    "ylabel": "数值",
                    "label": "数据系列",
                    "color": "blue",
                    "legend": True,
                    "grid": True
                },
                "output_format": "png"
            }
        )
        print(f"状态码: {response.status_code}")
        if response.status_code == 200:
            Path("test_line.png").write_bytes(response.content)
            print(f"折线图已保存 (大小: {len(response.content)} 字节)")
        else:
            print(f"错误: {response.text}")

        # 测试 2: 折线图 (PDF)
        print("\n2. 测试折线图 (PDF)")
        response = await client.post(
            "/v1/tools/plot",
            json={
                "chart_type": "line",
                "data": {
                    "x": [1, 2, 3, 4, 5],
                    "y": [2, 4, 1, 3, 5],
                    "title": "PDF 格式折线图",
                    "xlabel": "时间",
                    "ylabel": "数值"
                },
                "output_format": "pdf"
            }
        )
        print(f"状态码: {response.status_code}")
        if response.status_code == 200:
            Path("test_line.pdf").write_bytes(response.content)
            print(f"PDF 图表已保存 (大小: {len(response.content)} 字节)")
        else:
            print(f"错误: {response.text}")

        # 测试 3: 散点图
        print("\n3. 测试散点图 (PNG)")
        import numpy as np
        np.random.seed(42)
        x = np.random.randn(100)
        y = np.random.randn(100)

        response = await client.post(
            "/v1/tools/plot",
            json={
                "chart_type": "scatter",
                "data": {
                    "x": x.tolist(),
                    "y": y.tolist(),
                    "title": "测试散点图",
                    "xlabel": "X 值",
                    "ylabel": "Y 值",
                    "label": "数据点",
                    "color": "red",
                    "size": 30,
                    "legend": True,
                    "grid": True
                },
                "output_format": "png"
            }
        )
        print(f"状态码: {response.status_code}")
        if response.status_code == 200:
            Path("test_scatter.png").write_bytes(response.content)
            print(f"散点图已保存 (大小: {len(response.content)} 字节)")
        else:
            print(f"错误: {response.text}")

        # 测试 4: 热力图
        print("\n4. 测试热力图 (PNG)")
        matrix = np.random.rand(10, 10)

        response = await client.post(
            "/v1/tools/plot",
            json={
                "chart_type": "heatmap",
                "data": {
                    "matrix": matrix.tolist(),
                    "x_labels": [f"列{i}" for i in range(10)],
                    "y_labels": [f"行{i}" for i in range(10)],
                    "title": "测试热力图",
                    "xlabel": "列",
                    "ylabel": "行",
                    "cmap": "viridis",
                    "cbar": True,
                    "clabel": "值"
                },
                "output_format": "png"
            }
        )
        print(f"状态码: {response.status_code}")
        if response.status_code == 200:
            Path("test_heatmap.png").write_bytes(response.content)
            print(f"热力图已保存 (大小: {len(response.content)} 字节)")
        else:
            print(f"错误: {response.text}")

        print("\n所有测试完成!")

if __name__ == "__main__":
    import asyncio
    asyncio.run(test_plot_api())
