# SciLoop Docker 部署指南

## 快速启动

### 开发环境
```bash
cd infra/docker
docker-compose build
docker-compose up -d
```

### 生产环境
```bash
# 设置环境变量
export POSTGRES_PASSWORD=your_password
export SCILOOP_TOKEN_SECRET=your_secret

# 构建生产镜像
docker-compose -f docker-compose.prod.yml build

# 启动生产服务
docker-compose -f docker-compose.prod.yml up -d
```

## 服务状态检查

```bash
# 查看容器状态
docker-compose ps

# 查看API日志
docker-compose logs -f api

# 查看数据库日志
docker-compose logs -f db

# 查看Redis日志
docker-compose logs -f redis
```

## 健康检查

```bash
# 健康检查端点
curl http://localhost:8000/healthz

# 预期响应
{"status": "ok", "checks": {"db": {"ok": true}, ...}}
```

## 资源管理

### 内存优化
```yaml
# docker-compose.prod.yml 中
redis:
  command: redis-server --maxmemory 256mb --maxmemory-policy allkeys-lru
```

### 日志轮转
```yaml
logging:
  driver: "json-file"
  options:
    max-size: "10m"
    max-file: "10"
```

## 数据持久化

- **PostgreSQL**: `postgres-data` 卷
- **Redis**: `redis-data` 卷

### 备份数据
```bash
# 备份数据库
docker-compose exec db pg_dump -U postgres sciloop > backup.sql

# 恢复数据库
docker-compose exec db psql -U postgres sciloop < backup.sql
```

## 常见问题

### 1. 容器无法启动
**问题**: `docker-compose up` 后容器立即退出  
**解决**: 
```bash
docker-compose logs -f api  # 查看API错误
docker-compose logs -f db   # 查看数据库错误
```

### 2. 数据库连接失败
**问题**: API 启动后不断重启  
**解决**: 
```bash
docker-compose exec db pg_isready -U postgres  # 检查DB就绪状态
```

### 3. 端口冲突
**问题**: `8000` 端口已被占用  
**解决**: 修改 `docker-compose.yml` 中的端口映射

## 监控和指标

### 访问Metrics
```bash
curl http://localhost:8000/metrics
```

### Prometheus 配置
```yaml
# prometheus.yml
scrape_configs:
  - job_name: 'sciloop'
    static_configs:
      - targets: ['localhost:8000']
```

## 高级配置

### 环境变量
| 变量 | 说明 | 默认值 |
|------|------|--------|
| `SCILOOP_ENV` | 运行环境 | `ci` |
| `SCILOOP_DB_DSN` | 数据库连接 | `postgresql://postgres:postgres@db:5432/sciloop` |
| `SCILOOP_REDIS_URL` | Redis连接 | `redis://redis:6379/0` |
| `SCILOOP_TOKEN_SECRET` | API密钥 | `dev-only-not-a-real-secret` |

### 网络配置
```yaml
networks:
  sciloop-network:
    driver: bridge
```

---

**维护**: 定期更新容器和依赖  
**支持**: 查看 `docs/API_DOCUMENTATION.md`
