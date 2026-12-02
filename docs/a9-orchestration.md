# A9 编排引擎接入说明

> owner: `A3 · 平台后端` ｜ 代码：`apps/api/orchestration/` ｜ 来源：共享根 `agent/orchestrator/`（vendor）

## 1. 分层

```
apps/api/orchestration/
├── vendor/            A9 原样副本（2,418 行，逐字不改）
│   ├── models.py      Task / TaskKind / TaskStatus / DecisionRecord / WorkerProfile …
│   ├── registry.py    角色能力注册表（roster.yaml 驱动，10 个角色）
│   ├── dispatcher.py  加权打分派发 + 可解释 DecisionRecord
│   ├── supervisor.py  拆解（LLM 模式依赖书生 SDK；本仓库用离线模板）
│   ├── lease.py       资源级租约（doc/claim/block 互斥）
│   ├── blackboard.py  内容寻址产物存储 + 黑板
│   ├── arbiter.py     冲突仲裁
│   ├── degrade.py     6 级降级链
│   └── budget.py      预算与背压
├── context.py         RunContext（跨节点共享黑板）/ NodeResult / GraphResult
├── decompose.py       ★ 模型拆解适配：把仓库的 LLMClient 包成 A9 期望的 client（vendor 不改）
├── graph.py           ★ A3 补的图执行器（源工作区缺失这一层）
├── nodes.py           ★ A3 写的 8 个真节点 + 3 个诚实跳过位
├── executor.py        轮询 queued run → 拆解 → 落库 → 执行 → 终态
└── PROVENANCE.md      来源与同步纪律
```

**为什么要 vendor 而不是引用**：桌面端 PyInstaller 打包后没有 `sciagent` 这个工作区，
路径外挂会直接 ImportError。同步规则见 `PROVENANCE.md`：改 A9 逻辑回到共享根改，改完整体覆盖 `vendor/`。

## 2. 一次 run 的实际链路

```
POST /v1/runs          → runs.status = queued
  ↓ OrchestratorExecutor._loop（每 0.6s）
classify_intent        → research：继续往下；action：直接走「通用任务通道」（见 §2.1）
  ↓
 Supervisor/LLMSupervisor.decompose
                       → 有模型：模型拆 DAG；失败/未配模型：回落离线模板并按目标选
                         default / literature_review / experiment_analysis
  ↓ _prepare_tasks      → 「滚雪球」search 改判 extend；补 arbitrate 与 review 两个收尾节点
dispatch_adapter       → A9 Task → tasks 表列（ON CONFLICT 幂等）
  ↓ TaskGraph.run（拓扑序）
Dispatcher.dispatch    → 打分选角色，发 task.state(dispatched) + selection_reason
  ↓ HITL 闸门（compute 前置）
node_fn(task, ctx)     → 真干活，发 node.started / llm.delta / tool.call / tool.result / citation.resolved
  ↓
node.finished          → task 状态投影回 tasks 表
  ↓ 全部完成
run.finished           → runs.status = completed / failed / rejected
```

## 2.1 通用任务通道（动手请求不进 DAG）

**为什么需要**：这条链路只会做「检索 → 写综述」。用户说「在桌面上新建一个 Word 空文档」时，
goal 被当成研究主题，`search` 打 pubmed/arxiv/crossref 命中 0 条，`write` 只能写一篇
「n_evidence=0、缺乏证据」的综述——不是答得不好，是问错了链路。

```
classify_category(goal, brief)
  ├─ literature（文献分析）→ 上面的 DAG（默认，无法判定时也回落到这里）
  ├─ office（通用办公）    → run_action()：建 docx/xlsx/md/txt，落盘 + 登记产物
  └─ code（代码开发）      → run_action()：建 py/js/ts/java/go/… 代码文件
```

判定规则（`apps/api/orchestration/actions.py`）：
1. `brief.category`（前端分类按钮）显式指定 → 用户说了算；
2. 命中研究主题词（综述/文献/研究进展/检索/…）→ **literature**；
3. 代码标记（程序/代码/脚本/python/…）+ 动手语义（写/生成/修/重构/…）→ **code**。
   只有标记没有动手语义（「分析这段代码的性能」）仍归 literature，不会被写成一个 .py；
4. 带附件且无动作动词 → literature（是「读这份文档」，不是「操作文件」）；
5. 动作动词（新建/创建/生成/复制/整理…）+ 文件宾语或路径提示 → **office**；
6. 其余 → literature（保持既有行为，不把研究请求误执行成建文件）。

| 能力 | 落地 | 说明 |
|---|---|---|
| `.docx` | python-docx | `#`→标题、`-`→项目符号、`1.`→编号、`**粗体**`→真加粗 run |
| `.xlsx` | openpyxl | 按行/分隔符切列，最多 2000 行 |
| `.py/.js/.ts/…` | utf-8 直写 | 代码类走 `_CODE_PROMPT`，只出代码；未指明语言默认 Python |
| `.md/.txt/.csv/.json` | utf-8 直写 | —— |
| 新建文件夹 | `mkdir` | 同名自动 `(1)` |
| 复制上传文件 | `FileService` | 随 run 的文件直接拷到目标目录 |

安全边界（硬约束，不做成可配置）：
- 默认目录 = 桌面 / 下载 / 文档（注册表 `User Shell Folders`，兼容 OneDrive 重定向）；
- 显式绝对路径也拒绝 `C:\Windows`、`Program Files`、`ProgramData`、盘符根、`/etc` 等；
- **同名绝不覆盖**，只有 goal 里明确写「覆盖 / 替换」才替换；
- 模型不可用 / 超时 → 文件照建，但事件与 state 里如实写「正文未生成 + 原因」，不编内容。

## 3. 节点实现与诚实边界

| kind | 实现 | 无模型时 |
|---|---|---|
| `plan` | 模型生成英文检索式 + 子问题 | 原样用研究目标作为检索式，并提示命中率可能偏低 |
| `search` | 真打 PubMed / arXiv / Crossref，逐源上报命中与失败 | 同左（检索不依赖模型） |
| `read` | 从摘要提取 claim（**禁止引入摘要外事实**） | 不做语义提取，`claims=[]` 并写明原因 |
| `verify` | 四分类 entailment（supported/partial/unsupported/contradicted） | 降级为「元数据可核性」，`mode=metadata_only` |
| `compute` | 本地真统计：n / 可溯源率 / 置信度均值中位数 / 年份与来源分布 | 同左（纯计算） |
| `write` | 模型写正文，参考文献只放真实条目 | 模板化正文，数字全部来自 compute |
| `review` | 核对引用可溯源性 / 论断绑定 / 统计一致性 → `review_report.json` | 同左 |
| `cite` | 生成 BibTeX（key 冲突自动加后缀） | 同左 |
| `memory` | 写入知识库：`A9 自动入库` 集合，按 `source_ref` 去重，重跑不会重复入库 | 同左（不依赖模型） |
| `extend` | 滚雪球检索：取种子标题高频词做二次检索，新增 0 也如实上报 | 同左（不依赖模型） |
| `arbitrate` | 同一 DOI 多源元数据打架时，进 A9 `Blackboard` 留痕 → `Arbiter` 按置信度差额裁决；差额 < 0.15 自动升级 HITL | 同左（不依赖模型） |

模板与节点的对齐：`literature_review` 模板里那条「补充检索」的描述写着「滚雪球检索」，
执行器会把它改判为 `extend` 节点（否则它会拿同一检索式白跑一轮）。

`skipped` 节点会：① `node.finished` 里带 `skipped=true` 与 `skip_reason`；② 发一条 `format.issue`；
③ **不产生任何产物、不写任何结论**。这是硬约束——不能用编造内容冒充产出。

## 3.1 拆解模式

| 条件 | 行为 | 事件里的标注 |
|---|---|---|
| 配了模型且 `SCILOOP_DECOMPOSE` 未设或 `=llm` | `LLMSupervisor` 用模型拆 DAG | `stage.changed`(a9.supervisor) 的 `decompose: "llm"` |
| 未配模型 / `SCILOOP_DECOMPOSE=offline` | A9 离线模板 | `decompose: "offline"` |
| 模型返回非 JSON / kind 不在枚举 / 任务数 <2 或 >12 | 回落离线模板，并**带上真实原因** | `decompose: "offline"` + `decompose_error` + 一条 `format.issue` |

A9 的 `_decompose_llm` 依赖书生 SDK `intern_client`，本仓库用一个 shim 把它替换成自己的
OpenAI 兼容客户端（`decompose.py`），vendor 一行不改。两个容易踩的坑已处理：

1. vendor 的 `Supervisor.__init__` 里 `self.use_mock = use_mock or not api_key`，
   空 api_key 会被强制成 mock → 必须在子类里显式 `use_mock = False`。
2. `_decompose_llm` 自己 try/except 回落离线模板，**外层看不到异常** → 子类覆写
   `_decompose_offline` 打标记，否则会把回落结果误报成「模型拆解成功」。

## 4. 开关

| 变量 | 默认 | 说明 |
|---|---|---|
| `SCILOOP_ORCHESTRATOR` | `dev` 开，其余关 | `1` 强制启用 A9 执行器 |
| `SCILOOP_ORCH_HITL` | `1` | `0` 关闭 compute 前置人工闸门（压测/回归用） |
| `SCILOOP_HITL_TIMEOUT` | `900` | 等人工裁决的秒数，超时按拒绝处理并留痕 |
| `SCILOOP_ORCH_TICK` | `0.6` | 轮询 queued run 的间隔 |
| `SCILOOP_DECOMPOSE` | 自动 | `offline` 强制走离线模板；`llm` 强制模型拆解（无模型仍回落） |
| `SCILOOP_DEMO_EXECUTOR` | — | 显式设置时**不抢占**，保持演示执行器（兼容既有脚本/测试） |

`/healthz` 的 `checks.executor.mode` 返回 `a9-orchestrator` / `demo` / `none`，前端据此显示徽标。

## 5. 事件契约

**没有新增任何事件类型**，只用已冻结的 15 种（v1 的 9 种 + v1.1 的 6 种）。
区分执行器靠 `node` 前缀：A9 是 `a9.<kind>`，演示执行器是 `demo.<kind>`。

关键 payload：

```jsonc
// task.state（dispatched）——「为什么派给它」
{ "task_id": "...", "kind": "search", "state": "dispatched",
  "assignee": "data-context",
  "selection_reason": "综合评分 0.900，领先次优 ai-engineer-tool 0.200，完全匹配任务类型，低负载，低成本",
  "candidates": [ { "worker_id": "...", "total": 0.9, "eligible": true } ] }

// node.finished（跳过时）
{ "task_id": "...", "kind": "memory", "status": "skipped",
  "skipped": true, "skip_reason": "memory 节点在本仓库未接入实现（不产生任何结论，也不伪造产出）" }

// stage.changed（a9.supervisor，拆解完成）
{ "stage": "plan", "tasks": [...], "granularity": 0.86, "decompose": "llm",
  "decompose_error": "" }

// run.finished
{ "status": "completed", "executed": 7, "skipped": 0, "failed": 0, "blocked": 0,
  "references": 10, "artifacts": ["analysis.json","references.bib","review.md","review_report.json"],
  "llm_used": false, "blocked_reasons": {} }
```

## 6. 加一个新节点

1. 在 `nodes.py` 写 `def my_node(task: Any, ctx: RunContext) -> NodeResult`，只从 `ctx` 取输入、
   只往 `ctx` 写输出（节点之间不互相 import）。
2. 注册进 `NODES`。`roster.yaml` 里需要有角色声明该 `task_kinds`，否则派发会以
   「无可用 worker：没有注册的角色声明了 X 类能力」阻塞——这是**正确行为**，先补 roster。
3. 加一条测试，断言事件类型合法 + 无模型时的诚实降级行为。

## 7. 已知缺口

1. **拆解只有离线模板**：A9 的 LLM 拆解走书生 SDK `intern_client`（未安装）。要开需装 SDK + 配 key，
   并在 `Supervisor(use_mock=False)` 下验证 `_tasks_from_json`。
2. **DAG 顺序执行（有意为之）**：`TaskGraph` 的拓扑结构支持同层并发，但所有节点共享同一个
   `RunContext`——`search`/`extend` 会写 `ctx.evidence`，`read` 会推进 `read_cursor`。
   直接并发会变成无锁写同一份状态。要真正并行，得像 A1 `state.md` 那样给每个通道定义
   reducer（merge 语义），再按通道合并回主上下文；那是独立一步重构，不做假的「并行加速」。
3. **多 run 并发已具备**：执行器每个 run 一个线程，互不阻塞。
4. **`TenantId` 未进事件**：`bus.append(..., tenant_id="")` 沿用演示执行器的做法，
   多租户审计链路若要按租户过滤事件，需要补上。
5. **`.pptx` 未支持**：环境未装 python-pptx，`generate_content` 会如实返回「未安装」而不是建空文件。
6. **MCP 支持 stdio 与 HTTP**：`plugins/mcp_client.py` 两种传输都实现了（HTTP 含 SSE 响应解析与
   `Mcp-Session-Id` 会话）；接入需 admin，stdio 命令受白名单约束。
7. **技能（Skill）是模板，不是工具调用**：`/v1/skills` 提供「提示词 + 参数 + 分类」的可复用模板，
   运行时由服务端渲染成 goal 再创建 run；模型不会自己挑技能。
8. **工具调度只在两条路径上生效**：通用任务通道（office/code）在生成前取资料；文献链路在 intake 阶段
   用 MCP 读本地文件注入证据。DAG 的 search/read 节点内部仍是硬编码数据源，没有变成「模型自由调工具」。

## 7.1 工具调度（tools.py）

```
_gather_material(goal)
  ├─ 目标里有已存在文件路径 → read_text_file 读取（确定性，不让模型猜）
  ├─ 只有目录             → list_directory 列一下
  └─ 都没有               → decide_and_run：模型在工具清单里挑，最多 2 轮
        ↓
  build_material()：截断到 6000 字符 → 附在生成提示词后「以此为准，不要编造」
```

- 工具来自已注册插件（含 MCP），`ToolBroker` 读 `entry.tool_meta` 拿描述与入参 schema；
- 每次调用发 `tool.call` / `tool.result`，前端时间线渲染成独立卡片（参数、耗时、字符数、失败原因）；
- 工具失败一律降级：记 note、跳过，继续跑主流程，不让一个 MCP server 挂掉拖垮整次 run；
- 未接入文件读取工具时**如实跳过**并记 note，不假装读过。
