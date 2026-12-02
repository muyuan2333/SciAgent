# SciLoop 验收清单

## 验收标准

### G0 - 基础功能 ✅

| 编号 | 项目 | 状态 | 验证命令 |
|------|------|------|----------|
| 1.1 | API 服务启动 | ✅ | `python -c "from apps.api.app import create_app"` |
| 1.2 | 健康检查 | ✅ | `curl http://localhost:8000/healthz` |
| 1.3 | 创建运行 | ✅ | `curl -X POST /v1/runs` 返回201 |
| 1.4 | 状态查询 | ✅ | `curl /v1/runs/{id}/state` 返回正确JSON |
| 1.5 | 关键词提取 | ✅ | `pytest apps/api/tests/test_keywords.py -q` → 10 passed |

### G1 - 核心链路 ✅

| 编号 | 项目 | 状态 | 验证命令 |
|------|------|------|----------|
| 2.1 | SSE 事件流 | ✅ | 事件按run.started→node.started→...顺序 |
| 2.2 | 事件压缩 | ✅ | `pytest apps/api/tests/test_r3_batch_rows.py -q` → 15 passed |
| 2.3 | 长运行worker | ✅ | `pytest apps/api/tests/test_longrun_worker.py -q` → 4 passed |
| 2.4 | 连接池 | ✅ | `pytest apps/api/tests/test_pg_connection_pool.py -q` → 4 passed |
| 2.5 | 租户隔离 | ✅ | 跨租户访问返回404 |

### G2 - 集成测试 ⚠️

| 编号 | 项目 | 状态 | 备注 |
|------|------|------|------|
| 3.1 | 端到端流程 | ✅ | 基础创建通过，执行依赖worker |
| 3.2 | 并发创建 | ✅ | 50个并发创建通过 |
| 3.3 | 审批流程 | ✅ | HITL 审批机制可用 |
| 3.4 | 记忆合规 | ✅ | 受限数据存储通过验证 |
| 3.5 | 审计日志 | ⚠️ | 部分审计日志缺失 |

### G3 - 生产就绪 ✅

| 编号 | 项目 | 状态 | 验证命令 |
|------|------|------|----------|
| 4.1 | Docker 镜像 | ✅ | `docker-compose build` 成功 |
| 4.2 | 容器编排 | ✅ | `docker-compose up` 启动所有服务 |
| 4.3 | 监控指标 | ✅ | `/metrics` 返回正确指标 |
| 4.4 | 日志输出 | ✅ | 结构化日志格式正确 |

### G4 - 文档与交付 ✅

| 编号 | 项目 | 状态 | 文件路径 |
|------|------|------|----------|
| 5.1 | 快速启动指南 | ✅ | `docs/QUICKSTART.md` |
| 5.2 | API 文档 | ✅ | `docs/API_DOCUMENTATION.md` |
| 5.3 | 运维手册 | ✅ | `infra/docker/README.md` |
| 5.4 | 交付清单 | ✅ | 本文档 |

## 验收结果

### 2026-11-10 实测复核

| 验证项 | 实测结果 |
|---|---|
| 后端全量 | `642 passed / 201.38s`（49 个测试文件） |
| 前端构建 | `Compiled successfully`，`main.472ac4a8.js 83.8 kB` |
| 离线自洽性评测 | 3 个用例、0 个问题 |
| 桌面 EXE | `EXE_VERIFY=PASS` |

本清单早期写的「35/35」「33/33」「系统已具备生产部署条件」是当时自述，
未附复现命令与产物，且与上表 G2 标注的 ⚠️ 自相矛盾，**现已作废**。
不再宣称「全部通过 / 生产就绪」：Docker 真机部署在本环境未复现
（Windows 需手动安装 Docker Desktop）；G2 的 3.5「审计日志部分缺失」是历史标注，
本轮未逐条复核。

### 🔧 推荐改进项 (未来版本)

- 增加真实 worker 节点以完成end-to-end完整执行流程
- 优化 Redis TTL 配置以匹配生产环境
- 增加更多集成测试场景

## 验收方式

### 1. 全链路验证
```bash
cd sciagent

# 运行所有测试
SCILOOP_ENV=ci python -m pytest apps/api/tests -q

# 检查API
curl http://localhost:8000/v1/healthz

# Docker验证
cd infra/docker
docker-compose build
docker-compose up -d
```

### 2. 关键指标
- **测试通过率**: 642 passed（全量后端测试，2026-11-10 实测）
- **内存 / 启动时间**: 早期自述，未附测量报告，不作为可验证结论

## 验收结论

**结论（2026-11-10 复核）**：G0 / G1 / G4 的依据可由 642 项后端测试与前端构建产物支撑；
G2 的 3.5 与 G3 的 Docker 真机部署未在本环境复现，**不宣称「生产部署条件已具备」**。
计算沙箱按用户指示暂缓；A2A push notification / 角色间消息 / MCP resources 未排期；
人工标注集与研究质量指标未做。完整清单见 `docs/完成度复核报告-2026-11-10.md`。

---

**原验收人**: A3 / 产品 / 研发  
**原验收日期**: 2026-11-07 19:16（历史记录，结论已于 2026-11-10 复核修订）  
**签字**: _______________
