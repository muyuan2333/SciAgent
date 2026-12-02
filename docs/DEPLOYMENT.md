# SciLoop 部署文档

## 环境要求

### 生产环境
- Python 3.13+
- PostgreSQL 16+
- Redis 7+
- Docker + Docker Compose (推荐)

### 开发环境
- Python 3.13+
- SQLite (可选)
- Redis本地开发模式

## 部署选项

### 1. 快速本地开发
```bash
cd sciagent
export SCILOOP_ENV=ci
python -m uvicorn apps.api.app:create_app --factory --reload
```

### 2. Docker Compose (开发)
```bash
cd infra/docker
docker-compose build
docker-compose up -d
```

### 3. Docker Compose (生产)
```bash
cd infra/docker
# 设置安全变量
export POSTGRES_PASSWORD=your-secure-password
export SCILOOP_TOKEN_SECRET=your-production-secret

docker-compose -f docker-compose.prod.yml build
docker-compose -f docker-compose.prod.yml up -d
```

### 4. Kubernetes (未来)
```yaml
# k8s/ namespace-production.yaml
apiVersion: v1
kind: Namespace
metadata:
  name: sciloop-prod
---
# k8s/configmap.yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: sciloop-config
  namespace: sciloop-prod
data:
  SCILOOP_ENV: "prod"
  SCILOOP_DB_DSN: "postgresql://postgres:postgres@postgres:5432/sciloop"
```

## 数据库初始化

### PostgreSQL
```sql
CREATE DATABASE sciloop;
CREATE USER sciloop WITH PASSWORD 'your_password';
GRANT ALL PRIVILEGES ON DATABASE sciloop TO sciloop;
```

### 表结构初始化
```bash
python -c "from apps.api.schema import initialize_all; from apps.api.db import build_database; initialize_all(build_database())"
```

## Redis 配置

### 生产环境
```bash
# Redis 7 配置
redis-server --appendonly yes --maxmemory 256mb --maxmemory-policy allkeys-lru
```

### 开发环境
```bash
# 本地Redis
redis-server --port 6379
```

## 环境变量说明

| 变量 | 必需 | 说明 | 生产推荐 |
|------|------|------|----------|
| `SCILOOP_ENV` | ✅ | 运行环境 | `prod` |
| `SCILOOP_DB_DSN` | ✅ | 数据库连接 | `postgresql://...` |
| `SCILOOP_REDIS_URL` | ✅ | Redis连接 | `redis://...` |
| `SCILOOP_TOKEN_SECRET` | ✅ | 签名密钥 | 安全随机字符串 |
| `SCILOOP_CORS_ORIGINS` | ❌ | CORS白名单 | `http://your-domain.com` |
| `SCILOOP_PORT` | ❌ | API端口 | `8000` |

## 监控配置

### Prometheus Metrics
```yaml
# prometheus.yml
scrape_configs:
  - job_name: 'sciloop'
    static_configs:
      - targets: ['sciloop-api:8000']
    scrape_interval: 15s
```

### 健康检查
```bash
# API健康
curl -f http://localhost:8000/v1/healthz || exit 1

# 数据库健康
psql -h localhost -U postgres -d sciloop -c "SELECT 1"

# Redis健康
redis-cli -h localhost ping
```

## 备份策略

### 数据库备份
```bash
# 每日备份
0 2 * * * pg_dump -h localhost -U postgres sciloop > /backups/sciloop_$(date +\%Y\%m\%d).sql
```

### 配置文件备份
```bash
# 备份配置文件
tar -czf /backups/sciloop-$(date +\%Y\%m\%d).tar.gz \
  --include 'infra/docker/*' \
  --include 'apps/api/*' \
  --exclude 'data/*' \
  .
```

## 安全加固

### 1. 网络隔离
```bash
# 仅允许特定IP访问API
iptables -A INPUT -p tcp --dport 8000 -s 10.0.0.0/8 -j ACCEPT
iptables -A INPUT -p tcp --dport 8000 -j DROP
```

### 2. 密钥管理
```bash
# 使用本地文件系统权限
chmod 600 /path/to/secrets
```

### 3. API限流
```nginx
# Nginx限流
limit_req_zone $binary_remote_addr zone=api_limit:10m rate=100r/s;

location /v1 {
    limit_req zone=api_limit burst=200;
    proxy_pass http://localhost:8000;
}
```

## 日志管理

### 日志格式
```json
{"timestamp": "...", "level": "INFO", "agent_id": "...", "message": "..."}
```

### 日志轮转
```yaml
# docker-compose.yml
logging:
  driver: "json-file"
  options:
    max-size: "10m"
    max-file: "10"
```

## 故障排除

### API无法启动
```bash
# 1. 检查环境变量
env | grep SCILOOP

# 2. 检查数据库连接
psql -h localhost -U postgres -d sciloop -c "\dt"

# 3. 查看启动日志
docker-compose logs -f api
```

### 记忆服务异常
```bash
# 检查Redis连接
docker-compose exec redis redis-cli ping

# 重置Redis
docker-compose exec redis redis-cli flushall
```

### 测试失败
```bash
# 运行核心测试
cd sciagent && SCILOOP_ENV=ci python -m pytest apps/api/tests/test_keywords.py -q

# 运行端到端测试
cd sciagent && SCILOOP_ENV=ci python -m pytest apps/api/tests/test_end_to_end.py --tb=short
```

## 性能调优

### PostgreSQL
```sql
-- 调整连接数
ALTER SYSTEM SET max_connections = 150;

-- 调整缓存
ALTER SYSTEM SET shared_buffers = '256MB';

-- 重启数据库生效
SELECT pg_reload_conf();
```

### Redis
```bash
# 内存限制
redis-cli CONFIG SET maxmemory 256mb
redis-cli CONFIG SET maxmemory-policy allkeys-lru

# 持久化
redis-cli CONFIG SET save "900 1 300 10 60 10000"
```

---

**文档版本**: v1.0  
**最后更新**: 2026-11-07 19:18  
**维护者**: A3 · 平台后端
