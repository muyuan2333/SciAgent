# SciLoop API 文档

## 基础信息

- **API 版本**: 1.1
- **Base URL**: `http://localhost:8000`
- **认证方式**: Bearer Token
- **内容格式**: JSON

## 环境设置

```bash
export SCILOOP_ENV=ci        # 本地开发/测试环境
export SCILOOP_DB_DSN=...    # 生产环境 PostgreSQL DSN
export SCILOOP_REDIS_URL=... # 生产环境 Redis 连接
```

## 认证

### 获取 Token
```python
from apps.api.security import issue_token

token = issue_token("tenant_id", "user_id", ["user", "operator"])
```

### 请求头
```
Authorization: Bearer {token}
```

## 核心 API 端点

### 1. 运行管理

#### 创建运行
```http
POST /v1/runs
Content-Type: application/json
Authorization: Bearer {token}

{
  "goal": "分析文本数据",
  "brief": {"focus": "keybert"},
  "constraints": {"max_iterations": 10}
}
```

**成功响应** (201):
```json
{
  "run_id": "run_xxx",
  "status": "queued",
  "created_at": "2026-11-07T12:00:00Z",
  "idempotent": false
}
```

#### 获取运行状态
```http
GET /v1/runs/{run_id}/state
Authorization: Bearer {token}
```

**响应**:
```json
{
  "run_id": "run_xxx",
  "stage": "intake",
  "gates_passed": {},
  "state": {
    "brief": {},
    "citations": [],
    "constraints": {},
    "errors": [],
    "evidence": [],
    "gates_passed": {},
    "goal": "分析文本数据",
    "iteration": 0,
    "kb_ids": [],
    "results": [],
    "run_id": "run_xxx",
    "stage": "intake"
  },
  "hitl_rejections": []
}
```

#### 获取 SSE 事件流
```http
GET /v1/runs/{run_id}/events?last_event_id=0
Authorization: Bearer {token}
```

**事件格式**:
```
event_id: 1
type: run.started
payload: {"run_id": "run_xxx", "ts": "2026-11-07T12:00:00Z"}

```

#### 审批运行
```http
POST /v1/runs/{run_id}/approve
Content-Type: application/json
Authorization: Bearer {token}

{
  "decision": "approve",
  "request_id": "req_001",
  "reason": "通过审批"
}
```

#### 取消运行（协作式）
```http
POST /v1/runs/{run_id}/cancel
Content-Type: application/json
Authorization: Bearer {token}

{
  "reason": "预算太高，先停"
}
```

响应：`{"run_id":"...","status":"cancelled","cancelled":true,"already_terminal":false,
"previous_status":"running","note":"已请求取消，执行器将在下一个节点边界停止"}`。

说明：**不是抢占式 kill**——DB 状态置 `cancelled` 后，A9/Demo 执行器在
节点（阶段）边界自查才停止后续任务；HITL 等待循环也会被立即唤醒。
已在终态（completed/failed/cancelled/rejected/blocked）时调用是幂等的：
返回当前状态、不覆盖、不发第二帧 `run.finished`。终态帧复用冻结事件类型
`run.finished`（`status=cancelled`），SSE 会立即收尾。A2A `tasks/cancel`
写同一个标志，因此同样会真正让 DAG 停下。

#### 列出运行
```http
GET /v1/runs?workspace_id={ws}&limit=50
Authorization: Bearer {token}
```

响应：`{"items":[{"run_id","goal","status","stage","created_at","updated_at","workspace_id"}],"total":n}`

`workspace_id` **不传 = 不过滤**（升级前的调用方语义不变）；传空串 = 只看默认空间。
列表数据源是服务端 `runs` 表，前端刷新后不必依赖本地缓存恢复。

### 2. 关键词提取工具

#### 提取关键词
```http
POST /v1/tools/keywords/extract
Content-Type: application/json
Authorization: Bearer {token}

{
  "text": "自然语言处理是人工智能的一个分支",
  "method": "tfidf",
  "top_n": 5,
  "language": "zh"
}
```

**成功响应** (200):
```json
{
  "status": "success",
  "data": [
    {"keyword": "人工智能", "score": 0.95},
    {"keyword": "自然语言处理", "score": 0.87}
  ]
}
```

#### 查询关键词提取服务状态
```http
GET /v1/tools/keywords/status
Authorization: Bearer {token}
```

返回（状态为**真探测**结果，不是写死的 healthy）：

```json
{
  "status": "healthy",
  "version": "1.0.0",
  "methods": {"tfidf": true, "keybert": false},
  "detail": {
    "keybert": "未安装 keybert 依赖"
  },
  "probe": "tfidf=真实最小提取；keybert=仅依赖检查，不加载模型"
}
```

- `tfidf` 会真实跑一次最小提取；依赖缺失或返回异常时 `status` 为 `unavailable`，
  `detail.tfidf` 给出原因。
- `keybert` 只检查依赖是否安装，**不加载模型**（避免健康检查触发下载 / 外网），
  因此 `methods.keybert=true` 不代表推理已验证。
- `status` 以核心方法 `tfidf` 是否可用为准；`keybert` 是可选增强。

### 3. 任务管理

#### 创建任务
```http
POST /v1/tasks
Content-Type: application/json
Authorization: Bearer {token}

{
  "type": "compute",
  "run_id": "run_xxx",
  "params": {"text": "示例文本"}
}
```

#### 领取任务
```http
POST /v1/tasks/claim
Content-Type: application/json
Authorization: Bearer {token}

{
  "worker_id": "worker-001"
}
```

### 4. 健康检查

#### 系统健康状态
```http
GET /healthz
Authorization: Bearer {token}
```

**响应**:
```json
{
  "status": "ok",
  "checks": {
    "db": {"ok": true, "backend": "sqlite"},
    "event_bus": {"ok": true, "backend": "db"},
    "publish_failures": 0,
    "version": "1.1"
  }
}
```

#### 系统指标
```http
GET /metrics
```

### 5. 记忆服务

#### 添加记忆
```http
POST /v1/memory/add
Content-Type: application/json
Authorization: Bearer {token}

{
  "key": "research_notes",
  "value": "LTP-2024-001",
  "tenant_id": "tenant_id",
  "access": ["admin"]
}
```

## A2A 协议端点（非 `/v1` 命名空间）

A2A 是 **Agent 间协议**，报文是 JSON-RPC 2.0，不是平台的 REST 信封，
因此错误体也按 JSON-RPC 返回（`{"jsonrpc","id","error":{code,message}}`）。

| 端点 | 认证 | 说明 |
|------|------|------|
| `GET /.well-known/agent-card.json` | 无 | AgentCard 发现；公开可读是协议前提 |
| `POST /a2a` | Bearer | JSON-RPC；`message/send`、`tasks/get`、`tasks/cancel` |
| `POST /a2a`（`message/stream` / `tasks/resubscribe`） | Bearer | 同一端点，响应退化为 `text/event-stream` |
| `GET /a2a/health` | 无 | 协议层探针（协议版本 / 任务数 / 是否支持流式） |

项目级接入（把外部 Agent 注册成本平台插件）：

| 端点 | 认证 | 说明 |
|------|------|------|
| `POST /v1/plugins/a2a/probe` | Bearer | 拉远端 AgentCard，列出 skills |
| `POST /v1/plugins/a2a/connect` | admin | 探测 + 一步注册成 `type: a2a` 插件 |

完整说明见 [a2a.md](a2a.md)。

## MCP 资源与提示词（可选能力）

MCP server 除 `tools` 外还能声明 `resources`（现成的文档/数据集）与 `prompts`（模板）。
两组都按「声明了才问」处理：没声明时返回 `supported=false`，不算故障。

| 端点 | 认证 | 说明 |
|------|------|------|
| `GET /v1/plugins/{plugin_id}/mcp/resources` | Bearer | 资源清单；`supported=false` 表示该 server 未声明 resources |
| `POST /v1/plugins/{plugin_id}/mcp/resources/read` | **admin** | `{uri}` → `{text}`；资源不受 `entry.tools` 白名单约束，故收紧到管理员 |
| `GET /v1/plugins/{plugin_id}/mcp/prompts` | Bearer | 提示词清单（含参数 schema） |
| `POST /v1/plugins/{plugin_id}/mcp/prompts/get` | Bearer | `{name, arguments}` → 渲染后的文本 |

失败形状统一：`{"ok": false, "error": "MCP_FAILED", "message": "<原因>"}`，不抛堆栈。
`resources/read` 的返回体是 `contents`（复数），与 `tools/call` 的 `content` 不同——
这是两条独立的解析路径，不能混用。

## 多 Agent 并行委派（fan-out / fan-in）

`POST /v1/agents/fanout` 把目标同时派给多个已接入的 Agent/插件，等全部到终态后汇总。
这一层并行的是 **Agent 之间**（每路独立、无共享状态），DAG 内部节点仍顺序执行。

```json
{
  "targets": [
    {"plugin_id": "a2a.lit", "tool": "send", "params": {"text": "..."}, "label": "文献 Agent"},
    {"plugin_id": "a2a.data", "tool": "echo", "params": {"text": "..."}, "label": "数据 Agent"}
  ],
  "max_concurrency": 4,
  "timeout_seconds": 120,
  "run_id": "可选，把过程事件挂到该 run 的事件流"
}
```

| 响应字段 | 说明 |
|---|---|
| `ok` | **各路调用是否全部成功**；结论是否一致不影响它 |
| `summary` | 路数 / 成败 / 并发 / 耗时 / 串行基线，另加 `conflict_count`、`consensus` |
| `results[]` | 每路结果；插件若返回 `confidence` 会原样透出 |
| `joined_text` | 按路标拼接的原文；**有分歧时顶部显式标注，不会藏进长文** |
| `conflicts[]` | 疑似分歧列表，每条含 `conflict_id` / `kind` / `positions` / `resolution` / `hint` |
| `consensus` | `{status, comparable, note}`；status 为 `conflict` / `aligned` / `insufficient` |

### 一致性判定（启发式，非语义裁决）

- 从每路抽「可比较的命题」：JSON 里的 `conclusion` / `verdict` 等字段 →「结论：」行 → 第一句回退。
  失败路与空文本不参与；可比结论少于 2 路时返回 `insufficient`，不硬判。
- 两类**显式矛盾**会被检出：`polarity`（同一命题被肯定又否定）、`numeric`
  （显式结论里同一指标数值相对差 > 25%）。自由文本里的编号（如 `agent0:任务0`）
  不参与数值判定，避免把序号误判成分歧。
- **不静默择一**：所有冲突 `resolution=unresolved`，`hint` 指向第三方证据或人工裁决。
  检测是确定性字符串规范化、不接模型，只能发现显式矛盾，对外一律称「疑似分歧」。
- 事件零新增类型：汇总帧仍是 `stage.changed` / `a3.fanout`（`status=joined`，payload 带
  `conflicts` / `consensus_detail`）；有分歧时额外留一帧 `audit.recorded` /
  `a3.fanout.conflict`，`event_key` 由冲突内容派生，重复汇总不重复留痕。

## 工作空间（按课题隔离）

一个工作空间 = 一个研究课题的容器：**运行、文件、长期记忆**都按它隔离。
默认空间是**虚拟空间**（`workspace_id = ""`，不落 `workspaces` 表），升级前的全部数据
天然归入其中，因此不需要迁移脚本，也不会因为升级而「看不到原有记录」。

| 端点 | 说明 |
|---|---|
| `GET /v1/workspaces?include_archived=false` | 列出默认空间 + 自建空间，带 `runs` / `files` 计数 |
| `POST /v1/workspaces` | `{"name","description"}`，同租户内重名返回 409 |
| `GET /v1/workspaces/{id}` | 单个（跨租户按不存在处理，返回 400） |
| `PATCH /v1/workspaces/{id}` | 改名 / 改描述 / `archived`；默认空间不可改 |
| `DELETE /v1/workspaces/{id}?force=` | 删除；有数据时默认 409，`force=true` 才执行 |

归属方式（三处都支持，缺省即默认空间，行为与升级前一致）：

```jsonc
// 创建运行
POST /v1/runs  {"goal": "...", "workspace_id": "ws_xxx"}

// 上传文件（multipart 表单字段）
POST /v1/files/upload  workspace_id=ws_xxx

// 记忆（project 命名空间的 ns_id 自动换算，不用自己拼）
PUT /v1/memory/project/{ns_id}/{key}?workspace_id=ws_xxx
```

**删除不是级联删除**：`force=true` 的语义是把该空间的 `runs` / `files` 迁回默认空间
（`workspace_id=''`），并把 `project` 命名空间的记忆迁回默认 ns，然后才删空间行。
用户的文献与运行记录不该因为删空间就消失。

**记忆隔离的兼容设计**：默认空间的记忆 `ns_id` 仍等于 `tenant_id`（升级前就是这样），
自建空间才是 `{tenant_id}:{workspace_id}`。好处是存量记忆一条都不动，坏处是默认空间的
ns_id 看起来不像工作空间 id——这是有意的取舍，见 `services/workspaces.py` 的注释。

## 错误码说明

| 错误码 | HTTP 状态码 | 说明 |
|--------|------------|------|
| `UNAUTHORIZED` | 401 | 未授权 |
| `NOT_FOUND` | 404 | 资源不存在 |
| `CONFLICT` | 409 | 冲突（幂等键重复） |
| `GONE` | 410 | 资源已过期 |
| `INTERNAL_ERROR` | 500 | 服务器内部错误 |

## 兼容性说明

- 所有端点均采用 [OpenAPI 规范](https://www.openapis.org/)
- 生产环境需要 PostgreSQL 16 + Redis 7
- 开发环境可用 SQLite + 内存 Redis 替代

## 测试工具

### 快速测试
```bash
# 健康检查
curl http://localhost:8000/healthz

# 创建运行
TOKEN=$(python -c "from apps.api.security import issue_token; print(issue_token('test', 'user', ['user']))")
curl -X POST http://localhost:8000/v1/runs \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"goal": "测试"}'
```

### 完整测试套件
```bash
cd sciagent
SCILOOP_ENV=ci python -m pytest apps/api/tests -q
```

## 下一步

- 查看 [部署文档](DEPLOYMENT.md)
- 查看 [快速启动指南](QUICKSTART.md)
- 查看 [验收文档](docs/acceptance.md)

---
**文档版本**: v1.0
**最后更新**: 2026-11-07 19:10
