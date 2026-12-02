# MCP 与工具调度（A3 实现说明）

> 这一页回答两件事：**怎么接入一个 MCP**，以及**agent 在 run 里怎么用上它**。

## 1. 分层

```
apps/api/orchestration/tools.py   ToolBroker：发现工具 / 调工具 / 发事件 / 组装资料
        │
        ▼
plugins/runtime/runtime.py        PluginRuntime：限流 / 熔断 / 风险分级 / HITL / 审计
        │  entry.type = "openapi" | "mcp" | "webhook"
        ▼
plugins/mcp_client.py             StdioMCPClient：JSON-RPC over stdio
        │
        ▼
外部 MCP server 进程（node / python / uvx …）
```

## 2. 接入一个 MCP

**接口**：`POST /v1/plugins/mcp/probe`（admin）→ `POST /v1/plugins/manifests`（admin）

```bash
# 1) 探测：会真的起一个子进程，列出工具
curl -X POST http://127.0.0.1:8000/v1/plugins/mcp/probe \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"command":"npx","args":["-y","@modelcontextprotocol/server-filesystem","D:\\work"]}'

# 2) 注册（把探测到的 tool_meta 一起存，编排层要靠它告诉模型「这工具能干什么」）
curl -X POST http://127.0.0.1:8000/v1/plugins/manifests \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{
    "plugin_id":"mcp.filesystem","name":"本地文件系统（MCP）","version":"2.2.0",
    "author":"modelcontextprotocol",
    "entry":{"type":"mcp","command":"npx",
             "args":["-y","@modelcontextprotocol/server-filesystem","D:\\work"],
             "tools":["read_text_file","list_directory","write_file"],
             "tool_meta":[{"name":"read_text_file","description":"读取文本文件",
                           "input_schema":{"properties":{"path":{"type":"string"}}}}],
             "timeout":180},
    "permissions":[],"data_policy":{"outbound":"none"},
    "risk_level":"medium","rate_limit":{"rps":5,"daily":500}
  }'
```

HTTP 传输只需把 `command/args` 换成 `url`：

```json
"entry": {"type":"mcp","url":"https://your-server/mcp","tools":["echo"],"timeout":60}
```

前端等价入口：**插件市场 → 接入 MCP 服务**（选 stdio / HTTP → 探测 → 勾工具 → 注册）。

### 2.1 resources / prompts（可选能力）

MCP 除了 `tools` 还有两组可选能力，本项目两组都支持：

| 能力 | 干什么 | 接口 |
|---|---|---|
| `resources` | server 已经备好的文档/数据集，按 URI 取内容 | `GET /v1/plugins/{id}/mcp/resources`、`POST .../mcp/resources/read {uri}` |
| `prompts` | server 提供的提示词模板，带参数渲染 | `GET /v1/plugins/{id}/mcp/prompts`、`POST .../mcp/prompts/get {name, arguments}` |

三条设计约定（都是踩过的坑）：

1. **「没声明」不等于「坏了」**。`initialize` 没返回 `capabilities.resources` 时，接口回
   `{"ok": true, "supported": false}`，而不是报错——否则正常的 server 会被前端标红。
2. **空对象也是声明**。`"resources": {}` 在规范里表示「支持、无选项」，用 `bool({})`
   判断会把这类 server 误判成不支持。
3. **字段名不是同一个**。`tools/call` 返回 `content`（单数），`resources/read` 返回
   `contents`（复数）；复用同一个压平函数会**静默得到空串**，所以单独有 `flatten_resource`。

权限：列清单与渲染提示词按普通用户放行；**读资源要 admin**——资源不像工具那样受
`entry.tools` 白名单约束，等于「让 server 按 URI 取任意东西」，比调已声明的工具更宽。
读不到时返回结构化错误（`MCP_FAILED` + 原因），不抛堆栈。

## 3. 前端三种接入方式

| 方式 | 适合谁 | 操作 |
|---|---|---|
| **一键接入** | 大多数用户 | 选模板（本地文件系统 / 记忆库 / 协议自测台）→ 只填目录 → 点接入 |
| **粘贴配置** | 已经在用 Claude Desktop / Cursor 的人 | 把 `mcpServers` 整段粘进来 → 批量探测 + 注册 |
| **自定义** | 内部服务 / 私有 server | 写命令+参数（stdio）或服务地址（HTTP） |

对应接口：

```
GET  /v1/plugins/mcp/presets    预置模板 + 常用目录（桌面/文档/下载/用户目录）
POST /v1/plugins/mcp/install    {preset_id, params} → 解析 → 探测 → 注册
POST /v1/plugins/mcp/import     {config: "<mcpServers JSON 字符串>"} → 逐个探测注册
```

预置模板里的包名都是**核验过存在**的（`npm view` 查得到版本），不收录查不到的，
避免出现「列表里有点、点了装不上」的假模板。参数用 `{dir}` 这类占位符填进 `args`，
可选参数走 `env_map`（如记忆库的 `MEMORY_FILE_PATH`），留空就不写。

导入的容错：**单个 server 失败不影响其他**，返回 `{results:[{name, ok, error}], registered, total}`。


## 4. run 里怎么用上

`OrchestratorExecutor._gather_material()`：

| 目标里的情况 | 行为 |
|---|---|
| 有**已存在的文件**路径 | 直接用 `read_text_file` 读（确定性，不让模型猜） |
| 只有**目录**路径 | 用 `list_directory` 列一下 |
| 都没有，但有工具 | `decide_and_run`：把工具清单给模型，最多 2 轮，输出 `{"tool":"...","args":{...}}` |

资料经 `build_material()` 截断到 6000 字符后附在生成提示词里，并写明「以此为准，不要编造」。

文献链路走另一条：`_intake_local_paths()` 在**没有上传文件、但目标带本地文件路径**时，
经 MCP 读入并写入 `ctx.evidence`（`source="mcp"`），参与后续 read/verify/write/cite。

## 5. 事件与观测

每次调用发两条事件（前端时间线渲染成独立卡片）：

```json
tool.call   {tool:"read_text_file", plugin_id:"mcp.filesystem", args:{path:"..."}, signature:"..."}
tool.result {tool:"read_text_file", ok:true, duration_ms:4026, chars:97, preview:"批次,温度,..."}
```

## 6. 边界与已知限制

- **两种传输都支持**：stdio（`entry.command`）与 streamable HTTP（`entry.url`，含 SSE 响应）；
  两者都只是「入口」，能力发现与调用同一套接口。
- **命令白名单**：默认 `node / npx / python / uvx` 等，可用 `SCILOOP_MCP_ALLOWED_COMMANDS` 覆盖；
  参数以列表传入，不经 shell 拼接。
- **进程复用**：同一「命令+参数」只起一个 server 进程，死了自动重启；应用退出时 `close_mcp()` 收子进程。
- **失败不致命**：工具报错/超时只记 note 并跳过，不会让整次 run 失败。
- **没接工具时如实跳过**：目标里有路径但没有文件读取工具 → 记 note「未接入文件读取工具」，不假装读过。
- **DAG 内部仍是硬编码数据源**：`search/read` 节点没有变成「模型自由调工具」，工具调度只在
  通用任务通道与文献 intake 两处生效。
