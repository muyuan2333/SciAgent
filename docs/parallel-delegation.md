# 多 Agent 并行委派（fan-out / fan-in）

## 一句话

**把一个目标同时派给多个 Agent，各自独立跑，全部结束后汇总。** 并行的是 Agent
**之间**的调用，不是 DAG **内部**的节点——后者仍是顺序执行，原因见 §4。

## 1. 能跑多快（实测，不是估算）

三路都是真实 A2A 调用，各自回到本机编排引擎跑完整 DAG（检索 → 装配 → 写作 → 产物）：

```
3 路并发：并发耗时 10,591ms | 逐个跑需 24,669ms | 节省 57%
  W1·单细胞     ok  5,848ms   2,526 字
  W2·蛋白结构   ok 10,590ms   4,371 字
  W3·肠道菌群   ok  8,231ms   2,849 字
```

关键不是那个 57%，而是**总耗时约等于最慢那一路（10.6s），而不是三路之和**。
并行有没有真的发生，看这个关系就够了。

两路版本同理：13,883ms（其中 13,865ms 和 9,749ms 两路并行完成）。

## 2. 怎么用

### 接口

```bash
POST /v1/agents/fanout
{
  "targets": [
    {"plugin_id": "a2a.worker1", "tool": "builtin.lit-map",
     "params": {"text": "单细胞多组学在肿瘤微环境中的应用"}, "label": "单细胞"},
    {"plugin_id": "a2a.worker2", "tool": "builtin.lit-map",
     "params": {"text": "AI 辅助蛋白质结构预测的可靠性"}, "label": "蛋白结构"}
  ],
  "max_concurrency": 2,
  "timeout_seconds": 300,
  "run_id": "run_xxx"          // 可选：给了就把过程事件投到这个 run 的事件流
}
```

返回：

```json
{
  "ok": true,
  "summary": {"total": 3, "succeeded": 3, "failed": 0,
              "concurrency": 3, "elapsed_ms": 10591, "serial_baseline_ms": 24669},
  "results": [{"label": "单细胞", "plugin_id": "a2a.worker1", "ok": true,
               "elapsed_ms": 5848, "chars": 2526, "text": "…",
               "state": "completed", "task_id": "task_…"}],
  "joined_text": "## 单细胞\n…\n\n## 蛋白结构\n…"
}
```

* `serial_baseline_ms` 是各路耗时的**加总**，用来对比「如果不并行要多久」；
* `joined_text` 按路标分段拼好，可直接当汇总结果用；
* `ok` 只在**全部**成功时为 true；部分失败时每路的 `error` / `message` 各自给出。

### 界面

聊天框下方 **「并行」** 按钮 → 选 Agent、填目标、设并发度 → 发起。
结果区会画两条对比条（并行 vs 逐个），并给出节省比例——收益是可见的。

### 极限值

| 项 | 值 | 原因 |
|---|---|---|
| 最多路数 | 16 | 再多汇总结果没人看，且对端可能被限流 |
| 并发上限 | 8 | 超过这个数本地拿不到收益，只是把对端打满 |
| 单批超时 | 1–3600s，默认 120 | 见 §5 关于超时的诚实说明 |

## 3. 为什么这里能安全并发

每一路是一次**独立的插件调用**：A2A 走 HTTP、MCP 走子进程、openapi 走 HTTP。
它们**不共享任何 Python 对象**。每路结果写进 `results[i]` 这个预分配数组的**不同下标**，
主线程只做 fan-in，不存在「两个线程写同一个 dict」。

这就是它和 DAG 内部并行的根本区别。

## 4. 为什么 DAG 内部还是串行

`graph.py:92` 是 `for index, task in enumerate(order, 1)`。所有节点共享同一个
`RunContext`（`evidence` / `results` / `citations` / `artifacts` …），并发就是无锁写，
后完成的节点会覆盖先完成的。

要改成并行，前置条件是：

1. 给每个 state 通道定义 **reducer**（合并策略：list 用 extend、dict 用 merge、
   标量用 last-write-wins）；
2. 事件 id 的分配要并发安全（现在靠 `event_seq` 表 + 单写者）；
3. `_summarize` 之类「读全量再算」的函数要改成可增量合并。

这三件事都要动已经冻结的 state 契约（A1 的 `docs/contracts/state.md`），
是架构变更，不是加功能。**本模块不碰这块。**

## 5. 边界（诚实标注）

1. **超时杀不掉线程。** `concurrent.futures` 没有强制终止能力。批次超时后我们只是
   不再等，把未完成的路标成 `TIMEOUT` 并立即返回；那些线程会继续跑到自己的 HTTP
   超时为止（有界，不是泄漏）。所以「返回」比「真正停止」早。
2. **MCP stdio 并发收益有限。** `StdioMCPClient` 是单进程 + 一把请求锁，
   同时调同一个 MCP server 的多路会**串行化**。真并行需要按路起独立进程，
   代价是冷启动（npx 首次下载）。A2A 走 HTTP 无此问题。
3. **A2A 客户端仍是轮询。** 每路 `message/send` 后按 `poll` 间隔查 `tasks/get`，
   轮询本身有粒度损耗（并发 3 路实测已摊到毫秒级，可忽略）。
4. **不重试。** 某路失败就是失败，不会自动重试——重试策略由调用方决定
   （远端任务的 `taskId` 会带在 `results[].task_id` 里，可以自行 `tasks/get` 续查）。
5. **结果不做语义合并。** `joined_text` 只是按路标分段拼接，不判断三路结论是否冲突。
   真要做「交叉验证后择一」，得接冲突仲裁（`Blackboard.put_position` + `Arbiter`），
   那是编排层的事，不在这里。

## 6. 事件投影（零新增事件类型）

事件类型表是冻结契约，这里不新增，复用既有三类，靠 `a3.fanout` 节点前缀区分：

```
stage.changed  node=a3.fanout        status=started  targets=2 并发=2
tool.call      node=a3.fanout.甲      a2a.worker1:builtin.lit-map
tool.call      node=a3.fanout.乙      a2a.worker2:builtin.lit-map
tool.result    node=a3.fanout.甲      ok=True 13865ms 4095字
tool.result    node=a3.fanout.乙      ok=True  9749ms 4104字
stage.changed  node=a3.fanout        status=joined  并发=2 ok=2
```

`EventTimeline` 本来就能渲染 `tool.call` / `tool.result`，所以前端不需要为新类型改渲染。

## 7. 代码位置

| 文件 | 职责 |
|---|---|
| `apps/api/fanout.py` | 并发执行 + 汇总 + 事件投影（不依赖 fastapi） |
| `apps/api/routes/agents.py` | `POST /v1/agents/fanout` |
| `apps/web/src/components/FanoutPanel.tsx` | 界面（含并行 vs 串行的对比条） |
| `apps/api/tests/test_fanout.py` | 22 项：真并行、并发度、失败隔离、超时、事件、真 HTTP 回环 |
