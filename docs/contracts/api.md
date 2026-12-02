# SciLoop 外部接口契约 · API v1.1

> Owner: A3 · 平台后端 · 本文件是 `docs/contracts/api.md`，A3 唯一有权修改的契约文件。
> 基线：P0 于 2026-11-05 09:00 冻结的「外部接口契约 v1」（见《智能体分工提示词包》§1 COMMON）。
> 本版为 **v1.1 兼容新增**：v1 的 5 个端点、9 种 SSE 事件、事件字段结构 **一字不改**；只追加端点与事件类型。
> 变更须走 CR（第 8 节），接口变更 **先改本文档并广播 A5/A9/A10，再改代码**。
> **修订 r1（2026-11-06，A4/A5 联合 review 后）**：修正 SSE ticket 悬空引用、冻结基线引文、
> 长任务租约与进程形态两处语义矛盾，补齐 SSE ticket / patch / progress / 事件 payload 定义，
> 新增 `GET /v1/runs/{id}/events/history` 作为 410 后的权威回放源。均为**仅新增/澄清**，不改 v1 语义。
> 详见 §8 CR-A3-004 与 §9 广播记录。
>
> **【勘误 · 2026-11-06 10:4x · 评审来源更正】** 本文件 r1/r2/r3 出现的「A1/A4/A5/A7/A9/A10 评审、会签、CR 编号、广播记录」均为**本任务内部模拟评审智能体**的产出，**不是项目真实角色会签**，不具备跨任务效力，须由真实角色复核后方可作为正式 CR。真实现状（共享根 `D://workbuddy2//2026-11-05-23-57-36//sciagent`）：A1 已交付并冻结 `docs/contracts/state.md`（SciState 通道契约）；A9 已交付 `docs/contracts/dispatch.md`（任务分发契约）；A7 已交付 `docs/contracts/retrieval.md`（**检索契约** v1.0，非记忆契约）；A2 已交付 18 个节点。据此更正三条：
>   1. **角色代号**：真实 A9 = 任务分发与编排引擎，真实 roster 只有 A1~A8 + R9，**不存在 A10**（A9 README 的「@A10 前端」为笔误）。本文把 A9 当「集成测试」、A10 当「运维」是错的；§8 影响面与 §9 广播/会签记录中这些署名**予以作废**，仅保留技术内容供参考。
>   2. **契约文件**：本文引用的 `docs/contracts/retrieval.md`（记忆契约）已改名 `docs/contracts/memory.md`，且降级为「A3 侧工作草案、待真实 A7 会签」；真实 A7 的检索契约同名文件另在共享根，两者互不覆盖。
>   3. **状态契约**：`state.md` 已由真实 A1 冻结，本文「待 A1 出 state.md v2」「待 P0 裁决 stage/gate 枚举」等前提不成立；§2.4 `gates_passed` 已按 `state.md` §2.5 勘误。
> 全部跨任务对齐项见 **§11 与共享根真实契约对齐**。

---

## 0. 通用约定

| 项 | 约定 |
|---|---|
| 协议 | HTTP/1.1 + JSON；SSE 用 `text/event-stream` |
| 前缀 | 所有业务端点 `/v1/`；运维端点无前缀 |
| 鉴权 | `Authorization: Bearer <token>`；SSE 额外允许 `?ticket=<sse-ticket>`（见 §0.2） |
| 租户 | 每个 token 绑定 `tenant_id` / `user_id` / `roles`；所有查询强制带 `tenant_id` 过滤 |
| 幂等 | `POST /v1/runs` 与 `POST /v1/tasks` 支持 `Idempotency-Key` 头；同 key 同 body 只产生 1 个资源，重复返回首次结果（HTTP 200，非 201） |
| 时间 | ISO 8601 UTC，毫秒精度；所有时间戳字段以 `_at` 结尾 |
| 错误 | 统一 `{"error":{"code":"...","message":"...","trace_id":"..."}}`；**禁止返回堆栈**；`message` 为可展示文案 |
| 分页 | `?limit=&cursor=`，响应 `{items:[],next_cursor:null|str}` |
| CORS | 白名单来源（`SCILOOP_CORS_ORIGINS`），**禁止 `*`**；凭证 cookie 不开 |

### 0.1 错误码表（稳定，前端按 code 分支）

| code | HTTP | 含义 |
|---|---|---|
| `UNAUTHORIZED` | 401 | token 缺失/过期/签名错 |
| `FORBIDDEN` | 403 | 跨租户、越权订阅 SSE、资源归属不符、角色不足 |
| `NOT_FOUND` | 404 | 资源不存在（不区分「不存在」与「无权」，避免探测） |
| `CONFLICT` | 409 | 状态机非法迁移 / 乐观锁版本冲突 / 幂等 key 冲突但 body 不同 |
| `IDEMPOTENT_REPLAY` | 200 | 幂等重放（不是错误，走正常响应体） |
| `GONE` | 410 | 事件游标早于权威日志保留窗口（Redis 缓存裁剪**不**触发 410）；客户端走 §2.7 回放 + `GET state` 重建 |
| `RATE_LIMITED` | 429 | 租户级配额/并发超限 |
| `INTERNAL` | 500 | 内部错误，`message` 固定为「服务内部错误」，trace_id 供排查 |
| `TASK_LEASE_LOST` | 409 | worker 租约已失效，回报被拒 |
| `JOB_CANCELLED` | 409 | 作业已取消，不能继续回报 |

### 0.2 SSE ticket（修订 r1 补齐定义；原 §4.3 为悬空引用）

浏览器原生 `EventSource` 不能设置 `Authorization` 头，故订阅 SSE 用短时票据：

| 项 | 约定 |
|---|---|
| 获取 | `POST /v1/runs/{id}/sse-ticket`（需 Bearer token）→ `{ticket, expires_at, run_id}` |
| 形态 | HMAC-SHA256 签名的自包含票据，载荷绑定 `tenant_id/user_id/roles/run_id/scope=sse` |
| 传递 | **仅** `?ticket=<...>`；不与 `Authorization` 头混用（混用时以 `Authorization` 为准并忽略 ticket） |
| 有效期 | 普通 run 默认 900s；**长任务（8h+）按 `ttl_seconds` 申请，上限 36,000s（10h）**（A4 B2）。到期返回 `401 UNAUTHORIZED`，前端须取新票后重连 |
| 重连 | 断线重连先用原 ticket；`exp - now < 60s` 时须先取新票。**多 tab 重连加 0~5s 随机抖动**，避免同一 exp 批量重取票打爆鉴权 |
| 校验顺序 | ① 先验签 + `run_id` 一致 → ② 再查 DB 归属（`run.tenant_id == principal.tenant_id`）→ ③ 通过后建流。DB 抖动不得放行未验签连接（fail-closed） |
| 密钥轮换 | 支持 `SCILOOP_TOKEN_SECRET` 与 `SCILOOP_TOKEN_SECRET_PREVIOUS` 双密钥验签窗口，轮换期不中断长连接 |
| 禁止 | 票据不得写进日志/URL 之外的地方；不得用长期 Bearer token 代替票据订阅；access log 必须过滤 `?ticket=` 查询串 |

> 这是 A5 评审指出的悬空引用（原契约写「见 §4.3」，但 §4 是作业队列，无 4.x 子节）。

---

## 1. 冻结基线 v1（**不可修改**，此处仅为引用）

```text
POST /v1/runs                  -> {run_id}
GET  /v1/runs/{id}/events      -> text/event-stream（支持 Last-Event-ID 续传）
POST /v1/runs/{id}/approve     -> {decision: approve|reject|edit, patch?}
GET  /v1/runs/{id}/state       -> 当前 SciState 快照（脱敏）
GET  /v1/runs/{id}/artifacts/{name}

SSE 事件类型（v1）：
run.started | node.started | node.finished | llm.delta | tool.call |
tool.result | hitl.request | run.finished | run.error

每个事件必须带：event_id（单调）、run_id、ts、node、payload
```

A3 承诺：`POST /v1/runs` 的响应最小集仍为 `{run_id}`（可追加字段）；`GET state` 仍返回 SciState 快照；`approve` 仍接受 `decision` 三态与可选 `patch`；artifact 下载仍是 `GET` 且走归属校验。**任何字段语义变更都视为破坏性变更，必须 CR + P0 裁决。**

> **【勘误 · 2026-11-06，A5 S1】** 本文件 r0 曾把 `POST /v1/runs` 引文误写为 `-> {run_id, status, created_at}`，属**抄写错误**，非接口变更。已按 COMMON 原文改回 `-> {run_id}`。按 WORKLOG 规则「只追加、修正走勘误」保留此记录；实现以 §2.1 的响应 schema 为准（含 `status/created_at/idempotent` 追加字段，属「可追加字段」兼容范围）。已请 P0 在 CR-A3-004 记录该裁决。

---

## 2. v1.1 新增：运行时 API 细节

### 2.1 `POST /v1/runs`
- 请求：`{goal:str, brief?:object, constraints?:object, kb_ids?:[str], priority?:int}`
- 幂等：`Idempotency-Key`（租户内唯一，TTL 24h）；同 key + 同 body hash → 返回首次 `run_id`；同 key + 不同 body → `409 CONFLICT`
- 配额：租户级 `max_concurrent_runs`（默认 50）、`max_runs_per_hour`
- 副作用：写 `runs` 表、写 `checkpoints` 初始态、发 `run.started`（event_id 单调）
- 响应：`{run_id, status:"queued", created_at, idempotent:bool}`

### 2.2 `GET /v1/runs/{id}/events`
- 头 `Last-Event-ID: <n>` 或查询参数 `?last_event_id=<n>` → 从 `event_id > n` 续推
- 每条事件**独立 flush**（禁止聚合后再发），格式：
  ```
  id: 42
  event: node.started
  data: {"event_id":42,"run_id":"...","ts":"...","node":"search","payload":{...}}
  ```
- `event_id` 在 **run 内严格单调递增且连续**（由持久化 `event_seq` 原子分配，不落地内存当生产路径）
- **去重键 = `(run_id, event_id)` 复合键**（A1 前置条件 3）：`event_id` 只保证单 run 内唯一，不同 run 会重复。前端 `seen_events` 必须以复合键为唯一标识，不可只用 event_id，否则跨 run 会误杀同号事件。SSE `id:` 行仍输出单 run 内的 event_id（Last-Event-ID 语义绑定在该连接所属的 run 上）。
- 心跳 `: keepalive` 每 15s；断线 30s 内重连，状态与服务端一致（事件不丢不重，客户端按 `(run_id,event_id)` 去重）
- 订阅前校验 SSE ticket（§0.2），防越权订阅
- **游标过期策略（修订 r1/r2，A4 R1）**：Redis Stream 按 MAXLEN 裁剪只影响**缓存投递**，权威事件日志保留在 Postgres `run_events`。游标被裁剪时 SSE 网关**自动回退读 PG 权威日志**续推，**Redis 裁剪不触发 410**。仅当游标早于 PG 保留窗口时才返回 `410 GONE`，此时前端走 §2.7 的历史回放端点 + `GET state` 重建，并在 UI 显式提示「断点已过期，轨迹从检查点重建」。
- **断线 30s 重连一致性的服务端保证**：所有事件在 ack 前已落 `run_events`（持久化、单调），断线期间产生的事件在重连后按 `Last-Event-ID` 全量补发；消费端按 `(run_id,event_id)` 去重，实现「至少一次 + 幂等」。
- **事件内容约束**：`llm.delta` 在 **SSE 线格式层逐 token 独立 flush，禁止聚合后下发**（保 token 级流式体验）；`reasoning` 思考内容不进入事件；`tool.result` 超 2000 字截断并置 `payload.truncated=true`（与 AGENT_API §6.3 一致）。
- **★ 持久化分层与容量护栏（修订 r3，A1 最终复核定稿）**：**「压缩行数」≠「压缩 event_id 粒度」**（A1 阻断项：r2 曾写「event_id 取批首帧 + seq 区分」，会与 `event_id > n` 续推语义打架，导致 30s 断线重连丢整批帧，直接破坏冻结 v1）。定稿方案：
  - **每一帧仍分配唯一、连续、单调的 `event_id`**（`event_seq` 按帧数批量 +N 原子分配），与 v1 不变量完全一致。
  - 持久化时把同一 `(run_id,node)` 连续 16–32 帧写进**一行** `run_events` 批行：主键 `event_id` = 该批**首帧** event_id，另存 `event_id_end` = 末帧；`payload_json.deltas[]` 内**每帧保留自己的 `event_id / ts / delta`**。低频事件仍一帧一行（`event_id_end IS NULL`）。
  - **续推**：按 `event_id_end > n OR (event_id > n AND event_id_end IS NULL)` 定位批行，展开 `deltas[]` 后**只下发 `event_id > n` 的帧**。断线时 `Last-Event-ID=n` 落在批行中间也能精确补齐剩余帧，不丢不重。
  - **去重键统一为 `(run_id, event_id)` 复合键**，实时 SSE 与 §2.7 回放**两个通道完全一致**，不需要 `seq`、不需要三元组。A5 的 r2 三元组方案、A4 的 LRU 方案、r2 的「分通道」表**一并作废**。
  - 批行展开后逐帧独立 flush（`id:` 为各帧自己的 event_id），**SSE 线格式层仍禁止聚合**。
  - 仅 `llm.delta` 走此压缩；`tool.call/tool.result/hitl.request` 等低频事件**一帧一行**，不压缩。
  - **分档保留**：`llm.delta` 批行 TTL **24h**（可重建，仅影响轨迹回放文本），其余事件 TTL **7d**（可观测/可回放/审计）。PG 按天分区 `PARTITION BY RANGE(ts)`，清理走 `DROP PARTITION` 而非 `DELETE`；SQLite 本地按 `DELETE ... WHERE ts < cutoff` 分批清理。
  - **磁盘配额护栏**：配置项 `SCILOOP_EVENT_MAX_BYTES`（默认 **128 MiB**）与 `SCILOOP_EVENT_MIN_FREE_GB`（默认 **8 GiB**）。写入前检查 `run_events` 估算体积与 D 盘可用空间；超限时按「先淘汰过期 llm.delta 批行 → 再淘汰最老非终态事件」顺序回收，并写审计 + `run.error` 告警事件，**不允许无限增长**。
  - **容量估算（A4 口径）**：单 run 8 次 LLM × 2048 token ≈ 16k 帧；压缩比 32 → 512 行 × 约 900B ≈ 0.45 MiB/run；50 并发 × 24h ≈ **22 MiB**，落在 128 MiB 配额内。日志按 8 MiB 滚动 × 最多 8 个 = 64 MiB；checkpoint 每 5min × 8h = 96 个 × 64 KiB ≈ 6 MiB。长任务总磁盘足迹 **< 150 MiB**，远低于 D 盘 26 GiB 可用，**无需清理回收站**。

### 2.3 `POST /v1/runs/{id}/approve`
- 请求：`{decision: approve|reject|edit, reason?:str, patch?:object, request_id:str}`
- 幂等：同一 `(run_id, request_id)` 重复提交只写一次决策、只唤醒图一次（重复返回首次结果，HTTP 200）
- **`request_id` 生成规则（修订 r1，A5 S4/N4 定稿）**：由 HITL 请求事件 **`hitl.request.payload.request_id`** 下发（A3 在 v1 事件上追加该载荷字段，属兼容新增；SSE 五字段不变）。若前端未持有，允许以 `Idempotency-Key` 头代替，服务端将其作为 request_id。两侧都缺失 → `409 CONFLICT`（不静默生成，防重复提交）。A3 在 `apps/api/events.py` 的 `hitl.request` 载荷常量中显式登记 `request_id` 字段。
- **`patch` 语义（修订 r1，A5 S4）**：`edit` 时 **patch 必填**，采用 **JSON Merge Patch（RFC 7386）增量合并**，只作用于白名单字段：`constraints`、`brief.length`、`compute_specs`。`brief.length` 为 `{"words":int,"figures":int,"pages":int}`，按字段覆盖而非整个 brief 替换。越界字段 → `409 CONFLICT` 并回 `allowed_fields`。**A3 不改写 `compute_specs` 内容，只做字段级校验后交由图执行。**
- **`reject.reason` 落点（修订 r1，A5 S5）**：写入 `hitl_requests.reason` 与审计 `hitl.approve`，并由 `GET /v1/runs/{id}/state` 的 `hitl_rejections` 只读字段返回（A3 不改 SciState 语义），供 A5/A2 在报告中回写驳回理由。
- 写审计 `hitl.approve`（DoD 三类之一）

### 2.4 `GET /v1/runs/{id}/state`
- 返回 SciState 快照，**脱敏**：`constraints` 中的密钥类字段、`errors[].raw_stack` 一律剔除
- 附带 `{run_id, version, updated_at, stage, gates_passed}`（A1 九阶段状态机的**只读投影**，A3 不改语义）
- **`gates_passed` 类型（勘误，对齐真实 A1 `docs/contracts/state.md` §2.5）**：`dict[stage, GateResult]`，键为九阶段 stage 名、值为该阶段 gate 判定结果，**只有 gate 节点写**。本文 r1 曾据内部模拟评审定稿为 `list[str]`，与真实 A1 已冻结的 `state.md` 冲突，**予以作废**。A3 的 `GET /v1/runs/{id}/state` 只是 SciState 通道的只读投影，不重新定义类型、不做 list↔dict 转换；合并型通道读侧须跳过 `__overwritten__`。与 `stage.changed.payload.gate` 的区别保持：前者是各阶段 gate 结果字典，后者是本次迁移命中的单个 gate。
- 附带 `hitl_rejections: [{request_id, reason, decided_by, decided_at}]`（只读，见 §2.3）

### 2.5 `GET /v1/runs/{id}/artifacts/{name}`
- 归属校验后流式返回；`Content-Disposition: attachment`；记录审计
- 不存在 → 404

### 2.6 `GET /healthz` / `GET /metrics`
- healthz：DB / 事件总线连通性 + 版本；metrics：run 数、失败率、P95 延迟、token 成本、任务队列深度、死信数

### 2.7 `GET /v1/runs/{id}/events/history`（修订 r1 新增，A4 R1 + A5 R2）
- 权威历史事件回放：从 Postgres `run_events` 分页读取，不与 Redis MAXLEN 裁剪挂钩
- 参数：`?after_event_id=<n>&limit=<1..1000>&cursor=<n>&types=<comma-list>&collapse_llm_delta=<0|1>`（默认 limit=500，上限 **1000**，A4 S3 / A5 N2）
- **参数语义（A5 N5 定稿）**：
  - `after_event_id`：本次回放的**起始水位**（不含），全程不变；用于 410 后重建。
  - `cursor`：本次回放的**分页游标**，等于上一页返回的 `next_cursor`（即上一页最后一行的 `event_id`）；首次请求省略或与 `after_event_id` 相同。**两者都是 event_id，但职责不同：一个定起点、一个翻页。**
  - `truncated`：**分页/窗口截断标记**，为 `true` 表示仍有后续页或该批次撞到保留窗口边界，前端须继续翻页直至 `false`；与 `tool.result` 的 `payload.truncated`（正文 2000 字截断）是**不同字段**，不可混用。
  - `types`：事件类型白名单过滤（逗号分隔）。前端时间线可传 `types=node.started,node.finished,run.finished,run.error,stage.changed,hitl.request` 排除 `llm.delta`，避免 P95 60K 事件撑爆 DOM。
  - `collapse_llm_delta=1`：**仅回放通道**把连续 `llm.delta` 批行合并为一条 `llm.delta` 摘要（含拼接文本与 `frame_count`），供轨迹视图使用。**这不违反 §2.2「实时 SSE 禁止聚合」**——二者是不同通道、不同端点（A5 N1）。实时 SSE 永远逐帧。
- **410 重建流程（A5 C 项定稿）**：`410` → 调 §2.7 从 `after_event_id` 分页回放 → 把去重水位重设为**回放所得最大 event_id** → 以该值作 `Last-Event-ID` 重新订阅 → 接续实时流。**禁止清零后用 `0/null` 订阅**（会重复收到保留窗口内全部历史事件，违反「不丢不重」）。
- 响应 `{items:[...],next_cursor:null|int,truncated:bool}`；`items` 结构与 SSE `data` 完全一致（A5 R2）
- 归属与租户校验同 §2.2；连接层要求 `Referrer-Policy: no-referrer` + `Cache-Control: no-store`（A5 D 项），access log 过滤 `?ticket=`

---

## 3. v1.1 新增：任务服务（多智能体地基） `/v1/tasks`

状态机（**只允许下列迁移**）：

```text
pending -> ready -> running -> done | failed | cancelled
                     |-> blocked -> ready
running --(租约失效)--> ready
任意非终态 -> cancelled
```

| 端点 | 方法 | 说明 |
|---|---|---|
| `/v1/tasks` | POST | 创建单个任务；支持 `Idempotency-Key` |
| `/v1/tasks/batch` | POST | 批量创建 DAG：`{tasks:[{client_ref,type,payload,depends_on:[client_ref]}]}`，原子校验无环，返回 id 映射 |
| `/v1/tasks/{id}` | GET | 任务详情（含 version / lease / attempt） |
| `/v1/tasks` | GET | 列表，按 `state/type/run_id` 过滤 + 游标分页 |
| `/v1/tasks/claim` | POST | `{worker_id, types:[], max:1, lease_ms?:int}` → 领取；**同一任务并发领取只会成功 1 次**（租约 + 乐观锁 CAS）。`lease_ms` 省略时按任务类型分档：**短任务 30,000ms / 长任务（仿真·翻译·全文解析·导出·耐力跑）300,000ms**，心跳间隔 ≤ `lease/3`（A4 B2） |
| `/v1/tasks/{id}/heartbeat` | POST | 心跳续约，须带 `lease_token`；返回新 `lease_until` |
| `/v1/tasks/{id}/complete` | POST | 完成回报，须带 `lease_token`，写 `result` |
| `/v1/tasks/{id}/fail` | POST | 失败回报；`retryable=true` 且 attempt < max → 回 `ready`，否则 `failed` 并进死信 |
| `/v1/tasks/{id}/cancel` | POST | 取消（幂等）；running 任务发协作式取消信号 |
| `/v1/tasks/{id}/block` | POST | 置 `blocked`（如等待 HITL / 上游依赖） |
| `/v1/tasks/{id}/unblock` | POST | 依赖满足后回 `ready` |
| `/v1/tasks/{id}/reassign` | POST | 改派 worker；**写审计 `task.reassign`** |
| `/v1/tasks/reap` | POST | 手动触发租约回收扫描（运维） |

**不变量**
1. `claim` 用单条原子 `UPDATE ... WHERE state='ready' AND version=?`（乐观锁）+ 写租约，DB 事务保证互斥；SQLite 本地后端用 `BEGIN IMMEDIATE` 串行化，Postgres 生产后端用 `FOR UPDATE SKIP LOCKED`。
2. 领取返回 `lease_token`（UUID）；此后 heartbeat / complete / fail 必须带它，租约失效或 token 不符 → `409 TASK_LEASE_LOST`。
3. DAG 依赖：仅当所有 `depends_on` 任务为 `done` 时，下游才由 `pending` 转 `ready`；有环直接拒绝。
4. **租约失效回收**：扫描 `state='running' AND lease_until < now()` → 回 `ready`，`version+1`，`attempt+1`，作废旧 lease_token。
5. **租约字段脱敏（A5 S6）**：`GET /v1/tasks/{id}` 与 `/v1/tasks` 列表对前端调用方**不返回** `lease_token`、`worker_id` 等内部字段（仅 `worker` 角色的 claim 响应返回）。任务详情只暴露 `state/version/attempt/lease_until/type/payload/result/error`，避免内部租约凭据外泄。

---

## 4. v1.1 新增：作业队列 `/v1/jobs`

长任务（仿真 / 翻译 / 全文解析 / 导出 / 耐力长跑）**一律异步**，主请求只返回 `job_id`，不阻塞。

| 端点 | 方法 | 说明 |
|---|---|---|
| `/v1/jobs` | POST | `{kind, params, run_id?, priority?}` → `{job_id, state:"queued"}` |
| `/v1/jobs/{id}` | GET | 详情：`state/progress/checkpoint/cancel_requested/worker_id` |
| `/v1/jobs/{id}/progress` | GET | 轻量进度（`{progress:0..1, stage, message, updated_at}`） |
| `/v1/jobs/{id}/cancel` | POST | **协作式取消**，幂等；worker 在 checkpoint 边界退出并释放资源 |
| `/v1/jobs/{id}/resume` | POST | 从最后一次 checkpoint 续跑（失败/取消/中断均可） |
| `/v1/jobs/{id}/events` | GET | 可选的作业级 SSE（复用 run 事件通道，发 `job.progress`） |
| `/v1/jobs/dead-letters` | GET | 死信列表 |
| `/v1/jobs/dead-letters/{id}/replay` | POST | **人工重放入口**（须 `roles` 含 `operator`）；写审计 |

**job 状态**：`queued -> running -> (succeeded | failed | cancelled)`，`failed` 且 `attempt >= max_attempts` → 死信。
**progress 口径（修订 r1，A5 S3）**：`progress` 为 `0..1` 浮点（不是 0..100），单调递增；`eta_seconds` 为**整数秒**，`null` 表示无法估算；缺省 `stage`/`message` 为空串。`job.progress` 事件 payload 与 `GET progress` 响应字段一一对应。
**可续跑**：worker 周期性把 `job_cursor_json`（续跑游标，含游标位置、`input_hash`、`producer_version`）落 DB（生产：Postgres；本地/CI：SQLite，**明确标注非生产路径**）。续跑时校验 `input_hash` 一致，否则拒绝并提示重建。命名上与 LangGraph `checkpoints` 表明确区分（A1 建议项 4）。
**资源释放（修订 r1/r2，A4 B1 阻断项）**：长任务在**独立子进程 + 独立进程组**中执行（POSIX `start_new_session=True` / `os.killpg`；Windows `CREATE_NEW_PROCESS_GROUP` + `taskkill /T /F`），取消走「协作式 cancel 标志 → 宽限期 → 进程组 terminate → 仍存活则 kill → `join` 确认回收」。**禁止用裸线程 + `join(timeout)`**（线程无法强制终止，超时必然留僵尸，契约 §4 原文已修正）。
- `cancel_grace_seconds`（`SCILOOP_CANCEL_GRACE`）默认 **30s**；`join_timeout_seconds` 默认 **5s**；`kill_wait_seconds` 默认 **5s**。`SIGKILL` 后 5s 仍未回收即告警并保留 `job.state=cancelling`，待 reaper 兜底。
- 取消后 worker 必须：退出执行体、注销心跳、释放任务租约、把 job 置 `cancelled`、确认子进程已回收（`proc.is_alive() == False` 且 `proc.exitcode is not None`）。
- **僵尸巡检（DoD）**：reaper 每 10s 扫描 `workers` 表，`last_seen` 超 3 个心跳周期且 `active=1` → 标记 `orphan`，触发进程组回收与租约回收；`/healthz` 上报 `orphan_workers` 与 `zombie_children` 两个计数，非 0 即告警。不留僵尸容器/进程。
**租约（修订 r1，A4 B2）**：短任务租约 30s；长任务/仿真类租约默认 **300s**（书生 `intern-s2` 实测单次 120s、超时上限 180s，30s 租约会被误判心跳中断），worker 心跳间隔 ≤ `lease/3`（默认 60s）。租约参数可按任务类型覆盖。

---

## 5. v1.1 新增：领域服务（KB / 文献 / 引用 / 导出 / 记忆 / 插件）

### 5.1 KB `/v1/kb`
`POST/GET /v1/kb/collections`、`GET/PATCH/DELETE /v1/kb/collections/{id}`、`POST/GET /v1/kb/items`、`GET/PATCH/DELETE /v1/kb/items/{id}`、`GET /v1/kb/items/{id}/versions`、`POST /v1/kb/items/{id}/versions/{v}/restore`、`GET/PUT /v1/kb/permissions`。
- 分科目库（`field`）、库间默认隔离；跨库检索必须显式传 `collection_ids`
- 每次写入生成新 version，version 单调递增；权限 `private|team|public` + 租户隔离

### 5.2 文献 `/v1/literature`
`POST /v1/literature/works`（从 connector 记录入库，字段含 `doi/source_id/license/fetched_at/canonical_url`）、`GET /v1/literature/works/{id}`、`POST /v1/literature/works/merge`（DOI 归一 + 版本合并）。
**红线**：不接受手工自由文本条目；译文不入库为引用源。

### 5.3 引用 `/v1/citations`
`POST /v1/citations/render`（`{style, work_ids, locale}` → 渲染结果，支持 GB/T 7714-2015 / APA7 / IEEE / Nature / Vancouver / Chicago / ACS / Elsevier）、`POST /v1/citations/resolve`（模糊线索 → 候选）、`GET /v1/citations/styles`。
渲染只消费 `works` 表记录，返回 `citation.resolved` SSE 事件。

### 5.4 导出 `/v1/exports`
`POST /v1/exports`（`{format: docx|pdf|latex|submission_pack|markdown, target}` → 异步 `job_id`）、`GET /v1/exports/{job_id}`。导出一律走作业队列。

### 5.5 记忆 `/v1/memory`（修订 r1，A7 会签要求）
`PUT /v1/memory/{namespace}/{key}`、`GET`、`DELETE`、`GET /v1/memory/{namespace}`（列表）。
- 命名空间：`user` / `project` / `thread` 三级，唯一键 `(tenant_id, namespace, ns_id, key)`
- **记忆类型与状态**：`memory_type ∈ preference|constraint|rejected|finding`（A7 四类）；`status ∈ candidate|verified|rejected|superseded`。只写「稳定且被验证」的内容，`candidate → verified` 的判定规则由 A7 定义。
- **查重与冲突**：`content_hash = sha256(规范化 JSON(value_json))`；同 key 同 hash → 幂等返回既有；同 key 不同 hash → `409 CONFLICT`（**禁止静默覆盖**）；人工裁决后走 `supersede()` 保留旧条并置 `superseded`。
- TTL：`expires_at` **可空**；thread 级默认短 TTL，`user` / `project` 长期记忆默认 NULL 不过期。惰性删除 + 定期 `cleanup_expired`（只删非空且已过期的）。
- 隐私：`sensitivity ∈ public|internal|sensitive`（**仅用于脱敏**），`sensitive` 读取时按字段脱敏（邮箱/手机号/密钥类/受试者标识/地理坐标），写入前 scrub。
- **合规红线 5 · 受限库（强制）**：涉及人类受试/田野数据（判定：`consent_status != not_required`，或 value 命中 subject/interview/field/consent/ethics 相关键）且 `ethics_approval_id` 为空或 `consent_status ∈ {partial, missing}` → **强制 `restricted=1`，调用方不可覆盖**。`restricted=1` 的条目：`get` 返回 `None`、`list_namespace` 不列出、`iter_for_context` 不返回、**不得被检索进稿件**（A7 `build_context` 二次过滤）；拦截写审计 `memory.restricted_blocked`。**脱敏不等于放行**：脱敏只作用于 `sensitivity=sensitive` 的可读字段，受限条目整条阻断。
- **schema 归属**：`value_json` 子 schema 与枚举语义的唯一来源是 `docs/contracts/memory.md`（A7 提供并签署）；A3 透明存取、不解释、不发明新字段。字段清单见 §7.1。

### 5.6 插件 `/v1/plugins`（RQ-14）
`POST /v1/plugins/manifests`（注册/更新，校验必填字段）、`GET /v1/plugins`、`POST /v1/plugins/import-openapi`（spec → 工具 schema + 自动风险分级）、`POST /v1/plugins/{id}/invoke`（运行时：出网白名单 + 限流 + 熔断 + `high` 风险强制 HITL）、`DELETE /v1/plugins/{id}`（热插拔）。
manifest 必填：`id,name,version,author,entry,permissions,data_policy,risk_level,rate_limit`。

---

## 6. v1.1 新增 SSE 事件类型（**仅追加，不改 v1 语义**）

**payload 字段规范（A5 S8 定稿）**：`必填` = 每次必带；`可选` = 可省略，缺省值在「默认」列；`枚举` 用 `|` 分隔。所有事件仍必须带 `event_id / run_id / ts / node / payload` 五字段（v1 不变量，类型：`int / str / ISO8601 / str / object`）。

| 事件 | 触发 | 字段 | 必填 | 类型 / 枚举 | 默认 |
|---|---|---|---|---|---|
| `stage.changed` | 九阶段状态机切换 | `from_stage` | 是 | str\|null | — |
| | | `to_stage` | 是 | str（**未冻结，见 §6.1**） | — |
| | | `gate` | 否 | str\|null（`passed\|failed\|rollback` 候选值，未冻结） | null |
| | | `reason` | 否 | str（**结果码，非 A1 hitl_gate 四类触发条件**） | `""` |
| `job.progress` | 长任务进度 | `job_id` | 是 | str | — |
| | | `progress` | 是 | float 0..1，单调不减 | — |
| | | `stage` | 否 | str | `""` |
| | | `message` | 否 | str | `""` |
| | | `eta_seconds` | 否 | int\|null，整数秒 | null |
| `citation.resolved` | 引用解析/渲染完成 | `work_id` | 是 | str | — |
| | | `style` | 是 | str（§5.3 八种之一） | — |
| | | `rendered` | 是 | str | — |
| | | `confidence` | 否 | float 0..1 | 1.0 |
| | | `retracted` | 否 | bool | false |
| `format.issue` | 格式校验发现问题 | `severity` | 是 | `info\|warning\|error` | — |
| | | `location` | 是 | str（章节/段落/行） | — |
| | | `code` | 是 | str | — |
| | | `suggestion` | 否 | str | `""` |
| `task.state` | 任务状态迁移 | `task_id` | 是 | str | — |
| | | `from` | 是 | str\|null（§3 状态枚举） | — |
| | | `to` | 是 | str（§3 状态枚举） | — |
| | | `attempt` | 否 | int ≥0 | 0 |
| `audit.recorded` | 敏感操作落审计 | `action` | 是 | str（`task.reassign` 等，§2.3/§3/§4） | — |
| | | `target_type` | 是 | str | — |
| | | `target_id` | 是 | str | — |
| | | `actor` | 是 | str | — |

### 6.1 未冻结项的容错约定（A1 增量同步，A5 必读）

`stage.changed` 的 `to_stage` / `gate` / `reason` 取值**在 `docs/contracts/state.md` v2 冻结前不得视为枚举**（A1 根因：提示词包 §12 要求六份契约，当前 worktree 仅落地 api.md）。A5 必须：
1. 以**原始字符串**渲染，不写 `switch` 穷举、不对未知值抛错；
2. 未知值走 fallback 文案 + 上报 `format.issue`（`severity=warning`），不阻塞主流程；
3. `reason` 是**结果码**，不是 A1 `hitl_gate` 的四类触发条件（超预算/高风险计算/低置信度/需人工给领域约束），不要用它决定 HITL 卡片显隐。
A1 已受权出 `state.md` v2（九阶段枚举 + gate id 集合 + reason 结果码 + ResearchBrief），冻结前由 A3 在 §9 广播。

---

## 7. 存储结构（**需 A1 会签 / A4 review**）

| 表 | 关键列 | 说明 |
|---|---|---|
| `runs` | `id, tenant_id, user_id, idempotency_key, status, state_json, version` | **只读投影**（`state_json` 由 checkpoints 投影，不是权威态） |
| `run_events` | `PRIMARY KEY (run_id, event_id), type, node, ts, payload_json, trace_id` | **联合主键保证 run 内 event_id 单调且不重复**；`event_seq` 表原子分配序号 |
| `checkpoints` | `PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id), parent_checkpoint_id, tenant_id, checkpoint_type, state_json, metadata_json, serializer_version, is_final, created_at` | **A1 会签前置条件 1**：`thread_id=run_id` 只是取值约定，不是主键设计；`state_json` 存完整 Checkpoint blob（`channel_values/channel_versions/versions_seen/v/ts/id`），不是拍平 SciState。生产路径 = Postgres，禁止内存/本地文件 |
| `checkpoint_writes` | `PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx), task_path, channel, type, value_json` | 承接 pending writes / resume 语义，与 PostgresSaver 对齐 |
| `event_seq` | `run_id PRIMARY KEY, last_event_id` | **A1 前置条件 2**：UPSERT…RETURNING 原子分配，替代 PG 下并发不安全的 `MAX+1` |
| `tasks` | `id, tenant_id, run_id, type, payload_json, state, version, attempt, worker_id, lease_token, lease_until, depends_on_json` | 乐观锁 + 租约 |
| `task_attempts` | `task_id, worker_id, started_at, ended_at, outcome` | 审计/排障 |
| `jobs` | `id, tenant_id, kind, state, progress, checkpoint_json, input_hash, cancel_requested, worker_id` | 长任务 |
| `dead_letters` | `id, tenant_id, ref_type, ref_id, payload_json, error, replayed_at` | 人工重放 |
| `audit_logs` | `id, tenant_id, action, actor, target, before_json, after_json, ts` | 改派/提权/审批 |
| `kb_collections / kb_items / kb_item_versions / kb_permissions` | — | 分科目 KB |
| `works / sources / citations` | — | 文献与引用 |
| `memory_items` | `tenant_id, namespace, ns_id, key, memory_type, status, value_json, content_hash, source_run_id, sensitivity, ethics_approval_id, consent_status, restricted, created_at, updated_at, expires_at` | **A7 最终字段集**，见 §7.1；唯一键 `(tenant_id,namespace,ns_id,key)` |

> 本地/CI 使用 SQLite（WAL + `BEGIN IMMEDIATE`）实现同等语义以便离线验证 DoD；**生产配置强制 Postgres 16 + Redis 7**，配置文件中 `SCILOOP_ENV=prod` 且后端为 sqlite 时启动即失败（fail-fast）。此设计由 A4 在 CR-A3-002 review。
> **A3 分工边界**：本节只声明 A3 提供的存储/API 契约；记忆 `value_json` 子 schema 与枚举语义由 A7 在 `docs/contracts/memory.md` 定义并签署，A3 不改该文件、不解释字段、不发明新字段。

### 7.1 与 A7 记忆 schema 对齐表（A7 签署，A3 消费 · 修订 r1 补齐）

| 字段 | 类型 / 可空 | 语义 | 来源 |
|---|---|---|---|
| `tenant_id` | TEXT NOT NULL | 租户隔离 | A3 + A7 |
| `namespace` | enum user/project/thread NOT NULL | 三级命名空间 | A7 §5 |
| `ns_id` | TEXT NOT NULL | 归属 id；thread 时恰等于 run_id | A7 §5 |
| `key` | TEXT NOT NULL | 稳定事实键（去重依据） | A7 §5 |
| `memory_type` | enum preference/constraint/rejected/finding NOT NULL | 记忆类型 | memory.md §3（A3 草案，待 A7 会签） |
| `status` | enum candidate/verified/rejected/superseded NOT NULL | 只写稳定且被验证的内容 | memory.md §3（A3 草案） |
| `value_json` | TEXT NOT NULL | 子 schema 由 A7 定义，A3 透明存取 | **memory.md** |
| `content_hash` | TEXT NOT NULL | sha256(规范化 JSON(value_json))，查重与冲突检测 | A3 + A7 S3 |
| `source_run_id` | TEXT NOT NULL | **溯源**：产生该记忆的 run（区别于 ns_id 的归属语义） | A7 §5 |
| `sensitivity` | enum public/internal/sensitive NOT NULL | **仅用于脱敏**，不决定是否放行 | A3 + A7 |
| `ethics_approval_id` | TEXT NULL | 伦理批件号 | 合规红线 5 |
| `consent_status` | enum not_required/obtained/partial/missing/waived NOT NULL | 知情同意状态 | 合规红线 5 |
| `restricted` | INTEGER NOT NULL DEFAULT 0 | **true = 全出口过滤**，不得检索进稿件 | 合规红线 5 / A7 B2 |
| `created_at` / `updated_at` | TEXT NOT NULL | 时间戳 | A3 |
| `expires_at` | TEXT **NULL** | TTL；thread 短 TTL，user/project 默认 NULL 不过期 | A3 + A7 |

**约束**：`UNIQUE (tenant_id, namespace, ns_id, key)`；索引 `(tenant_id,namespace,ns_id,expires_at)` 与 `(tenant_id,memory_type,restricted)`。
**合规强制**：`consent_status != not_required` 且（`ethics_approval_id` 为空或 `consent_status ∈ {partial, missing}`）→ `restricted=1` 强制，调用方不可覆盖；受限条目 `get` 返回 None、列表不列出、`iter_for_context` 不返回，并写审计 `memory.restricted_blocked`。

---

## 8. CR 变更请求登记（COPY 到 `docs/contracts/CHANGE_REQUESTS.md` 由 P0 归档）

### CR-A3-001 · 追加任务服务与作业队列端点
- 提出方：A3 · platform-backend
- 想改什么：新增 `/v1/tasks/*`、`/v1/jobs/*`（v1 无此能力）
- 兼容性：**仅新增**，不触碰冻结 v1
- 影响面：A5（前端任务/进度面板）、A9（集成测试）、A10（运维指标）
- 需要谁签字：A1（状态契约）、A4（资源）
- 状态：已广播，待 A1 会签

### CR-A3-002 · 事件存储与 checkpoint 的生产/本地双后端
- 提出方：A3 · platform-backend
- 想改什么：`run_events` 与 `checkpoints` 落 Postgres；本地 CI 用 SQLite 等价实现
- 兼容性：仅新增存储实现，不改 v1 接口
- 影响面：A1（checkpoint 兼容性）、A4（部署：PG 连接数 = 沙箱并发 ×2、Redis Stream MAXLEN）
- 需要谁签字：A1 + A4
- 状态：已广播，待 review

### CR-A3-003 · 追加 6 种 SSE 事件类型
- 提出方：A3 · platform-backend
- 想改什么：新增 `stage.changed` 等 6 类事件，五字段结构不变
- 兼容性：仅新增类型，前端按 v1 事件类型分支的 default 分支应忽略未知类型
- 影响面：A5（渲染分支）、A9/A10
- 需要谁签字：A5 确认
- 状态：**A5 已确认**（APPROVE_WITH_COMMENTS，见 §9）

### CR-A3-004 · 四方评审修订汇总（r1/r2）
- 提出方：A3 · platform-backend（由 A1/A4/A5/A7 评审意见驱动）
- 兼容性：**仅新增/澄清/勘误**，冻结 v1 语义零改动
- 内容清单：
  | # | 来源 | 修订 |
  |---|---|---|
  | 1 | A5 S1 | §1 引文勘误 `POST /v1/runs -> {run_id}`，附勘误记录 |
  | 2 | A5 S2 | §0.2 补齐 SSE ticket 定义（原 §4.3 悬空引用） |
  | 3 | A5 S3 | §4 progress 统一 `0..1` + `eta_seconds` 整数秒/null |
  | 4 | A5 S4 | §2.3 patch 改 JSON Merge Patch、request_id 生成规则 |
  | 5 | A5 S5 | §2.3/§2.4 驳回理由落点 `hitl_rejections` |
  | 6 | A5 S6 | §3 任务列表不返回 `lease_token` 等敏感租约字段 |
  | 7 | A5 S7 | §10 CI 增加 SSE 五字段与事件常量一致性断言 |
  | 8 | A1 B1 | §7 `checkpoints` 复合主键 + `checkpoint_writes` + 完整 blob |
  | 9 | A1 B2 | `event_seq` 原子分配 + PG advisory lock |
  | 10 | A1 B3 | §2.2 去重键改 `(run_id,event_id)` 复合键 |
  | 11 | A1 B4 | config fail-closed（env 缺失/staging 一律按生产拒绝） |
  | 12 | A4 B1 | §4 长任务独立进程组取消 + 僵尸巡检（禁裸线程） |
  | 13 | A4 B2 | §3 长任务租约 300s + SSE ticket 长任务 ttl 上限 10h |
  | 14 | A4 B3 | §2.2 持久化分层 + 分档保留 + 128MiB/8GiB 磁盘护栏 |
  | 15 | A4 R1 | §2.2 Redis 裁剪不触发 410；§2.7 新增历史回放端点 |
  | 16 | A7 B1/B2/B3 | §5.5/§7.1 记忆最终字段集 + 合规红线 5 `restricted` 整条阻断 |
- 影响面（已按真实角色更正）：A5（前端 SSE 渲染）、A9（任务分发与编排引擎）、A7（检索契约 / 记忆 schema 会签）、A1（state.md）、P0（勘误裁决）；**原「A9 集成用例 / A10 部署变量」署名作废**
- 需要谁签字：A1（存储）+ A4（资源）+ A5（前端）+ A7（记忆 schema）
- 状态：**先改契约并已二次广播 A5/A9/A10，再改代码**（符合协作义务）；四方会签见 §9

---

### CR-A3-005 · 410 GONE 语义边界（**待 P0 裁决，未启用**）
- 提出方：A1（增量同步提出契约风险）
- 想改什么：明确「Redis 缓存裁剪不触发 410，权威日志回退续推」是否构成 v1 语义变更
- 兼容性：**争议点**。A3 主张这是「仅澄清 + 新增 §2.7 回放端点」，v1 的「410 = 游标过期需重建」未变
- **裁决前的实现约束**：保持 v1 原语义（游标早于权威窗口即 410），**不启用**「服务端自动续订最新 event_id」；回放快照必须取自 Checkpointer 而非 `runs.state_json`（只读投影）
- 需要谁签字：P0 裁决 + A1/A5/A4 会签 + 先广播
- 状态：**待 P0 裁决，A3 不擅自启用**

---

## 9. 广播记录

| 时间 | 渠道 | 对象 | 内容 |
|---|---|---|---|
| 2026-11-06 00:05 | 项目留言 `msg_04be2638a9ab4223afb3e3ffa97ad83f` + 团队消息 | **@所有人 / A5 / A9 / A10** | CR-A3-001~003 全文 + 契约 v1.1 路径 |
| 2026-11-06 00:1x | 团队消息 | A1 | 请会签 §7 存储结构与 checkpoint 兼容性 |
| 2026-11-06 00:1x | 团队消息 | A4 | 请 review 资源/部署（PG 连接数、Redis MAXLEN、长任务取消资源释放） |
| 2026-11-06 00:1x | 团队消息 | A7 | 请确认 §7.1 记忆 schema 对齐表 |
| 2026-11-06 00:3x | 项目留言 + **A5 直接 DM** + A9/A10 | **A5 / A9 / A10** | **r1/r2 二次广播**（A5 复核要求）：CR-A3-004 全部 16 项修订、§0.2 SSE ticket 定义、§2.7 回放端点、§6 事件 payload 必填/类型/枚举、§6.1 未冻结项容错、410 重建流程与水位重设、progress 口径、patch/request_id 定稿 |
| 2026-11-06 00:3x | 团队消息 | A1 / A4 / A7 | 四方评审回复与会签请求；A1 授权补签 CR-A3-001 与立项 state.md v2 |

### 9.1 会签状态（**整体作废，仅存档**）

> 下表四方结论均来自本任务内部模拟评审智能体，**不是项目真实 A1/A4/A5/A7 会签**，不得写入共享根 `docs/WORKLOG.md` 或作为 CR 放行依据。真实会签须由共享根各角色另行出具，见 §11。

| 角色（模拟） | 结论（作废） | 关键意见（技术内容保留参考） |
|---|---|---|
| A1 架构师 | 前置条件关闭后复核中（初轮 BLOCK → 4 项已修） | checkpoints 复合主键、event_seq 原子分配、复合去重键、fail-closed |
| A4 DevOps | APPROVE_WITH_COMMENTS（B1/B2/B3 已修） | 进程组取消、长任务租约 300s、128MiB/8GiB 磁盘护栏、MAXLEN 10 万 |
| A5 前端 | APPROVE_WITH_COMMENTS（r1 增量复核已并入） | SSE ticket 定义、410 回放水位、逐 token 逐帧、progress 口径、未冻结项容错 |
| A7 数据 | 初轮 BLOCK → 补齐 `restricted` 后转 APPROVE（实现体同步中） | 合规红线 5 是整条阻断而非脱敏放行 |

---

## 10. 冻结契约一致性校验（CI）

`apps/api/tests/test_openapi_contract.py` 断言：
1. v1 的 5 个端点方法与路径全部存在于生成的 OpenAPI；
2. v1 的 9 种事件类型在本文档 §1 与 `apps/api/events.py` 的 `V1_EVENT_TYPES` 常量中**逐字一一对应**（A5 S7）；
3. 每个事件的五字段 `event_id/run_id/ts/node/payload` 在 `EventBus.append()` 产物中齐全且类型正确（A5 S7）；
4. `GET /v1/runs/{id}/events` 的 `Last-Event-ID` 参数存在；
5. 所有新增端点在本文档有对应条目（防止「偷偷加接口」）；
6. §1 引文块与 COMMON 冻结基线逐字一致（防抄写漂移，A5 S1）。


---

## 11. 与共享根真实契约对齐（2026-11-06 勘误新增）

> 共享根：`D://workbuddy2//2026-11-05-23-57-36//sciagent`（各角色真实落位处，WORKLOG 在 `docs/WORKLOG.md`）。
> 本节是 A3 对接其它真实 AI 的**唯一权威清单**；与本文 r1/r2/r3 的模拟会签冲突时，以本节为准。

### 11.1 真实角色与代号对照

| 代号 | 真实角色 | 真实产物（共享根 / 各自任务目录） | 本文曾误标为 |
|---|---|---|---|
| A1 | Agent 架构师 | `agent/state.py`、`docs/contracts/state.md`、`graph.md`、`roster.yaml`、13 篇 ADR | 模拟评审 a1-architect |
| A2 | AI 工程师（节点/Prompt/工具） | 18 个节点、R0–R9 角色卡、tools 契约、MCP 出口 | 未涉及 |
| A3 | 平台后端（本任务） | `apps/api/`、`kb/service/`、`kb/memory/`、`plugins/`、`infra/db/migrations/`、`docs/contracts/api.md` | — |
| A4 | DevOps / Sandbox | 沙箱、runbook、部署配置 | 模拟评审 a4-devops |
| A5 | 前端 | `apps/web/` | 模拟评审 a5-frontend |
| A7 | 数据 / 上下文 | `connectors/`、`data/`、`kb/index/`、`cite/`、`docs/contracts/retrieval.md`（**检索契约**）、`docs/a7-interfaces.md` | 模拟评审 a7-data / impl-a7-retrieval |
| A9 | **任务分发与编排引擎** | `agent/orchestrator/`、`docs/contracts/dispatch.md`、`README.md` | 模拟评审 a9-integration（误标「集成/契约测试」） |
| R9 | 仲裁者 | `roster.yaml` 中 arbiter 角色 | — |
| A10 | **不存在**（A9 README 的「@A10 前端」为笔误） | — | 模拟评审 a10-sre（误标「运维/可观测」） |

### 11.2 A1 `state.md` → A3 checkpoint 同步项（A1 WORKLOG 00:38 点名 @A3）

A1 已冻结 `docs/contracts/state.md`，要求 A3 同步：

1. **SciState 4 个新增通道**：`hitl_required`（单写，节点主动要求 HITL；未声明会在 checkpoint 中丢失）、`pending_collab`、`insufficient_evidence`、`format_report`。A3 的 `checkpoints.state_json` / Checkpoint blob 必须保存**完整 `channel_values`**，不得按白名单裁剪或拍平；`runs.state_json` 仅作只读投影。
2. **`ToolLedger` 主键由 `key` 改为 `(run_id, key)`**；旧库自动迁移为 `calls_legacy_v1`。A3 须在迁移中提供该表与兼容处理。
3. **合并型通道读侧跳过 `__overwritten__`**（`merge_map` / `keep_highest_version` 留痕键），A3 的 `GET state` 投影不得把它当业务字段返回。
4. `gates_passed` 为 `dict[stage, GateResult]`（§2.4 已勘误）；`worker_results` 是事件溯源唯一事实源，`tasks` 只是推导视图。

### 11.3 A9 `dispatch.md` → A3 `/v1/tasks` 对接项（A9 README §6 标注「待 A3 落地」）

A9 的 `Task`（`agent/orchestrator/models.py`）与 A3 `tasks` 表存在字段/状态差异，A3 提供 `apps/api/services/dispatch_adapter.py` 做双向映射，不改动 A9 代码：

| A9 dispatch.md | A3 `/v1/tasks` | 处理 |
|---|---|---|
| `task_id`（12 位 hex） | `task_uid` | 映射为同一 ID，API 同时返回 `task_id` 别名 |
| `kind`（11 种 TaskKind） | `type` | 同名映射；A3 的 `LONG_JOB_KINDS` 属作业队列，不混用 |
| `status`：pending/ready/**dispatched**/**running**/completed/failed/blocked/cancelled/**arbitration** | `state`：pending/ready/running/done/failed/blocked/cancelled | `dispatched`→`ready`（已派发待领取）、`arbitration`→`blocked` 并写 `blocked_reason`、`completed`→`done` |
| `blocked_reason`（必填，禁止「无法分配」） | 无强校验 | A3 `block()` 强制非空，写入审计 |
| `assignee` | `worker_id` | 映射 |
| `depends_on[]` | `task_deps` 表 | DAG 原子校验，同语义 |
| `budget` / `priority` / `artifacts[]` / `trace[]` / `root_id` / `parent_id` / `rq` | 缺列 | A3 迁移补列，字段语义以 A9 `models.py` 为准 |
| **资源级租约** `Lease`（doc_id/claim_id/block_id/kb_entry_id，`acquire/heartbeat/release/reap_expired`） | **任务级租约** `lease_token`/`lease_until` | 两套并存：A9 管资源互斥、A3 管任务领取互斥；A3 不在 `/v1/tasks` 里重复实现资源锁 |

### 11.4 A7 `retrieval.md` → A3 边界

- 真实 A7 的 `docs/contracts/retrieval.md` v1.0 是**检索契约**：Record/Work/Doc/KB/Context、11 源连接器、DOI 归一、混合检索（min_score=0.48）、语义三态、上下文装配。**不含 `memory_items` 表**。
- A3 的 `docs/contracts/memory.md` 是**记忆存储草案**（16 业务列、受限库 `restricted=1` 整条阻断），待真实 A7 会签；A3 不修改共享根的 `retrieval.md`。
- A3 的 `/v1/literature/works` 字段须与 A7 `Work`（`doi/source_id/license/fetched_at/canonical_url`）对齐；`POST /v1/citations/render` 的 9 种 CSL 样式与 A7 `cite/csl/renderer.py` 的 `list_styles()` 对齐。

### 11.5 待真实角色确认（已写入共享根 `docs/a3-interfaces.md`）

1. @A1：确认 A3 checkpoint 通道保全与 `ToolLedger (run_id,key)` 迁移实现。
2. @A9：确认 `dispatch_adapter.py` 的状态映射与「任务级/资源级租约并存」口径。
3. @A7：会签 `memory.md`；确认 `/v1/literature/works` 与 `Work` 字段、CSL 样式清单。
4. @A5：确认 SSE 事件 `type` 字段位置与 `gates_passed` 为字典后的前端渲染。
5. @P0：为本文 r1/r2/r3 的模拟会签补正式裁决记录。
