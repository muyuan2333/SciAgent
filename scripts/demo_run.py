#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
SciLoop 演示脚本

演示完整的使用流程：创建运行、查看状态、关键词提取、事件监听
"""

import os
import sys
import time
import json
from datetime import datetime

# 添加项目路径
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from apps.api.app import create_app
from apps.api.db import SqliteDatabase
from apps.api.events import EventBus
from apps.api.audit import AuditLog
from apps.api.schema import initialize_all
from apps.api.security import issue_token
from fastapi.testclient import TestClient

# 初始化环境
os.environ['SCILOOP_ENV'] = 'ci'

print("🚀 SciLoop 演示系统启动")
print("=" * 60)

# 1. 创建临时数据库
import tempfile
tmp = tempfile.mkdtemp()
db = SqliteDatabase(os.path.join(tmp, 'demo.db'))
initialize_all(db)
bus = EventBus(db)
audit = AuditLog(db, bus=bus)
app = create_app(db, bus, audit)
client = TestClient(app)

# 2. 生成认证令牌
TOKEN = issue_token("demo-tenant", "demo-user", ["user", "operator"])
HEADER = {"Authorization": f"Bearer {TOKEN}"}

print("🔑 认证令牌已生成")

# 3. 创建运行
print("\n📋 步骤 1: 创建运行")
print("-" * 40)
create_response = client.post(
    "/v1/runs",
    json={"goal": "分析自然语言处理技术文档"},
    headers=HEADER
)
print(f"状态码: {create_response.status_code}")
if create_response.status_code == 201:
    run_data = create_response.json()
    run_id = run_data["run_id"]
    print(f"运行 ID: {run_id}")
    print(f"创建时间: {run_data['created_at']}")
    print(f"状态: {run_data['status']}")
else:
    print(f"创建失败: {create_response.text}")
    sys.exit(1)

# 4. 查询运行状态
print("\n📊 步骤 2: 查询运行状态")
print("-" * 40)
time.sleep(1)
state_response = client.get(f"/v1/runs/{run_id}/state", headers=HEADER)
print(f"状态码: {state_response.status_code}")
if state_response.status_code == 200:
    state = state_response.json()
    print(f"阶段: {state.get('stage')}")
    print(f"目标: {state['state']['goal']}")
    print(f"迭代次数: {state['state']['iteration']}")
else:
    print(f"查询失败: {state_response.text}")

# 5. 关键词提取演示
print("\n🔍 步骤 3: 关键词提取演示")
print("-" * 40)
keywords_response = client.post(
    "/v1/tools/keywords/extract",
    json={
        "text": "本论文研究了深度学习在自然语言处理领域的应用，包括词嵌入、循环神经网络和 Transformer 模型。",
        "method": "tfidf",
        "top_n": 5,
        "language": "zh"
    },
    headers=HEADER
)
print(f"状态码: {keywords_response.status_code}")
if keywords_response.status_code == 200:
    keywords = keywords_response.json()
    print(f"状态: {keywords['status']}")
    print("提取的关键词（Top 5）:")
    for i, kw in enumerate(keywords.get('data', [])[:5], 1):
        print(f"  {i}. {kw['keyword']} (置信度: {kw['score']:.4f})")
else:
    print(f"提取失败: {keywords_response.text}")

# 6. 中文关键词提取
print("\n🇨🇳 步骤 4: 中文文本关键词提取")
print("-" * 40)
zh_keywords_response = client.post(
    "/v1/tools/keywords/extract",
    json={
        "text": "人工智能、机器学习和深度学习是现代计算机科学的三大分支技术。",
        "method": "tfidf",
        "top_n": 3,
        "language": "zh"
    },
    headers=HEADER
)
print(f"状态码: {zh_keywords_response.status_code}")
if zh_keywords_response.status_code == 200:
    zh_keywords = zh_keywords_response.json()
    print(f"状态: {zh_keywords['status']}")
    print("提取的关键词（Top 3）:")
    for i, kw in enumerate(zh_keywords.get('data', [])[:3], 1):
        print(f"  {i}. {kw['keyword']} (分数: {kw['score']:.4f})")
else:
    print(f"提取失败: {zh_keywords_response.text}")

# 7. 英文关键词提取
print("\n🇺🇸 步骤 5: 英文文本关键词提取")
print("-" * 40)
en_keywords_response = client.post(
    "/v1/tools/keywords/extract",
    json={
        "text": "Convolutional neural networks have revolutionized computer vision and natural language understanding. Recent advances in transformer architectures have demonstrated remarkable performance across multiple benchmarks.",
        "method": "tfidf",
        "top_n": 5,
        "language": "en"
    },
    headers=HEADER
)
print(f"状态码: {en_keywords_response.status_code}")
if en_keywords_response.status_code == 200:
    en_keywords = en_keywords_response.json()
    print(f"状态: {en_keywords['status']}")
    print("Extracted Keywords (Top 5):")
    for i, kw in enumerate(en_keywords.get('data', [])[:5], 1):
        print(f"  {i}. {kw['keyword']} (score: {kw['score']:.4f})")
else:
    print(f"提取失败: {en_keywords_response.text}")

# 8. 健康检查
print("\n💚 步骤 6: 系统健康检查")
print("-" * 40)
health_response = client.get("/healthz", headers=HEADER)
print(f"状态码: {health_response.status_code}")
if health_response.status_code == 200:
    health = health_response.json()
    print(f"整体状态: {health['status']}")
    for check_name, check_info in health.get('checks', {}).items():
        if isinstance(check_info, dict):
            status = "✅" if check_info.get('ok') else "❌"
            print(f"  {status} {check_name}: {check_info}")
else:
    print(f"健康检查失败: {health_response.text}")

# 9. 获取运行事件
print("\n📡 步骤 7: 获取运行事件流")
print("-" * 40)
events_response = client.get(f"/v1/runs/{run_id}/events?last_event_id=0", headers=HEADER)
print(f"状态码: {events_response.status_code}")
if events_response.status_code == 200:
    events = []
    lines = events_response.text.strip().split("\n\n")
    for line in lines:
        if not line:
            continue
        parts = line.split("\n")
        if len(parts) >= 3:
            event_id = int(parts[0].split(":")[1])
            event_type = parts[1].split(":")[1]
            data = json.loads(parts[2].split(":", 1)[1])
            events.append({
                "event_id": event_id,
                "type": event_type,
                "payload": data.get("payload", {})
            })
    print(f"总共 {len(events)} 个事件:")
    for i, event in enumerate(events, 1):
        payload_summary = str(event['payload'].get('run_id', 'N/A'))[:30]
        print(f"  {i}. {event['type']} (event_id={event['event_id']}, run_id={payload_summary})")
else:
    print(f"获取事件失败: {events_response.text}")

# 10. 演示结束
print("\n" + "=" * 60)
print("✅ 演示完成！系统功能正常")
print(f"📅 演示时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
print(f"🔖 运行 ID: {run_id}")
print("=" * 60)
