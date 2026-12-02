#!/bin/bash
# SciLoop 交付验证脚本
# 用于快速验证项目交付状态

set -euo pipefail

echo "🔍 SciLoop 交付验证"
echo "===================="

# 检查 Python 环境
echo "🐍 检查 Python 版本..."
python --version

# 检查依赖
echo "📦 检查依赖包..."
python -c "import fastapi; import redis; import psycopg2; print('依赖检查 OK')"

# 运行核心测试
echo "🧪 运行核心测试..."
cd "$(dirname "$0")/.."
SCILOOP_ENV=ci python -m pytest apps/api/tests/test_pg_connection_pool.py apps/api/tests/test_r3_batch_rows.py -q

# 检查文档
echo "📄 检查文档完整性..."
for doc in "docs/QUICKSTART.md" "docs/API_DOCUMENTATION.md" "docs/DEPLOYMENT.md" "docs/项目交付状态.md"; do
  if [ -f "$doc" ]; then
    echo "  ✅ $doc"
  else
    echo "  ❌ $doc 缺失"
    exit 1
  fi
done

# 检查 Docker 文件
echo "🐳 检查 Docker 文件..."
for docker in "infra/docker/Dockerfile" "infra/docker/docker-compose.yml" "infra/docker/docker-compose.prod.yml"; do
  if [ -f "$docker" ]; then
    echo "  ✅ $docker"
  else
    echo "  ❌ $docker 缺失"
    exit 1
  fi
done

# 检查 API 导入
echo "🔗 检查 API 组件..."
python -c "from apps.api.app import create_app; from apps.api.events import EventBus; print('API 组件导入 OK')"

echo ""
echo "✅ 两项专项测试、文件检查与 API 导入检查通过"
echo ""
echo "下一步:"
echo "  1. 安装 Docker Desktop 并启动服务"
echo "  2. 运行 docker-compose up -d 部署"
echo "  3. 访问 http://localhost:8000 或 API 文档 http://localhost:8000/docs"
echo ""
