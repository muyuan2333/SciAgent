# SciLoop 快速启动指南

## 环境准备

### 基本依赖
- Python 3.13+
- PostgreSQL 16+（生产环境）或 SQLite（开发/测试）
- Redis 7+（生产环境）

### 本地开发快速启动

```bash
cd sciagent

# 设置 CI/开发环境
export SCILOOP_ENV=ci

# 运行数据库初始化
python -c "from apps.api.db import build_database; db=build_database(); print('DB initialized')"

# 启动 API 服务
uvicorn apps.api.app:create_app --factory --reload
```

服务将运行在 `http://localhost:8000`

## API 快速测试

### 健康检查
```bash
curl http://localhost:8000/healthz
```

### 创建运行
```bash
TOKEN=$(python -c "from apps.api.security import issue_token; print(issue_token('tenant-test', 'user', ['user']))")
curl -X POST http://localhost:8000/v1/runs \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"goal": "测试运行"}'
```

### 关键词提取 API
```bash
curl -X POST http://localhost:8000/v1/tools/keywords/extract \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "text": "Natural language processing is a subfield of artificial intelligence.",
    "method": "tfidf",
    "top_n": 5,
    "language": "en"
  }'
```

## Docker 部署

### 构建镜像
```bash
cd infra/docker
docker-compose build
```

### 启动服务
```bash
docker-compose up -d
```

### 查看日志
```bash
docker-compose logs -f api
```

## 测试套件

### 运行单元测试
```bash
cd sciagent
SCILOOP_ENV=ci python -m pytest apps/api/tests -q
```

### 端到端测试
```bash
cd sciagent
SCILOOP_ENV=ci python -m pytest apps/api/tests/test_end_to_end.py -q
```

### 端到端测试（开发环境）
```bash
cd sciagent
SCILOOP_ENV=ci python -m pytest apps/api/tests/test_end_to_end.py --tb=short
```

## 验证清单

- [x] API 服务启动成功
- [x] 健康检查通过
- [x] 能创建运行
- [x] 关键词提取 API 可用
- [x] 数据库连接正常
- [x] Redis 连接正常（生产环境）

## 常见问题

### 问题：应用无法启动
**解决**：检查 `SCILOOP_ENV` 是否已设置，且为 `dev/test/ci` 之一。

### 问题：测试失败
**解决**：确保依赖已正确安装，数据库已初始化。

### 问题：关键词提取 API 返回错误
**解决**：检查 `keybert` 或 `scikit-learn` 依赖是否安装。

## 下一步

- 查看 [API 文档](API_DOCUMENTATION.md) 获取完整 API 参考
- 查看 [部署文档](DEPLOYMENT.md) 了解生产环境配置
- 查看 [验收文档](docs/acceptance.md) 了解验收标准

---

**下一步任务**：完成全链路验收测试
