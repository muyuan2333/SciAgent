# A2A 协议实现（双向）

A2A = Agent2Agent。**方向与 MCP 相反**，这是最容易混淆的一点：

| | 谁在用谁 | 语义 | 代码 |
|---|---|---|---|
| **MCP** | 我 → 别人的**工具** | 调一个工具，参数与结果都明确 | `plugins/mcp_client.py` |
| **A2A（服务端）** | 别人 → 我的**能力** | 把目标交给我，他怎么拆由我定 | `apps/api/a2a.py` + `apps/api/routes/a2a.py` |
| **A2A（客户端）** | 我 → 别人的**能力** | 把目标交给他，不看他内部 | `plugins/a2a_client.py` |

三条路都已实现，并在真机上跑通（见 §6）。

---

## 1. 版本选择：0.3.0 而不是 1.0

选 **A2A v0.3.0 的 JSON-RPC 绑定**，理由：

- 1.0 把方法名改成 `SendMessage` / `GetTask` / `CancelTask`，Part 去掉 `kind` 判别符，
  流式结果改成 `StreamResponse` 的 oneOf 包装（`{"task": {...}}`）；
- 生态里能互操作的实现目前仍以 0.3.0 为主，官方 Python SDK 1.x 才开始跟 1.0。

**实现时最容易写错的一处**：0.3.0 的 `result` 是**裸对象 + `kind` 判别**：

```json
{"jsonrpc":"2.0","id":1,"result":{"kind":"task","id":"task_x","contextId":"ctx_y","status":{"state":"working"}}}
```

写成 `{"task": {...}}` 是 1.0 的写法，0.3 客户端会判为非法报文。

---

## 2. 发现：AgentCard

`GET /.well-known/agent-card.json`，**公开可读**（这是发现能成立的前提）。
`/a2a` 端点要 Bearer，与平台其它接口同一套凭证。

```json
{
  "protocolVersion": "0.3.0",
  "name": "SciAgent",
  "url": "http://127.0.0.1:8791/a2a",
  "preferredTransport": "JSONRPC",
  "version": "1.1",
  "capabilities": {"streaming": true, "pushNotifications": false,
                   "stateTransitionHistory": true, "extendedAgentCard": false},
  "defaultInputModes": ["text/plain"],
  "defaultOutputModes": ["text/plain", "text/markdown"],
  "skills": [{"id": "platform.research", "...": "..."}, {"id": "builtin.lit-review", "...": "..."}],
  "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}},
  "security": [{"bearer": []}]
}
```

`skills` 来源：1 个平台原生能力 + 10 个内置技能（与 `/v1/skills` 同源，见 `apps/api/skills.py`）。
自定义技能是租户私有的，**不进公开卡**——避免把别人的模板名泄露给任意访问者。

---

## 3. 方法

| 方法 | 作用 | 本实现 |
|---|---|---|
| `message/send` | 派任务；带 `taskId` 则是续答 | ✅ |
| `message/stream` | 同上，响应退化为 SSE | ✅ |
| `tasks/get` | 查任务（`historyLength` 可控历史长度） | ✅ |
| `tasks/cancel` | 取消 | ⚠️ 见 §5 |
| `tasks/resubscribe` | 重连已有任务的流 | ✅ |
| `tasks/pushNotificationConfig/*` | webhook 推送 | ❌ 返回 `-32003`，不假装支持 |

### 错误码

标准：`-32700` 解析 / `-32600` 信封 / `-32601` 方法不存在 / `-32602` 参数 / `-32603` 内部。
A2A 专有：`-32001` 任务不存在 / `-32002` 不可取消 / `-32003` 不支持推送 /
`-32004` 操作不支持 / `-32005` 内容类型不支持 / `-32006` 非法响应。

认证失败用 **HTTP 401 + JSON-RPC error 体**，不用平台的
`{"error": {"code": "UNAUTHORIZED"}}` —— 外部 Agent 只认 JSON-RPC 信封。

---

## 4. 任务模型：一个 A2A Task = 一个真实 run

A2A 只做协议投影，不另起执行器：

```
message/send
   └→ 解析 goal（或按 metadata.skillId 渲染技能模板）
      └→ RunService.create()          # 落 runs 表
         └→ A9 编排引擎（真实拆解 + DAG 执行）
            └→ 轮询 runs.status → 投影成 A2A TaskState
               └→ 结束时读 artifacts 表 → A2A Artifact
```

### 状态映射

| run.status | A2A TaskState |
|---|---|
| `queued` | `submitted` |
| `running` | `working` |
| `waiting_hitl` | **`input-required`** |
| `done` / `completed` | `completed` |
| `failed` | `failed` |
| `cancelled` / `canceled` | `canceled` |
| `rejected` | `rejected` |

### HITL ↔ input-required（这是双向最有价值的部分）

平台已有 HITL 闸门（高风险节点需人裁决），A2A 规范恰好有 `input-required` 这个中断态：

1. 任务跑到闸门 → `waiting_hitl` → A2A 任务转 `input-required`，
   `status.message` 带上原因与「请回复 approve 或 reject」；
2. 远端 Agent 用**同一个 `taskId`** 再发 `message/send` 回答；
3. 服务端解析意图 → 调 `RunService.approve()` → 任务回 `working` 继续跑。

**意图解析是 fail-closed 的**：判不出来就回问一句，任务停在 `input-required`，
绝不默认放行。见 `decide_from_text()` ——拒绝词优先，中英文分别按前缀/词边界匹配
（否则 `no` 会误伤 `not sure`）。

### 产物

- **文本类**（`.md/.txt/.csv/.json/.py/.yaml/.bib/.tex/.html/.sql/.log/.tsv`）内联进 `text` part，
  超过 20,000 字符截断并注明；
- **二进制类**（docx/pdf/png…）给 `data` part，带 `name/sizeBytes/sha256` 与下载提示。

---

## 5. 已知边界

1. **`tasks/cancel` 只是标记**：把 A2A 任务置 `canceled`、把 run 置 `cancelled`、停止跟踪，
   但底层 DAG 是单趟执行，没有抢占式中断，已发出的节点会跑完。
   这与「无回边 / 无重规划」是同一个根因。
2. **不支持 push notification**：AgentCard 里如实写 `pushNotifications: false`，
   相关方法返回 `-32003`。
3. **只接受 text/plain**：A2A 的 `file` part 不落盘（平台有独立的文件上传通道）。
   只有 file part 没有文本 → `-32005`。
4. **客户端不用 SSE**：`plugins/a2a_client.py` 走 `message/send` + 轮询 `tasks/get`，
   牺牲中间进度换取可超时、断线不丢任务。远端只支持流式时无法对接。
5. **插件调用是同步的**：`/v1/plugins/{id}/invoke` 会等到远端任务终态（默认 300s）。
   长任务请直接走 A2A 协议（`message/send` 拿 taskId 后自行轮询）。

---

## 6. 验证记录（2026-11-09，真机 HTTP）

服务：`SCILOOP_ENV=dev SCILOOP_ORCHESTRATOR=1 SCILOOP_DECOMPOSE=offline`，端口 8791。

**服务端**

```
NOAUTH: 401 -32600            # 无 Bearer
UNKNOWN: -32601               # 未知方法
SEND: ('task', 'task_fe8b...', 'submitted')
  poll14: input-required  需要人工裁决才能继续。原因：compute 节点将执行高成本处理…
  ANSWER: working             # 远端回 "approve"
  poll15: completed  执行完成；产物 4 个
ARTIFACTS: analysis.json(text) review.md(text,2256) references.bib(text) review_report.json(text)
```

**SSE 顺序**（产物帧必须在 final 之前，否则客户端收到 final 就断开、漏产物）

```
frames: ['task', 'status-update', 'artifact-update'×4, 'status-update(final)']
```

**双向回环**（把自己注册成 A2A 插件，经协议再调回自己的编排引擎）

```
PROBE:   True 0.3.0 SciAgent 11 skills
CONNECT: a2a.sciagent a2a ['builtin.lit-map']
INVOKE:  completed task=task_f4d6c05feb6f44eca0b1 chars=2493
   head: 执行完成；产物 4 个 / { "n_evidence": 5, "n_traceable": 5, "traceable_ratio": 1.0 …
```

**测试**：`SCILOOP_ENV=ci python -m pytest apps/api/tests -q` → 见 `docs/WORKLOG.md` 对应条目。
A2A 专项 58 项：`test_a2a.py`（协议/生命周期/SSE）+ `test_a2a_client.py`（客户端/插件/一键接入）。

---

## 7. 怎么用

### 让别人调我

```bash
curl http://<host>:<port>/.well-known/agent-card.json     # 发现，无需认证
curl -X POST http://<host>:<port>/a2a \
  -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"message/send","params":{"message":{
        "kind":"message","role":"user","messageId":"m1",
        "parts":[{"kind":"text","text":"CRISPR 脱靶检测的主要方法与争议"}]}}}'
```

### 让我调别人

界面：左侧「接入外部能力」→「A2A Agent」→ 填地址（可选 token）→ 探测 → 勾选技能 → 接入。

接口：

```bash
POST /v1/plugins/a2a/probe    {"url": "https://other-agent", "bearer": "..."}
POST /v1/plugins/a2a/connect  {"url": "https://other-agent", "bearer": "...", "skills": ["echo"]}
POST /v1/plugins/a2a.<name>/invoke  {"tool": "echo", "params": {"text": "委派过去"}}
```

`tool` 就是远端 AgentCard 里的 skill id；填 `send` 表示只发目标文本、不指定技能。
除 `text/goal` 外的标量参数会自动当 `skillParams` 传过去。

### 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `SCILOOP_A2A_PUBLIC_URL` | 由请求推导 | 反代/容器下 AgentCard 里声明的对外地址 |
| `SCILOOP_A2A_TASK_TIMEOUT` | 600 | 单个任务最长跟踪秒数，超时置 failed |
| `SCILOOP_A2A_POLL` | 0.4 | 服务端轮询 run 状态的间隔 |
