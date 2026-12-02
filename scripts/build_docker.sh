#!/bin/bash
# SciLoop Docker 构建脚本
# 用于手动构建 Docker 镜像

set -euo pipefail

echo "🔨 SciLoop Docker 构建脚本"
echo "==========================="

# 检查 Docker 状态
if ! docker --version >/dev/null 2>&1; then
    echo "❌ 错误：Docker 未安装或未在 PATH 中"
    echo "请先安装 Docker Desktop for Windows"
    exit 1
fi

echo "✅ Docker 版本：$(docker --version)"

# 设置工作目录
PROJECT_DIR="D:/workbuddy2/2026-11-05-23-51-36/sciagent"
cd "$PROJECT_DIR" || exit 1

echo "📂 工作目录：$PROJECT_DIR"

# 构建开发镜像
echo "🎨 构建开发镜像..."
docker build -t sciagent:dev --no-cache .

# 构建生产镜像
echo "🏗️  构建生产镜像..."
if [ -f "infra/docker/Dockerfile.prod" ]; then
    docker build -t sciagent:prod -f infra/docker/Dockerfile.prod --no-cache .
    echo "✅ 生产镜像构建成功"
fi

# 显示镜像信息
echo ""
echo "📦 已构建的镜像:"
docker images | grep sciagent || echo "无镜像"

echo ""
echo "✅ Docker 构建完成！"
echo "🚀 现在使用 docker-compose up -d 启动服务"
